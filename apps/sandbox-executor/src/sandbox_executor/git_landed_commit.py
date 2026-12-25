from __future__ import annotations

import functools
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from sandbox_executor.git_retry_record import SYMBOLIC_REF_PREFIX, RepositorySnapshot, index_entry_map
from sandbox_executor.git_retry_state import (
    GitRead,
    SplitCommand,
    options_with_next_argument,
    positional_arguments,
    read_answer,
    read_listing,
    resolve_long_option,
)

# why: the reflog names what moved HEAD; a reset or a checkout by a hook writes another subject than a commit does
NEWEST_HEAD_REFLOG_ENTRY_READ = ("log", "-g", "-1", "--no-show-signature", "--format=%H%x00%P%x00%gs", "HEAD")
_REFLOG_ENTRY_FIELDS = 3
_COMMIT_WITH_PARENTS_READ = ("rev-list", "--parents", "-n", "1")
COMMIT_MESSAGE_READ = ("log", "-1", "--no-show-signature", "--format=%B")
# why: a commit that concludes a stopped cherry-pick or rebase is a child of the old HEAD like any other commit
_PLAIN_COMMIT_ACTIONS = ("commit", "commit (cherry-pick)", "commit (rebase)")
_FIRST_COMMIT_ACTION = "commit (initial)"
_AMENDED_COMMIT_ACTION = "commit (amend)"
_MERGE_COMMIT_ACTION = "commit (merge)"
_COMMIT_ACTIONS = (*_PLAIN_COMMIT_ACTIONS, _FIRST_COMMIT_ACTION, _AMENDED_COMMIT_ACTION, _MERGE_COMMIT_ACTION)
# why: git trims the entry, so a commit with an empty message leaves only the action and its colon
_ENTRY_OF_A_COMMIT = re.compile(rf"(?P<action>{'|'.join(map(re.escape, _COMMIT_ACTIONS))}):(?: .*)?")
# why: git logs the first line of the message with each run of these as one space
_BLANKS_IN_A_REFLOG_ENTRY = re.compile(r"[ \t\r]+")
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
class _CommitOptions:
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


@dataclass(frozen=True)
class _TreeContext:
    before_tree: dict[str, tuple[int, str]]
    after_tree: dict[str, tuple[int, str]]
    before_index: dict[str, tuple[int, str]]
    after_index: dict[str, tuple[int, str]]


def _apply_long_option(state: _CommitOptions, token: str, next_token: str) -> None:
    option, assigned, value = token.partition("=")
    canonical = resolve_long_option("commit", option)
    actual_value = value if assigned else next_token
    if canonical in _FLAG_UPDATES:
        attr, flag_value = _FLAG_UPDATES[canonical]
        setattr(state, attr, flag_value)
    elif canonical == "--message":
        state.messages.append(actual_value)
    elif canonical == "--no-message":
        state.messages.clear()
    elif canonical == "--file":
        state.message_file = actual_value
    elif canonical == "--no-file":
        state.message_file = None
    elif canonical == "--pathspec-from-file":
        state.has_pathspec_from_file = True
    elif canonical in _OTHER_MESSAGE_LONG_OPTIONS:
        state.uses_other_message_source = True


def _apply_short_option(state: _CommitOptions, token: str, next_token: str) -> None:
    letters = token[1:]
    for index, letter in enumerate(letters):
        if letter in _SHORT_ATTACHED_ONLY_LETTERS:
            return
        if letter in _SHORT_VALUE_LETTERS:
            attached = letters[index + 1 :]
            actual_value = attached if attached else next_token
            if letter == "m":
                state.messages.append(actual_value)
            elif letter == "F":
                state.message_file = actual_value
            else:
                state.uses_other_message_source = True
            return
        if letter == "a":
            state.all_tracked = True
        elif letter == "i":
            state.include_paths = True
        elif letter == "o":
            state.include_paths = False
        elif letter in _SHORT_OTHER_MESSAGE_LETTERS:
            state.uses_other_message_source = True


def _parse_commit_options(arguments: Sequence[str]) -> _CommitOptions:
    state = _CommitOptions(pathspecs=tuple(positional_arguments("commit", arguments)))
    for token, next_token in options_with_next_argument("commit", arguments):
        if token.startswith("--"):
            _apply_long_option(state, token, next_token)
        elif token.startswith("-") and token != "-":
            _apply_short_option(state, token, next_token)
    return state


