from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sandbox_executor.git_retry_state import options_with_next_argument, positional_arguments, resolve_long_option

_FLAG_UPDATES: dict[str, tuple[str, bool]] = {
    "--amend": ("amends", True),
    "--no-amend": ("amends", False),
    "--all": ("all_tracked", True),
    "--no-all": ("all_tracked", False),
    "--allow-empty": ("allow_empty", True),
    "--no-allow-empty": ("allow_empty", False),
    "--include": ("include_paths", True),
    "--no-include": ("include_paths", False),
    "--only": ("include_paths", False),
    "--pathspec-file-nul": ("pathspec_file_nul", True),
    "--no-pathspec-file-nul": ("pathspec_file_nul", False),
}
_SHORT_VALUE_LETTERS = frozenset({"m", "F", "C", "c", "t"})
_SHORT_ATTACHED_ONLY_LETTERS = frozenset({"u", "S"})


@dataclass
class CommitOptions:
    amends: bool = False
    all_tracked: bool = False
    allow_empty: bool = False
    include_paths: bool = False
    pathspec_from_file: str | None = None
    pathspec_file_nul: bool = False
    pathspecs: tuple[str, ...] = ()


def _apply_long_option(state: CommitOptions, token: str, next_token: str) -> None:
    option, assigned, value = token.partition("=")
    canonical = resolve_long_option("commit", option)
    actual_value = value if assigned else next_token
    if canonical in _FLAG_UPDATES:
        attr, flag_value = _FLAG_UPDATES[canonical]
        setattr(state, attr, flag_value)
        return
    if canonical == "--pathspec-from-file":
        state.pathspec_from_file = actual_value
        return
    if canonical == "--no-pathspec-from-file":
        state.pathspec_from_file = None


def _apply_short_option(state: CommitOptions, token: str) -> None:
    for letter in token[1:]:
        if letter in _SHORT_ATTACHED_ONLY_LETTERS or letter in _SHORT_VALUE_LETTERS:
            return
        if letter == "a":
            state.all_tracked = True
        elif letter == "i":
            state.include_paths = True
        elif letter == "o":
            state.include_paths = False


def parse_commit_options(arguments: Sequence[str]) -> CommitOptions:
    state = CommitOptions(pathspecs=tuple(positional_arguments("commit", arguments)))
    for token, next_token in options_with_next_argument("commit", arguments):
        if token.startswith("--"):
            _apply_long_option(state, token, next_token)
        elif token.startswith("-") and token != "-":
            _apply_short_option(state, token)
    return state
