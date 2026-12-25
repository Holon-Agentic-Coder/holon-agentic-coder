from __future__ import annotations

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass

from sandbox_executor.git_retry_state import (
    GitRead,
    SplitCommand,
    options_with_next_argument,
    read_answer,
    resolve_long_option,
)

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
_NO_VERIFICATION_SHORT_OPTION = re.compile(r"-[^-mFCctSu]*n.*")
_REENABLE_VERIFICATION_OPTIONS = frozenset({"--verify", "--no-no-verify"})
_AMEND_OPTION = "--amend"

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
_HOOK_KEY_PREFIX = "hook."
_FILTER_KEY_PREFIX = "filter."
_SWITCHED_OFF = frozenset({"", "false", "no", "off", "0"})


def _skips_verification(commit_options: Sequence[str]) -> bool:
    skipped = False
    for token in commit_options:
        option, assigned, _ = token.partition("=")
        canonical = resolve_long_option("commit", option)
        if not assigned and (
            canonical == "--no-verify" or _NO_VERIFICATION_SHORT_OPTION.fullmatch(token) is not None
        ):
            skipped = True
        elif not assigned and canonical in _REENABLE_VERIFICATION_OPTIONS:
            skipped = False
    return skipped


def hooks_in_reach(split: SplitCommand) -> frozenset[str]:
    reach = _REACH.get(split.subcommand, DOCUMENTED_HOOKS)
    if split.subcommand != "commit":
        return reach
    commit_options = [option for option, _ in options_with_next_argument("commit", split.arguments)]
    if _skips_verification(commit_options):
        reach -= _COMMIT_HOOKS_SKIPPED_WITHOUT_VERIFICATION
    if not any(
        "=" not in token and resolve_long_option("commit", token) == _AMEND_OPTION for token in commit_options
    ):
        reach -= _COMMIT_HOOKS_OF_AN_AMEND
    return reach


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


@dataclass(frozen=True)
class ConfiguredPrograms:
    holds_a_hook: bool
    starts_a_file_system_monitor: bool
    configured_filters: frozenset[str] | None


# why: an answer that cannot be read may hide a key of any kind
_UNREADABLE_CONFIGURATION = ConfiguredPrograms(
    holds_a_hook=True, starts_a_file_system_monitor=True, configured_filters=None
)


def configured_programs(read: GitRead, global_options: list[str]) -> ConfiguredPrograms:
    answer = read_answer(read, global_options, CONFIGURED_PROGRAMS_READ)
    if answer is None or answer.returncode not in (0, _NO_KEY_MATCHED_EXIT):
        return _UNREADABLE_CONFIGURATION
    configured = [entry for entry in answer.stdout.split("\0") if entry]
    if (answer.returncode == 0) != bool(configured):
        return _UNREADABLE_CONFIGURATION
    keys = [entry.partition(_KEY_END)[0] for entry in configured]
    monitors = [entry for entry, key in zip(configured, keys, strict=True) if key == _FILE_SYSTEM_MONITOR_KEY]
    hook_keys = [key for key in keys if key.startswith(_HOOK_KEY_PREFIX)]
    filter_names = frozenset(
        key.removeprefix(_FILTER_KEY_PREFIX).rsplit(".", 1)[0]
        for key in keys
        if key.startswith(_FILTER_KEY_PREFIX)
    )
    # why: git lists the values in the order it reads them and uses the last one
    starts_a_monitor = bool(monitors) and _starts_a_file_system_monitor(monitors[-1])
    return ConfiguredPrograms(bool(hook_keys), starts_a_monitor, filter_names)