def _parents_of(read: GitRead, global_options: list[str], commit: str) -> list[str] | None:
    listing = read_listing(read, global_options, [*_COMMIT_WITH_PARENTS_READ, commit])
    listed = listing.split() if listing is not None else []
    return listed[1:] if listed[:1] == [commit] else None


def _parents_fit_the_action(
    action: str, parents: list[str], old_head: str, parents_of_old_head: Callable[[], list[str] | None]
) -> bool:
    if action == _FIRST_COMMIT_ACTION:
        return not old_head and not parents
    if not old_head:
        return False
    if action in _PLAIN_COMMIT_ACTIONS:
        return parents == [old_head]
    if action == _MERGE_COMMIT_ACTION:
        return len(parents) > 1 and parents[0] == old_head
    return action == _AMENDED_COMMIT_ACTION and parents == parents_of_old_head()


def _parents_fit_commit_options(
    options: _CommitOptions, parents: list[str], old_head: str, parents_of_old_head: Callable[[], list[str] | None]
) -> bool:
    if options.amends:
        return bool(old_head) and parents == parents_of_old_head()
    if not old_head:
        return not parents
    return parents == [old_head] or (len(parents) > 1 and parents[0] == old_head)


def _is_logged_with_its_own_message(subject: str, message: str) -> bool:
    first_line = _BLANKS_IN_A_REFLOG_ENTRY.sub(" ", message.split("\n", 1)[0]).strip(" ")
    return bool(first_line) and subject.endswith(f": {first_line}")


def _is_on_the_same_branch_or_stays_detached(before: RepositorySnapshot, after: RepositorySnapshot) -> bool:
    head_files = (before.head_file.strip(), after.head_file.strip())
    if any(head_file.startswith(SYMBOLIC_REF_PREFIX) for head_file in head_files):
        return head_files[0] == head_files[1]
    return True


def _normalize_message(text: str) -> str:
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    start = next((i for i, line in enumerate(lines) if line), len(lines))
    end = len(lines) - next((i for i, line in enumerate(reversed(lines)) if line), len(lines))
    collapsed: list[str] = []
    for line in lines[start:end]:
        if line or (collapsed and collapsed[-1]):
            collapsed.append(line)
    return "\n".join(collapsed)


def _read_message_file(global_options: Sequence[str], cwd: str | None, file_argument: str) -> str | None:
    base = Path(cwd or ".")
    for index, option in enumerate(global_options[:-1]):
        if option == "-C":
            base = base / global_options[index + 1]
    try:
        return (base / file_argument).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _message_matches(options: _CommitOptions, global_options: Sequence[str], cwd: str | None, message: str) -> bool:
    if not options.allow_empty_message and not message.strip():
        return False
    if options.uses_other_message_source:
        return True
    if options.messages and options.message_file is None:
        return _normalize_message(message) == _normalize_message("\n\n".join(options.messages))
    if options.message_file is not None and options.message_file != "-":
        expected = _read_message_file(global_options, cwd, options.message_file)
        return expected is not None and _normalize_message(message) == _normalize_message(expected)
    return True


def _reflog_and_parents_match(
    read: GitRead,
    global_options: list[str],
    options: _CommitOptions,
    heads: tuple[str, str],
    message: str,
) -> bool:
    before_head, after_head = heads
    parents_of_old_head = functools.partial(_parents_of, read, global_options, before_head)
    newest_entry = read_listing(read, global_options, NEWEST_HEAD_REFLOG_ENTRY_READ) or ""
    told = newest_entry.removesuffix("\n").split("\0")
    if len(told) == _REFLOG_ENTRY_FIELDS and told[0] == after_head:
        subject, parents = told[2], told[1].split()
        by_a_commit = _ENTRY_OF_A_COMMIT.fullmatch(subject)
        if by_a_commit:
            return _parents_fit_the_action(
                by_a_commit["action"], parents, before_head, parents_of_old_head
            ) and _parents_fit_commit_options(options, parents, before_head, parents_of_old_head)
        # why: under GIT_REFLOG_ACTION every command logs the caller's words; only a commit ends them with its message
        if not _is_logged_with_its_own_message(subject, message):
            return False
        return _parents_fit_commit_options(options, parents, before_head, parents_of_old_head)
    if newest_entry:
        return False
    parents = _parents_of(read, global_options, after_head)
    return parents is not None and _parents_fit_commit_options(options, parents, before_head, parents_of_old_head)


