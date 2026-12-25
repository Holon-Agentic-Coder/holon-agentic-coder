from __future__ import annotations

import logging
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

# why: retries are logged beside run_git's own lines; one logger name keeps the existing log filters stable
logger = logging.getLogger("sandbox_executor.git")

RETRY_WAITS_SECONDS = (0.5, 1.0, 2.0)
MAX_ATTEMPTS = len(RETRY_WAITS_SECONDS) + 1
wait_before_retry: Callable[[float], None] = time.sleep

_UNREADABLE_LOOSE_OBJECT = re.compile(
    r"unable to open loose object (?P<object_id>[0-9a-f]{64}|[0-9a-f]{40}): Permission denied"
)
_RESUMABLE_HINT = "the flow is resumable once the object is readable"

_RETRY_SAFE_SUBCOMMANDS = frozenset(
    {
        "clone",
        "fetch",
        "commit",
        "add",
        "diff",
        "log",
        "show",
        "status",
        "rev-parse",
        "rev-list",
        "cat-file",
        "ls-tree",
        "ls-files",
        "merge-base",
    }
)
_GLOBAL_OPTIONS_WITH_VALUE = frozenset({"-C", "-c", "--git-dir", "--work-tree"})
_GLOBAL_FLAGS = frozenset({"--no-pager", "--literal-pathspecs", "--no-optional-locks", "--bare"})
_GLOBAL_OPTION_ASSIGNMENTS = ("--git-dir=", "--work-tree=")


@dataclass(frozen=True)
class RetriedOutcome[OutcomeT]:
    outcome: OutcomeT
    unreadable_object_id: str | None
    attempts: int

    def note(self) -> str:
        if self.unreadable_object_id is None:
            return ""
        return lasting_failure_note(self.unreadable_object_id, self.attempts)


class UnreadableObjectCalledProcessError(subprocess.CalledProcessError):
    def __str__(self) -> str:
        return f"{super().__str__()}\n{as_text(self.stderr)}"


def as_text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value if isinstance(value, str) else ""


def lasting_failure_note(object_id: str, attempts: int) -> str:
    return f"git could not read object {object_id} after {attempts} attempts; {_RESUMABLE_HINT}"


def with_note(text: str, note: str) -> str:
    return f"{text.rstrip()}\n{note}" if text.strip() else note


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


def _retryable_object_id(outcome: object, retry_safe: bool) -> str | None:
    if not retry_safe:
        return None
    return unreadable_loose_object(getattr(outcome, "returncode", 0), getattr(outcome, "stderr", ""))


def _split_subcommand(command: Sequence[str]) -> tuple[str, list[str]] | None:
    if list(command[:1]) != ["git"]:
        return None
    index = 1
    while index < len(command):
        token = command[index]
        if token in _GLOBAL_OPTIONS_WITH_VALUE:
            index += 2
        elif token in _GLOBAL_FLAGS or token.startswith(_GLOBAL_OPTION_ASSIGNMENTS):
            index += 1
        elif token.startswith("-"):
            return None
        else:
            return token, list(command[index + 1 :])
    return None


def git_subcommand(command: Sequence[str]) -> str | None:
    split = _split_subcommand(command)
    return split[0] if split else None


def is_retry_safe(command: Sequence[str]) -> bool:
    split = _split_subcommand(command)
    if split is None:
        return False
    subcommand, arguments = split
    # why: a plain checkout may move a branch or overwrite files; only a detached checkout restarts cleanly
    if subcommand == "checkout":
        return "--detach" in arguments
    return subcommand in _RETRY_SAFE_SUBCOMMANDS


def run_with_object_retry[OutcomeT](
    command: Sequence[str],
    attempt: Callable[[], OutcomeT],
    wait: Callable[[float], None] | None = None,
) -> RetriedOutcome[OutcomeT]:
    retry_safe = is_retry_safe(command)
    outcome = attempt()
    for attempt_number, delay in enumerate(RETRY_WAITS_SECONDS, start=1):
        object_id = _retryable_object_id(outcome, retry_safe)
        if object_id is None:
            return RetriedOutcome(outcome, None, attempt_number)
        logger.warning(
            "retrying git %s after unreadable object %s (attempt %d of %d)",
            git_subcommand(command),
            object_id,
            attempt_number,
            MAX_ATTEMPTS,
        )
        (wait or wait_before_retry)(delay)
        outcome = attempt()
    return RetriedOutcome(outcome, _retryable_object_id(outcome, retry_safe), MAX_ATTEMPTS)


def annotated_result(retried: RetriedOutcome[subprocess.CompletedProcess[str]]) -> subprocess.CompletedProcess[str]:
    result = retried.outcome
    if retried.unreadable_object_id is None:
        return result
    return subprocess.CompletedProcess(
        result.args, result.returncode, result.stdout, with_note(as_text(result.stderr), retried.note())
    )


def run_completed_with_object_retry(
    command: Sequence[str],
    attempt: Callable[[], subprocess.CompletedProcess[str]],
    wait: Callable[[float], None] | None = None,
) -> subprocess.CompletedProcess[str]:
    return annotated_result(run_with_object_retry(command, attempt, wait))


def annotated_called_process_error(
    error: subprocess.CalledProcessError, retried: RetriedOutcome[Any]
) -> UnreadableObjectCalledProcessError:
    return UnreadableObjectCalledProcessError(
        error.returncode, error.cmd, output=error.output, stderr=with_note(as_text(error.stderr), retried.note())
    )
