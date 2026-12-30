from __future__ import annotations

import functools
import inspect
import logging
import re
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.configuration_read_retry import run_read_with_configuration_retry
from sandbox_executor.git_missing_object import (
    is_missing_on_the_remote_side,
    missing_object_id,
    missing_object_note,
    remote_missing_object_note,
)
from sandbox_executor.git_retry_proof import decide_retry, record_before_first_run
from sandbox_executor.git_retry_state import GitProbe, read_answer, reads_standard_input, split_global_options

# why: retries are logged beside run_git's own lines; one logger name keeps the existing log filters stable
logger = logging.getLogger("sandbox_executor.git")

BASELINE_WAITS_SECONDS = (0.5, 1.0, 2.0)
BASELINE_WAIT_FLOOR_SECONDS = sum(BASELINE_WAITS_SECONDS)
RETRY_WAITS_SECONDS = (*BASELINE_WAITS_SECONDS, 4.0, 8.0, 16.0)
MAX_ATTEMPTS = len(RETRY_WAITS_SECONDS) + 1
wait_before_retry: Callable[[float], None] = time.sleep

_UNREADABLE_LOOSE_OBJECT = re.compile(
    r"unable to open loose object (?P<object_id>[0-9a-f]{64}|[0-9a-f]{40}): Permission denied"
)
_RESUMABLE_HINT = "the flow is resumable once the object is readable"

EXTENDED_WAIT_LIMIT_SECONDS = 60.0
RETRY_WAIT_LIMIT_SECONDS = 120.0
_WAIT_LIMIT_REACHED = f"the retry wait limit of {RETRY_WAIT_LIMIT_SECONDS:g} seconds for this process is used up"
_EXTENDED_WAIT_LIMIT_REACHED = (
    f"the extended retry wait limit of {EXTENDED_WAIT_LIMIT_SECONDS:g} seconds for this process is used up "
    f"(process limit {RETRY_WAIT_LIMIT_SECONDS:g} seconds)"
)


class WaitBudget:
    def __init__(
        self,
        limit_seconds: float = RETRY_WAIT_LIMIT_SECONDS,
        extended_limit_seconds: float = EXTENDED_WAIT_LIMIT_SECONDS,
    ) -> None:
        self.limit_seconds = limit_seconds
        self.extended_limit_seconds = extended_limit_seconds
        self.spent_seconds = 0.0
        self.extended_spent_seconds = 0.0
        self._lock = threading.Lock()

    def reserve(self, delay: float, command_waited: float = 0.0) -> str:
        with self._lock:
            if self.spent_seconds + delay > self.limit_seconds:
                return _WAIT_LIMIT_REACHED
            if command_waited + delay > BASELINE_WAIT_FLOOR_SECONDS:
                if self.extended_spent_seconds + delay > self.extended_limit_seconds:
                    return _EXTENDED_WAIT_LIMIT_REACHED
                self.extended_spent_seconds += delay
            self.spent_seconds += delay
            return ""


# why: reviewers retry concurrently in threads of one process; the limit bounds their summed waiting, not each command
retry_wait_budget = WaitBudget()


@dataclass(frozen=True)
class RetriedOutcome[OutcomeT]:
    outcome: OutcomeT
    unreadable_object_id: str | None
    attempts: int
    stop_reason: str = ""
    landed: bool = False
    missing_object_id: str | None = None
    missing_on_the_remote_side: bool = False
    waited_seconds: float = 0.0

    def note(self) -> str:
        if self.missing_object_id is not None:
            note_for = remote_missing_object_note if self.missing_on_the_remote_side else missing_object_note
            return note_for(self.missing_object_id)
        if self.unreadable_object_id is None:
            return ""
        note = lasting_failure_note(self.unreadable_object_id, self.attempts, self.waited_seconds)
        return f"{note}; {self.stop_reason}" if self.stop_reason else note


class UnreadableObjectCalledProcessError(subprocess.CalledProcessError):
    def __str__(self) -> str:
        note, _, output = as_text(self.stderr).partition("\n")
        return f"{note}\n{super().__str__()}\n{output}"


def as_text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value if isinstance(value, str) else ""


def lasting_failure_note(object_id: str, attempts: int, waited_seconds: float = 0.0) -> str:
    return (
        f"git could not read object {object_id} after {attempts} attempts "
        f"(waited {waited_seconds:g}s); {_RESUMABLE_HINT}"
    )


def with_note(text: str, note: str) -> str:
    return f"{note}\n{text.strip()}" if text.strip() else note


def unreadable_loose_object(returncode: object, stderr: object) -> str | None:
    text = as_text(stderr)
    # why: an inner runner already retried and annotated this output; retrying it again multiplies the attempts
    if returncode == 0 or _RESUMABLE_HINT in text:
        return None
    for line in text.splitlines():
        match = _UNREADABLE_LOOSE_OBJECT.search(line)
        if match:
            return match.group("object_id")
    return None


def is_unreadable_object_text(text: str) -> bool:
    return _RESUMABLE_HINT in text or unreadable_loose_object(128, text) is not None


def _object_id_of(command: Sequence[str], outcome: object) -> str | None:
    if list(command[:1]) != ["git"]:
        return None
    return unreadable_loose_object(getattr(outcome, "returncode", 0), getattr(outcome, "stderr", ""))


