from __future__ import annotations

import os
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from sandbox_executor.git_retry_state import (
    CLONE_DESTINATION_EXISTS,
    CLONE_DESTINATION_UNKNOWN,
    READ_ONLY_SUBCOMMANDS,
    GitProbe,
    GitRead,
    SplitCommand,
    clone_destination,
    options_before_paths,
    read_answer,
    read_head,
    read_listing,
    reader_rewrites_at_most_one_told_file,
    reads_standard_input,
    split_global_options,
)

UNREADABLE_PROOF = "the proof could not be read"
NOT_ON_THE_RETRY_LIST = "git {subcommand} is not on the retry list"
STANDARD_INPUT_NOT_HELD = "the command reads standard input that the caller does not hold for a second run"
OUTPUT_NOT_REWRITTEN = "git {subcommand} writes output that a second run is not known to rewrite"
HOOK_COULD_HAVE_RUN = "a hook could have run and changed something outside the repository"
FIRST_RUN_CHANGED = "the first run changed {parts}"
READ_IN_ANOTHER_PLACE = "the proof after the first run was read in another repository, index or object directory"

# why: git answers the redirecting variables here, so a proof read under another environment names another place
REPOSITORY_PLACES_READ = (
    "rev-parse",
    "--is-inside-work-tree",
    "--git-path",
    "hooks",
    "--path-format=absolute",
    "--show-toplevel",
    "--git-path",
    "hooks",
    "--absolute-git-dir",
    "--git-path",
    "index",
    "--git-path",
    "objects",
)
REF_LISTING = ("for-each-ref", "--format=%(objectname) %(refname)")
# why: without a pathspec only the working directory is listed, and :/ lists nothing under literal pathspecs
INDEX_LISTING_UNDER = ("ls-files", "--stage", "--full-name", "--")
WORK_TREE_LISTING_UNDER = (
    "ls-files",
    "--modified",
    "--deleted",
    "--others",
    "--exclude-standard",
    "--full-name",
    "-z",
    "--",
)

# why: the four proof parts cover everything these commands write; config, sequencer state and a remote are not proven
_ELIGIBLE_WRITERS = frozenset({"fetch", "commit", "add"})
# why: a plain checkout may move a branch or overwrite files; only a detached checkout restarts cleanly
_ELIGIBLE_CHECKOUT_OPTION = "--detach"

_PLACES_ANSWERED = 7
_INSIDE_WORK_TREE = "true"
_HOOK_NAME = re.compile(r"[a-z0-9-]+")
_HOOKS_SKIPPED_WITHOUT_VERIFICATION = frozenset({"pre-commit", "commit-msg"})
_NO_VERIFICATION_OPTIONS = frozenset({"--no-verify", "-n"})
_VERIFICATION_OPTION = "--verify"
_SHORT_OPTION_CLUSTER = re.compile(r"-[^-].+")
_COMMIT_OPTIONS_WITH_VALUE = frozenset(
    {
        "-m",
        "--message",
        "-F",
        "--file",
        "-C",
        "--reuse-message",
        "-c",
        "--reedit-message",
        "-t",
        "--template",
        "--author",
        "--date",
        "--cleanup",
        "--fixup",
        "--squash",
        "--trailer",
        "--pathspec-from-file",
    }
)


@dataclass(frozen=True)
class WorkTreeEntry:
    path: str
    size: int | None
    modified_nanoseconds: int | None


@dataclass(frozen=True)
class RepositorySnapshot:
    places: tuple[str, ...]
    head: str
    index: str
    refs: str
    work_tree: tuple[WorkTreeEntry, ...]
    hook_could_run: bool


@dataclass(frozen=True)
class FirstRunRecord:
    refusal: str = ""
    snapshot: RepositorySnapshot | None = None


@dataclass(frozen=True)
class RetryVerdict:
    run_again: bool
    reason: str = ""
    commit_landed: bool = False


def _work_tree_entry(root: str, path: str) -> WorkTreeEntry:
    try:
        status = os.lstat(os.path.join(root, path))
    except (FileNotFoundError, NotADirectoryError):
        return WorkTreeEntry(path, None, None)
    return WorkTreeEntry(path, status.st_size, status.st_mtime_ns)