def _tree_entries(read: GitRead, global_options: list[str], commit: str) -> dict[str, tuple[int, str]] | None:
    if not commit:
        return {}
    listing = read_listing(read, global_options, ("ls-tree", "-r", "-z", commit))
    if listing is None:
        return None
    entries: dict[str, tuple[int, str]] = {}
    for record in listing.split("\0"):
        if not record:
            continue
        meta, tab, path = record.partition("\t")
        parts = meta.split(" ")
        if not tab or len(parts) != 3:
            return None
        try:
            entries[path] = (int(parts[0], 8), parts[2])
        except ValueError:
            return None
    return entries


def _work_tree_matches_index(read: GitRead, global_options: list[str], pathspecs: Sequence[str] = ()) -> bool:
    args = ["diff-files", "--quiet", *(["--", *pathspecs] if pathspecs else [])]
    answer = read_answer(read, global_options, args)
    return answer is not None and answer.returncode == 0


def _named_only_commit_matches(
    read: GitRead, split: SplitCommand, options: _CommitOptions, heads: tuple[str, str], trees: _TreeContext
) -> bool:
    before_head, after_head = heads
    queries: list[Sequence[str]] = [
        ("ls-files", "--cached", "--full-name", "-z", "--", *options.pathspecs),
        ("ls-tree", "-r", "--name-only", "-z", after_head, "--", *options.pathspecs),
    ]
    if before_head:
        queries.append(("ls-tree", "-r", "--name-only", "-z", before_head, "--", *options.pathspecs))
    listings = [read_listing(read, split.global_options, query) for query in queries]
    if any(listing is None for listing in listings):
        return False
    matched = {path for listing in listings if listing for path in listing.split("\0") if path}
    if any(trees.after_index.get(path) != trees.after_tree.get(path) for path in matched):
        return False
    if not _work_tree_matches_index(read, split.global_options, options.pathspecs):
        return False
    unmatched = (set(trees.before_tree) | set(trees.after_tree)) - matched
    if any(trees.after_tree.get(path) != trees.before_tree.get(path) for path in unmatched):
        return False
    return options.allow_empty or options.amends or trees.after_tree != trees.before_tree


def _staged_paths_match_commit(read: GitRead, global_options: list[str], trees: _TreeContext, way_up: str) -> bool:
    staged_before = {
        path
        for path in set(trees.before_index) | set(trees.before_tree)
        if trees.before_index.get(path) != trees.before_tree.get(path)
    }
    for path in staged_before:
        if trees.after_tree.get(path) == trees.before_index.get(path):
            continue
        if trees.after_tree.get(path) == trees.before_tree.get(path):
            return False
        if not _work_tree_matches_index(read, global_options, (os.path.join(way_up, path),)):
            return False
    return True


def _tree_and_index_match(
    read: GitRead, split: SplitCommand, options: _CommitOptions, before: RepositorySnapshot, after: RepositorySnapshot
) -> bool:
    before_index, after_index = index_entry_map(before.index), index_entry_map(after.index)
    before_tree = _tree_entries(read, split.global_options, before.head)
    after_tree = _tree_entries(read, split.global_options, after.head)
    if before_index is None or after_index is None or before_tree is None or after_tree is None:
        return False
    trees = _TreeContext(before_tree, after_tree, before_index, after_index)
    if options.pathspecs and not options.include_paths:
        return _named_only_commit_matches(read, split, options, (before.head, after.head), trees)
    if after_index != after_tree or not _staged_paths_match_commit(
        read, split.global_options, trees, after.places.way_up_to_the_work_tree or ""
    ):
        return False
    if options.all_tracked and not _work_tree_matches_index(read, split.global_options):
        return False
    if (
        options.include_paths
        and options.pathspecs
        and not _work_tree_matches_index(read, split.global_options, options.pathspecs)
    ):
        return False
    return options.allow_empty or options.amends or after_tree != before_tree


def commit_landed(
    read: GitRead, split: SplitCommand, before: RepositorySnapshot, after: RepositorySnapshot, cwd: str | None = None
) -> bool:
    if not after.head or after.head == before.head or not _is_on_the_same_branch_or_stays_detached(before, after):
        return False
    options = _parse_commit_options(split.arguments)
    if options.has_pathspec_from_file:
        return False
    message = read_listing(read, split.global_options, [*COMMIT_MESSAGE_READ, after.head])
    if message is None or not _message_matches(options, split.global_options, cwd, message):
        return False
    if not _reflog_and_parents_match(read, split.global_options, options, (before.head, after.head), message):
        return False
    return _tree_and_index_match(read, split, options, before, after)
