from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from sandbox_executor.git_retry_state import options_with_next_argument, positional_arguments, resolve_long_option

_OTHER_MESSAGE_LONG_OPTIONS = frozenset(
    {"--reuse-message", "--reedit-message", "--fixup", "--squash", "--template", "--trailer", "--signoff", "--edit"}
)
_FLAG_UPDATES: dict[str, tuple[str, bool]] = {
    "--amend": ("amends", True),
    "--no-amend": ("amends", False),
    "--all": ("all_tracked", True),
    "--no-all": ("all_tracked", False),
    "--allow-empty": ("allow_empty", True),
    "--no-allow-empty": ("allow_empty", False),
    "--allow-empty-message": ("allow_empty_message", True),
    "--no-allow-empty-message": ("allow_empty_message", False),
    "--include": ("include_paths", True),
    "--no-include": ("include_paths", False),
    "--only": ("include_paths", False),
}
_SHORT_VALUE_LETTERS = frozenset({"m", "F", "C", "c", "t"})
_SHORT_ATTACHED_ONLY_LETTERS = frozenset({"u", "S"})
_SHORT_OTHER_MESSAGE_LETTERS = frozenset({"C", "c", "t", "s", "e"})


@dataclass
class CommitOptions:
    amends: bool = False
    all_tracked: bool = False
    allow_empty: bool = False
    allow_empty_message: bool = False
    include_paths: bool = False
    messages: list[str] = field(default_factory=list)
    message_file: str | None = None
    uses_other_message_source: bool = False
    has_pathspec_from_file: bool = False
    pathspecs: tuple[str, ...] = ()


def _apply_long_option(state: CommitOptions, token: str, next_token: str) -> None:
    option, assigned, value = token.partition("=")
    canonical = resolve_long_option("commit", option)
    actual_value = value if assigned else next_token
    if canonical in _FLAG_UPDATES:
        attr, flag_value = _FLAG_UPDATES[canonical]
        setattr(state, attr, flag_value)
        return
    if canonical == "--message":
        state.messages.append(actual_value)
        return
    if canonical == "--no-message":
        state.messages.clear()
        return
    if canonical == "--file":
        state.message_file = actual_value
        return
    if canonical == "--no-file":
        state.message_file = None
        return
    if canonical == "--pathspec-from-file":
        state.has_pathspec_from_file = True
        return
    if canonical in _OTHER_MESSAGE_LONG_OPTIONS:
        state.uses_other_message_source = True


def _apply_short_value(state: CommitOptions, letter: str, actual_value: str) -> None:
    if letter == "m":
        state.messages.append(actual_value)
        return
    if letter == "F":
        state.message_file = actual_value
        return
    state.uses_other_message_source = True


def _apply_short_option(state: CommitOptions, token: str, next_token: str) -> None:
    letters = token[1:]
    for index, letter in enumerate(letters):
        if letter in _SHORT_ATTACHED_ONLY_LETTERS:
            return
        if letter in _SHORT_VALUE_LETTERS:
            attached = letters[index + 1 :]
            _apply_short_value(state, letter, attached or next_token)
            return
        if letter == "a":
            state.all_tracked = True
        if letter == "i":
            state.include_paths = True
        if letter == "o":
            state.include_paths = False
        if letter in _SHORT_OTHER_MESSAGE_LETTERS:
            state.uses_other_message_source = True


def parse_commit_options(arguments: Sequence[str]) -> CommitOptions:
    state = CommitOptions(pathspecs=tuple(positional_arguments("commit", arguments)))
    for token, next_token in options_with_next_argument("commit", arguments):
        if token.startswith("--"):
            _apply_long_option(state, token, next_token)
        elif token.startswith("-") and token != "-":
            _apply_short_option(state, token, next_token)
    return state
