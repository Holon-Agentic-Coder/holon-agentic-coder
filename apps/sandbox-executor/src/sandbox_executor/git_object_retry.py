from __future__ import annotations

import inspect
import logging
import re
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.git_retry_proof import commit_landed
from sandbox_executor.git_retry_state import (
    READ_ONLY_SUBCOMMANDS,
    GitProbe,
    RetryProof,
    record_before,
    retry_refusal,
    split_global_options,
)

# why: retries are logged beside run_git's own lines; one logger name keeps the existing log filters stable
logger = logging.getLogger("sandbox_executor.git")

RETRY_WAITS_SECONDS = (0.5, 1.0, 2.0)
MAX_ATTEMPTS = len(RETRY_WAITS_SECONDS) + 1
wait_before_retry: Callable[[float], None] = time.sleep

_UNREADABLE_LOOSE_OBJECT = re.compile(
    r"unable to open loose object (?P<object_id>[0-9a-f]{64}|[0-9a-f]{40}): Permission denied"
)
_RESUMABLE_HINT = "the flow is resumable once the object is readable"

_RETRY_SAFE_WRITERS = frozenset({"clone", "fetch", "commit", "add"})
RETRY_WAIT_LIMIT_SECONDS = 30.0
_WAIT_LIMIT_REACHED = f"the retry wait limit of {RETRY_WAIT_LIMIT_SECONDS:g} seconds for this process is used up"


class WaitBudget:
    def __init__(self, limit_seconds: float = RETRY_WAIT_LIMIT_SECONDS) -> None:
        self.limit_seconds = limit_seconds
        self.spent_seconds = 0.0
        self._lock = threading.Lock()

    def reserve(self, delay: float) -> bool:
        with self._lock:
            if self.spent_seconds + delay > self.limit_seconds:
                return False
            self.spent_seconds += delay
            return True


# why: reviewers retry concurrently in threads of one process; the limit bounds their summed waiting, not each command
retry_wait_budget = WaitBudget()


@dataclass(frozen=True)
class RetriedOutcome[OutcomeT]:
    outcome: OutcomeT
    unreadable_object_id: str | None
    attempts: int
    stop_reason: str = ""
    landed: bool = False

    def note(self) -> str:
        if self.unreadable_object_id is None:
            return ""
        note = lasting_failure_note(self.unreadable_object_id, self.attempts)
        return f"{note}; {self.stop_reason}" if self.stop_reason else note


class UnreadableObjectCalledProcessError(subprocess.CalledProcessError):
    def __str__(self) -> str:
        note, _, output = as_text(self.stderr).partition("\n")
        return f"{note}\n{super().__str__()}\n{output}"


def as_text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value if isinstance(value, str) else ""


def lasting_failure_note(object_id: str, attempts: int) -> str:
    return f"git could not read object {object_id} after {attempts} attempts; {_RESUMABLE_HINT}"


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


def _object_id_of(command: Sequence[str], outcome: object) -> str | None:
    if list(command[:1]) != ["git"]:
        return None
    return unreadable_loose_object(getattr(outcome, "returncode", 0), getattr(outcome, "stderr", ""))


def git_subcommand(command: Sequence[str]) -> str | None:
    split = split_global_options(command)
    return split.subcommand if split else None


def is_retry_safe(command: Sequence[str]) -> bool:
    split = split_global_options(command)
    if split is None:
        return False
    # why: a plain checkout may move a branch or overwrite files; only a detached checkout restarts cleanly
    if split.subcommand == "checkout":
        return "--detach" in split.arguments
    return split.subcommand in _RETRY_SAFE_WRITERS or split.subcommand in READ_ONLY_SUBCOMMANDS


def _commit_landed(command: Sequence[str], before: RetryProof | None, probe: GitProbe | None) -> bool:
    split = split_global_options(command)
    if split is None or split.subcommand != "commit" or before is None or probe is None or len(before.values) != 1:
        return False
    return commit_landed(probe.read, split.global_options, before.values[0])


def _refusal(command: Sequence[str], before: RetryProof | None, probe: GitProbe | None) -> tuple[str, bool]:
    if not is_retry_safe(command):
        return f"not run again: git {git_subcommand(command) or 'command'} is not on the retry list", False
    refusal = retry_refusal(command, before, probe)
    if refusal is None:
        return "", False
    if _commit_landed(command, before, probe):
        return "", True
    return f"not run again: {refusal}", False


def run_with_object_retry[OutcomeT](
    command: Sequence[str],
    attempt: Callable[[], OutcomeT],
    probe: GitProbe | None = None,
    wait: Callable[[float], None] | None = None,
) -> RetriedOutcome[OutcomeT]:
    before = record_before(command, probe) if is_retry_safe(command) else None
    outcome = attempt()
    attempts = 1
    while (object_id := _object_id_of(command, outcome)) is not None:
        stop_reason, landed = _refusal(command, before, probe)
        if landed:
            logger.warning("git commit landed; only its summary failed on unreadable object %s", object_id)
        if stop_reason or landed or attempts == MAX_ATTEMPTS:
            return RetriedOutcome(outcome, object_id, attempts, stop_reason, landed)
        delay = RETRY_WAITS_SECONDS[attempts - 1]
        if not retry_wait_budget.reserve(delay):
            return RetriedOutcome(outcome, object_id, attempts, _WAIT_LIMIT_REACHED)
        logger.warning(
            "retrying git %s after unreadable object %s (attempt %d of %d)",
            git_subcommand(command),
            object_id,
            attempts,
            MAX_ATTEMPTS,
        )
        (wait or wait_before_retry)(delay)
        outcome = attempt()
        attempts += 1
    return RetriedOutcome(outcome, None, attempts)


def runner_accepts_timeout(runner: Callable[..., object]) -> bool:
    # why: decided before any call so no runner runs twice; a **kwargs forwarder may wrap a runner without timeout
    try:
        parameter = inspect.signature(runner).parameters.get("timeout")
    except (TypeError, ValueError):
        return False
    return parameter is not None and parameter.kind is not parameter.VAR_POSITIONAL


def annotated_result(retried: RetriedOutcome[subprocess.CompletedProcess[str]]) -> subprocess.CompletedProcess[str]:
    result = retried.outcome
    if retried.landed:
        return subprocess.CompletedProcess(result.args, 0, result.stdout, result.stderr)
    if retried.unreadable_object_id is None:
        return result
    return subprocess.CompletedProcess(
        result.args, result.returncode, result.stdout, with_note(as_text(result.stderr), retried.note())
    )


def run_completed_with_object_retry(
    command: Sequence[str],
    attempt: Callable[[], subprocess.CompletedProcess[str]],
    probe: GitProbe | None = None,
) -> subprocess.CompletedProcess[str]:
    return annotated_result(run_with_object_retry(command, attempt, probe))


def annotated_called_process_error(
    error: subprocess.CalledProcessError, retried: RetriedOutcome[Any]
) -> UnreadableObjectCalledProcessError:
    return UnreadableObjectCalledProcessError(
        error.returncode, error.cmd, output=error.output, stderr=with_note(as_text(error.stderr), retried.note())
    )