def git_subcommand(command: Sequence[str]) -> str | None:
    split = split_global_options(command)
    return split.subcommand if split else None


def _typed_by_the_caller(command: Sequence[str], stdin_text: str | bytes | None) -> list[str] | None:
    split = split_global_options(command)
    # why: an id on standard input that the caller does not hold may be the one git echoes
    if split is None or (stdin_text is None and reads_standard_input(split.subcommand, split.arguments)):
        return None
    return [*command, as_text(stdin_text)]


def _settled_without_an_unreadable_object[OutcomeT](
    command: Sequence[str], outcome: OutcomeT, attempts: int, probe: GitProbe | None, stdin_text: str | bytes | None
) -> RetriedOutcome[OutcomeT]:
    error_text = as_text(getattr(outcome, "stderr", ""))
    # why: the loop ended without a permission line or on output an inner runner already retried and annotated
    if list(command[:1]) != ["git"] or getattr(outcome, "returncode", 0) == 0 or _RESUMABLE_HINT in error_text:
        return RetriedOutcome(outcome, None, attempts)
    split = split_global_options(command)
    read = None
    if probe is not None and split is not None:
        read = functools.partial(read_answer, probe.after_failure_reader(), split.global_options)
    missing = missing_object_id(error_text, _typed_by_the_caller(command, stdin_text), read)
    on_the_remote_side = missing is not None and is_missing_on_the_remote_side(
        split.subcommand if split else None, error_text, missing
    )
    return RetriedOutcome(
        outcome, None, attempts, missing_object_id=missing, missing_on_the_remote_side=on_the_remote_side
    )


def run_with_object_retry[OutcomeT](
    command: Sequence[str],
    attempt: Callable[..., OutcomeT],
    probe: GitProbe | None = None,
    wait: Callable[[float], None] | None = None,
    *,
    stdin_text: str | bytes | None = None,
) -> RetriedOutcome[OutcomeT]:
    run_once = attempt if stdin_text is None else functools.partial(attempt, stdin_text)
    before = record_before_first_run(command, probe, stdin_text is not None)
    outcome = run_once()
    attempts = 1
    waited_seconds = 0.0
    while (object_id := _object_id_of(command, outcome)) is not None:
        verdict = decide_retry(command, before, probe)
        stop_reason = f"not run again: {verdict.reason}" if verdict.reason else ""
        if verdict.commit_landed:
            logger.warning("git commit landed; only its summary failed on unreadable object %s", object_id)
        if not verdict.run_again or attempts == MAX_ATTEMPTS:
            return RetriedOutcome(
                outcome,
                object_id,
                attempts,
                stop_reason,
                verdict.commit_landed,
                waited_seconds=waited_seconds,
            )
        delay = RETRY_WAITS_SECONDS[attempts - 1]
        if stop_reason := retry_wait_budget.reserve(delay, waited_seconds):
            return RetriedOutcome(outcome, object_id, attempts, stop_reason, waited_seconds=waited_seconds)
        logger.warning(
            "retrying git %s after unreadable object %s (attempt %d of %d)",
            git_subcommand(command),
            object_id,
            attempts,
            MAX_ATTEMPTS,
        )
        (wait or wait_before_retry)(delay)
        waited_seconds += delay
        outcome = run_once()
        attempts += 1
    return _settled_without_an_unreadable_object(command, outcome, attempts, probe, stdin_text)


def runner_accepts_timeout(runner: Callable[..., object]) -> bool:
    # why: decided before any call so no runner runs twice; a **kwargs forwarder may wrap a runner without timeout
    try:
        parameter = inspect.signature(runner).parameters.get("timeout")
    except (TypeError, ValueError):
        return False
    return parameter is not None and parameter.kind is not parameter.VAR_POSITIONAL


def annotated_result[OutputT: (str, bytes)](
    retried: RetriedOutcome[subprocess.CompletedProcess[OutputT]],
) -> subprocess.CompletedProcess[OutputT]:
    result = retried.outcome
    if retried.landed:
        return subprocess.CompletedProcess(result.args, 0, result.stdout, result.stderr)
    note = retried.note()
    if not note:
        return result
    annotated = with_note(as_text(result.stderr), note)
    stderr: Any = annotated.encode("utf-8") if isinstance(result.stderr, bytes) else annotated
    return subprocess.CompletedProcess(result.args, result.returncode, result.stdout, stderr)


def run_completed_with_object_retry[OutputT: (str, bytes)](
    command: Sequence[str],
    attempt: Callable[..., subprocess.CompletedProcess[OutputT]],
    probe: GitProbe | None = None,
    *,
    stdin_text: str | bytes | None = None,
) -> subprocess.CompletedProcess[OutputT]:
    return annotated_result(
        run_with_object_retry(
            command,
            lambda *held_input: run_read_with_configuration_retry(command, lambda: attempt(*held_input)),
            probe,
            stdin_text=stdin_text,
        )
    )


def annotated_called_process_error(
    error: subprocess.CalledProcessError, retried: RetriedOutcome[Any]
) -> UnreadableObjectCalledProcessError:
    return UnreadableObjectCalledProcessError(
        error.returncode, error.cmd, output=error.output, stderr=with_note(as_text(error.stderr), retried.note())
    )