def _work_tree_entries(root: str, zero_terminated_listing: str) -> tuple[WorkTreeEntry, ...] | None:
    if not os.path.isdir(root):
        return None
    listed_paths = sorted(set(filter(None, zero_terminated_listing.split("\0"))))
    try:
        return tuple(_work_tree_entry(root, path) for path in listed_paths)
    except OSError:
        return None


def _skips_verification(commit_arguments: Sequence[str]) -> bool:
    skipped = False
    tokens = iter(options_before_paths(commit_arguments))
    for token in tokens:
        if token in _COMMIT_OPTIONS_WITH_VALUE:
            next(tokens, None)
            continue
        # why: the last letter of a cluster may take the next argument as its value, as in -am -n
        if _SHORT_OPTION_CLUSTER.fullmatch(token):
            return False
        if token in _NO_VERIFICATION_OPTIONS or token == _VERIFICATION_OPTION:
            skipped = token != _VERIFICATION_OPTION
    return skipped


def _runnable_hooks(hooks_directory: str) -> frozenset[str] | None:
    try:
        with os.scandir(hooks_directory) as entries:
            return frozenset(
                entry.name
                for entry in entries
                if _HOOK_NAME.fullmatch(entry.name) and entry.is_file() and os.access(entry.path, os.X_OK)
            )
    except (FileNotFoundError, NotADirectoryError):
        return frozenset()
    except OSError:
        return None


def _hook_could_run(split: SplitCommand, hooks_directories: Iterable[str]) -> bool | None:
    hooks: frozenset[str] = frozenset()
    for hooks_directory in hooks_directories:
        runnable = _runnable_hooks(hooks_directory)
        if runnable is None:
            return None
        hooks |= runnable
    if split.subcommand == "commit" and _skips_verification(split.arguments):
        hooks -= _HOOKS_SKIPPED_WITHOUT_VERIFICATION
    return bool(hooks)


def _repository_places(read: GitRead, global_options: list[str]) -> tuple[str, ...] | None:
    answer = read_listing(read, global_options, REPOSITORY_PLACES_READ)
    places = tuple(answer.splitlines()) if answer is not None else ()
    return places if len(places) == _PLACES_ANSWERED and all(places) else None


def read_snapshot(read: GitRead, split: SplitCommand) -> RepositorySnapshot | None:
    options = split.global_options
    places = _repository_places(read, options)
    if places is None:
        return None
    inside_work_tree, told_hooks_path, work_tree_root, hooks_directory = places[:4]
    hooks_directories = [hooks_directory]
    # why: outside the work tree a command that needs it moves to its top before a relative core.hooksPath is
    # why: looked up, while rev-parse and fetch stay where they were started, so both places can hold the hook
    if inside_work_tree != _INSIDE_WORK_TREE:
        hooks_directories.append(os.path.join(work_tree_root, told_hooks_path))
    head = read_head(read, options)
    index, refs, work_tree_listing = (
        read_listing(read, options, listing)
        for listing in ((*INDEX_LISTING_UNDER, work_tree_root), REF_LISTING, (*WORK_TREE_LISTING_UNDER, work_tree_root))
    )
    if head is None or index is None or refs is None or work_tree_listing is None:
        return None
    work_tree = _work_tree_entries(work_tree_root, work_tree_listing)
    hook_could_run = _hook_could_run(split, hooks_directories)
    if work_tree is None or hook_could_run is None:
        return None
    return RepositorySnapshot(places, head, index, refs, work_tree, hook_could_run)


def _has_expected_parent(read: GitRead, global_options: list[str], old_head: str) -> bool:
    parent = read_answer(read, global_options, ["rev-parse", "--verify", "-q", "HEAD^1"])
    if parent is None:
        return False
    if old_head:
        return parent.returncode == 0 and parent.stdout.strip() == old_head
    parents = read_listing(read, global_options, ["rev-list", "--parents", "-n", "1", "HEAD"])
    return parent.returncode == 1 and parents is not None and len(parents.split()) == 1


def commit_landed(read: GitRead, global_options: list[str], old_head: str) -> bool:
    new_head = read_head(read, global_options)
    if not new_head or new_head == old_head:
        return False
    if not _has_expected_parent(read, global_options, old_head):
        return False
    # why: the goal names diff-index --cached against the new HEAD as the proof that its tree is the index tree
    index_matches = read_answer(read, global_options, ["diff-index", "--cached", "--quiet", "HEAD"])
    return index_matches is not None and index_matches.returncode == 0


