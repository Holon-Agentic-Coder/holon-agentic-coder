from __future__ import annotations

import os
import re
from collections.abc import Sequence

from sandbox_executor.git_retry_state import GitRead, SplitCommand, options_with_next_argument, read_answer

# why: the names githooks(5) lists; an executable file under any other name counts as a hook every command can run
DOCUMENTED_HOOKS = frozenset(
    {
        "applypatch-msg",
        "pre-applypatch",
        "post-applypatch",
        "pre-commit",
        "pre-merge-commit",
        "prepare-commit-msg",
        "commit-msg",
        "post-commit",
        "pre-rebase",
        "post-checkout",
        "post-merge",
        "pre-push",
        "pre-receive",
        "update",
        "proc-receive",
        "post-receive",
        "post-update",
        "reference-transaction",
        "push-to-checkout",
        "pre-auto-gc",
        "post-rewrite",
        "sendemail-validate",
        "fsmonitor-watchman",
        "p4-changelist",
        "p4-prepare-changelist",
        "p4-post-changelist",
        "p4-pre-submit",
        "post-index-change",
    }
)
# why: pre-auto-gc is in reach where the command may start automatic maintenance
_REACH = {
    "add": frozenset({"post-index-change"}),
    "commit": frozenset(
        {
            "pre-commit",
            "commit-msg",
            "prepare-commit-msg",
            "post-commit",
            "post-rewrite",
            "reference-transaction",
            "post-index-change",
            "pre-auto-gc",
        }
    ),
    "fetch": frozenset({"reference-transaction", "pre-auto-gc"}),
    "checkout": frozenset({"post-checkout", "reference-transaction", "post-index-change"}),
}
_COMMIT_HOOKS_SKIPPED_WITHOUT_VERIFICATION = frozenset({"pre-commit", "commit-msg"})
_COMMIT_HOOKS_OF_AN_AMEND = frozenset({"post-rewrite"})
_NO_VERIFICATION_OPTIONS = frozenset({"--no-verify", "-n"})
# why: git accepts every unambiguous prefix of a long option; a longer match than git's only keeps a hook in reach
_VERIFICATION_OPTION_PREFIX = "--v"
_AMEND_OPTION_PREFIX = "--am"

_HOOK_NAME = re.compile(r"[a-z0-9-]+")
# why: git still starts a hook by its name in a directory that this user may not list
_HOOK_OF_AN_UNLISTED_DIRECTORY = "any hook of a directory that cannot be listed"

CONFIGURED_PROGRAMS_READ = (
    "config",
    "-z",
    "--get-regexp",
    r"^(filter\..*\.(clean|smudge|process)|core\.fsmonitor|hook\..*)$",
)
_NO_KEY_MATCHED_EXIT = 1
_KEY_END = "\n"
_FILE_SYSTEM_MONITOR_KEY = "core.fsmonitor"
_SWITCHED_OFF = frozenset({"", "false", "no", "off", "0"})


def _skips_verification(commit_arguments: Sequence[str]) -> bool:
    skipped = False
    for token, _ in options_with_next_argument("commit", commit_arguments):
        if token in _NO_VERIFICATION_OPTIONS:
            skipped = True
        elif token.startswith(_VERIFICATION_OPTION_PREFIX):
            skipped = False
    return skipped


def _amends(commit_arguments: Sequence[str]) -> bool:
    return any(
        token.startswith(_AMEND_OPTION_PREFIX) for token, _ in options_with_next_argument("commit", commit_arguments)
    )


def hooks_in_reach(split: SplitCommand) -> frozenset[str]:
    reach = _REACH.get(split.subcommand, DOCUMENTED_HOOKS)
    if split.subcommand != "commit":
        return reach
    if _skips_verification(split.arguments):
        reach -= _COMMIT_HOOKS_SKIPPED_WITHOUT_VERIFICATION
    return reach if _amends(split.arguments) else reach - _COMMIT_HOOKS_OF_AN_AMEND


def hook_could_run(split: SplitCommand, executable_hooks: frozenset[str]) -> bool:
    return not executable_hooks.isdisjoint(hooks_in_reach(split)) or not executable_hooks <= DOCUMENTED_HOOKS


def executable_hooks(hooks_directories: Sequence[str]) -> frozenset[str]:
    hooks: set[str] = set()
    for hooks_directory in hooks_directories:
        try:
            with os.scandir(hooks_directory) as entries:
                hooks.update(
                    entry.name
                    for entry in entries
                    if _HOOK_NAME.fullmatch(entry.name) and entry.is_file() and os.access(entry.path, os.X_OK)
                )
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            hooks.add(_HOOK_OF_AN_UNLISTED_DIRECTORY)
    return frozenset(hooks)


def _starts_a_file_system_monitor(configured: str) -> bool:
    _, key_end, value = configured.partition(_KEY_END)
    # why: a key without a value is a true boolean, which starts git's own file system monitor
    return not key_end or value.lower() not in _SWITCHED_OFF


def configured_program_could_run(read: GitRead, global_options: list[str]) -> bool:
    answer = read_answer(read, global_options, CONFIGURED_PROGRAMS_READ)
    if answer is None or answer.returncode not in (0, _NO_KEY_MATCHED_EXIT):
        return True
    configured = [entry for entry in answer.stdout.split("\0") if entry]
    if (answer.returncode == 0) != bool(configured):
        return True
    monitors = [entry for entry in configured if entry.partition(_KEY_END)[0] == _FILE_SYSTEM_MONITOR_KEY]
    if len(monitors) < len(configured):
        return True
    # why: git lists the values in the order it reads them and uses the last one
    return bool(monitors) and _starts_a_file_system_monitor(monitors[-1])
