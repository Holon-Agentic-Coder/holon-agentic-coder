from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from typing import Any

from sandbox_executor.bounded_retry import BoundedRetry, FailedAttempt
from sandbox_executor.git_retry_state import (
    READ_ONLY_SUBCOMMANDS,
    reader_rewrites_at_most_one_told_file,
    reads_standard_input,
    split_global_options,
)

CONFIGURATION_READ_ERROR = "unknown error occurred while reading the configuration files"
_ATTEMPTS_USED_UP = " attempts, waited "

_READS_OF_REFS = frozenset({"for-each-ref", "show-ref"})
_READING_VERBS = {"reflog": "show", "remote": "get-url", "worktree": "list"}
# why: with one name these two only read, and with a second name or any other option they can write
_READS_WITH_ONE_NAME = frozenset({"config", "symbolic-ref"})
_OPTIONS_OF_A_READ = frozenset(
    {"--short", "-q", "--quiet", "--local", "--global", "--get", "--get-all", "--bool", "--file"}
)


# why: the host replaces the shared configuration file while a container reads it, and git fails until it is back
class ConfigurationUnreadableError(RuntimeError):
    pass


def attempts_are_used_up(text: str) -> bool:
    return CONFIGURATION_READ_ERROR in text and _ATTEMPTS_USED_UP in text


def with_attempts(error: Exception, failure: FailedAttempt) -> str:
    # why: an inner retry already counted its attempts, and a second count would hide them
    if attempts_are_used_up(str(error)):
        return str(error)
    return f"{error} ({failure.number}{_ATTEMPTS_USED_UP}{failure.waited:g}s between them)"


def _refuse_unread_configuration[OutputT: (str, bytes)](
    run_once: Callable[[], subprocess.CompletedProcess[OutputT]],
) -> subprocess.CompletedProcess[OutputT]:
    try:
        result = run_once()
    except RuntimeError as error:
        if CONFIGURATION_READ_ERROR in str(error):
            raise ConfigurationUnreadableError(str(error)) from error
        raise
    stderr: Any = result.stderr
    detail = stderr.decode("utf-8", errors="replace") if isinstance(stderr, bytes) else stderr
    if result.returncode != 0 and isinstance(detail, str) and CONFIGURATION_READ_ERROR in detail:
        raise ConfigurationUnreadableError(detail.strip())
    return result


def run_with_configuration_retry[OutputT: (str, bytes)](
    run_once: Callable[[], subprocess.CompletedProcess[OutputT]],
) -> subprocess.CompletedProcess[OutputT]:
    def report_failed_read(error: Exception, failure: FailedAttempt) -> None:
        if failure.next_wait is None or attempts_are_used_up(str(error)):
            raise ConfigurationUnreadableError(with_attempts(error, failure)) from error
        print(f"git failed on attempt {failure.number} ({error}); next try in {failure.next_wait:g}s.", file=sys.stderr)

    retry = BoundedRetry((ConfigurationUnreadableError,), on_failure=report_failed_read, sleep=time.sleep)
    return retry.run(lambda _attempt: _refuse_unread_configuration(run_once))


def _reads_one_name(arguments: Sequence[str]) -> bool:
    options = [argument for argument in arguments if argument.startswith("-")]
    names = len(arguments) - len(options) - options.count("--file")
    return names == 1 and _OPTIONS_OF_A_READ.issuperset(options)


def only_reads(command: Sequence[str]) -> bool:
    split = split_global_options(command)
    if split is None or reads_standard_input(split.subcommand, split.arguments):
        return False
    if split.subcommand in READ_ONLY_SUBCOMMANDS:
        return reader_rewrites_at_most_one_told_file(split.subcommand, split.arguments)
    if split.subcommand in _READS_WITH_ONE_NAME:
        return _reads_one_name(split.arguments)
    if split.subcommand in _READING_VERBS:
        return split.arguments[:1] == [_READING_VERBS[split.subcommand]]
    return split.subcommand in _READS_OF_REFS


def run_read_with_configuration_retry[OutputT: (str, bytes)](
    command: Sequence[str], run_once: Callable[[], subprocess.CompletedProcess[OutputT]]
) -> subprocess.CompletedProcess[OutputT]:
    if not only_reads(command):
        return run_once()
    answers: list[subprocess.CompletedProcess[OutputT]] = []

    def answered() -> subprocess.CompletedProcess[OutputT]:
        answers.append(run_once())
        return answers[-1]

    try:
        return run_with_configuration_retry(answered)
    except ConfigurationUnreadableError as error:
        if not answers:
            raise
        # why: the callers judge an exit code, so the last answer goes back to them with the attempts in its text
        last = answers[-1]
        stderr: Any = str(error).encode("utf-8") if isinstance(last.stderr, bytes) else str(error)
        return subprocess.CompletedProcess(last.args, last.returncode, last.stdout, stderr)