def _is_eligible_writer(split: SplitCommand) -> bool:
    if split.subcommand == "checkout":
        return _ELIGIBLE_CHECKOUT_OPTION in split.arguments
    return split.subcommand in _ELIGIBLE_WRITERS


def _clone_refusal(split: SplitCommand, probe: GitProbe | None) -> str:
    if probe is None:
        return UNREADABLE_PROOF
    destination = clone_destination(split.arguments, probe.cwd, split.global_options)
    if destination is None:
        return CLONE_DESTINATION_UNKNOWN
    return CLONE_DESTINATION_EXISTS if destination.exists() else ""


def _is_on_the_retry_list(split: SplitCommand) -> bool:
    if split.subcommand in READ_ONLY_SUBCOMMANDS or split.subcommand == "clone":
        return True
    return _is_eligible_writer(split)


def _refusal_known_before_the_first_run(split: SplitCommand, probe: GitProbe | None, input_is_held: bool) -> str:
    if reads_standard_input(split.subcommand, split.arguments) and not input_is_held:
        return STANDARD_INPUT_NOT_HELD
    if not _is_on_the_retry_list(split):
        return NOT_ON_THE_RETRY_LIST.format(subcommand=split.subcommand)
    if split.subcommand in READ_ONLY_SUBCOMMANDS:
        only_reads = reader_rewrites_at_most_one_told_file(split.subcommand, split.arguments)
        return "" if only_reads else OUTPUT_NOT_REWRITTEN.format(subcommand=split.subcommand)
    if split.subcommand == "clone":
        return _clone_refusal(split, probe)
    return "" if probe is not None else UNREADABLE_PROOF


def record_before_first_run(command: Sequence[str], probe: GitProbe | None, input_is_held: bool) -> FirstRunRecord:
    split = split_global_options(command)
    if split is None:
        return FirstRunRecord(NOT_ON_THE_RETRY_LIST.format(subcommand="command"))
    refusal = _refusal_known_before_the_first_run(split, probe, input_is_held)
    if refusal or probe is None or not _is_eligible_writer(split):
        return FirstRunRecord(refusal)
    return FirstRunRecord(snapshot=read_snapshot(probe.read, split))


def _changed_parts(before: RepositorySnapshot, after: RepositorySnapshot) -> list[str]:
    parts = (
        ("HEAD", before.head, after.head),
        ("the index", before.index, after.index),
        ("the work tree", before.work_tree, after.work_tree),
        ("a ref", before.refs, after.refs),
    )
    return [name for name, state_before, state_after in parts if state_before != state_after]


def _writer_verdict(split: SplitCommand, before: RepositorySnapshot | None, probe: GitProbe | None) -> RetryVerdict:
    if before is None or probe is None:
        return RetryVerdict(False, UNREADABLE_PROOF)
    read_after_failure = probe.after_failure_reader()
    after = read_snapshot(read_after_failure, split)
    if after is None:
        return RetryVerdict(False, UNREADABLE_PROOF)
    if after.places != before.places:
        return RetryVerdict(False, READ_IN_ANOTHER_PLACE)
    changed = _changed_parts(before, after)
    if not changed:
        hook_could_run = before.hook_could_run or after.hook_could_run
        return RetryVerdict(not hook_could_run, HOOK_COULD_HAVE_RUN if hook_could_run else "")
    if split.subcommand == "commit" and commit_landed(read_after_failure, split.global_options, before.head):
        return RetryVerdict(False, commit_landed=True)
    return RetryVerdict(False, FIRST_RUN_CHANGED.format(parts=", ".join(changed)))


def decide_retry(command: Sequence[str], before: FirstRunRecord, probe: GitProbe | None) -> RetryVerdict:
    split = split_global_options(command)
    if before.refusal or split is None:
        return RetryVerdict(False, before.refusal)
    if split.subcommand in READ_ONLY_SUBCOMMANDS:
        return RetryVerdict(True)
    if split.subcommand == "clone":
        clone_refusal = _clone_refusal(split, probe)
        return RetryVerdict(not clone_refusal, clone_refusal)
    return _writer_verdict(split, before.snapshot, probe)
