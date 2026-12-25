from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sandbox_executor.git_retry_record import RepositorySnapshot, index_is_unchanged, read_record
from sandbox_executor.git_retry_state import (
    CLONE_DESTINATION_EXISTS,
    CLONE_DESTINATION_UNKNOWN,
    READ_ONLY_SUBCOMMANDS,
    GitProbe,
    GitRead,
    SplitCommand,
    clone_destination,
    options_with_next_argument,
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

# why: the proof parts cover everything these commands write; sequencer state and a remote are not proven
_ELIGIBLE_WRITERS = frozenset({"fetch", "commit", "add"})
# why: a plain checkout may move a branch or overwrite files; only a detached checkout restarts cleanly
_ELIGIBLE_CHECKOUT_OPTION = "--detach"

_HOOKS_SKIPPED_WITHOUT_VERIFICATION = frozenset({"pre-commit", "commit-msg"})
_NO_VERIFICATION_OPTIONS = frozenset({"--no-verify", "-n"})
_VERIFICATION_OPTION = "--verify"


@dataclass(frozen=True)
class FirstRunRecord:
    refusal: str = ""
    snapshot: RepositorySnapshot | None = None


@dataclass(frozen=True)
class RetryVerdict:
    run_again: bool
    reason: str = ""
    commit_landed: bool = False


def _skips_verification(commit_arguments: Sequence[str]) -> bool:
    skipped = False
    for token, _ in options_with_next_argument("commit", commit_arguments):
        if token in _NO_VERIFICATION_OPTIONS or token == _VERIFICATION_OPTION:
            skipped = token != _VERIFICATION_OPTION
    return skipped


def _hook_could_run(split: SplitCommand, executable_hooks: frozenset[str]) -> bool:
    if split.subcommand == "commit" and _skips_verification(split.arguments):
        executable_hooks -= _HOOKS_SKIPPED_WITHOUT_VERIFICATION
    return bool(executable_hooks)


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


# why: only a checkout rewrites files of the work tree; listing it for the other writers costs a walk over every file
def _lists_the_work_tree(split: SplitCommand) -> bool:
    return split.subcommand == "checkout"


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
    return FirstRunRecord(snapshot=read_record(probe.read, split.global_options, _lists_the_work_tree(split)))


def _changed_parts(before: RepositorySnapshot, after: RepositorySnapshot) -> list[str]:
    parts = (
        ("HEAD", (before.head, before.head_file) == (after.head, after.head_file)),
        ("the index", index_is_unchanged(before.index, after.index)),
        ("the work tree", before.work_tree == after.work_tree),
        ("a ref", before.refs == after.refs),
        ("the configuration", before.configuration == after.configuration),
    )
    return [name for name, is_unchanged in parts if not is_unchanged]


def _writer_verdict(split: SplitCommand, before: RepositorySnapshot | None, probe: GitProbe | None) -> RetryVerdict:
    if before is None or probe is None:
        return RetryVerdict(False, UNREADABLE_PROOF)
    read_after_failure = probe.after_failure_reader()
    after = read_record(read_after_failure, split.global_options, _lists_the_work_tree(split))
    if after is None:
        return RetryVerdict(False, UNREADABLE_PROOF)
    if after.places != before.places:
        return RetryVerdict(False, READ_IN_ANOTHER_PLACE)
    changed = _changed_parts(before, after)
    if not changed:
        hook_could_run = _hook_could_run(split, before.executable_hooks | after.executable_hooks)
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
