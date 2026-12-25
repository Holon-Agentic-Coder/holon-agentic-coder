from __future__ import annotations

import functools
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from sandbox_executor.git_filter_reach import filter_could_run
from sandbox_executor.git_hook_reach import configured_programs, hook_could_run
from sandbox_executor.git_retry_record import (
    SYMBOLIC_REF_PREFIX,
    RepositorySnapshot,
    index_is_unchanged,
    read_record,
)
from sandbox_executor.git_retry_state import (
    CLONE_DESTINATION_EXISTS,
    CLONE_DESTINATION_UNKNOWN,
    READ_ONLY_SUBCOMMANDS,
    GitProbe,
    GitRead,
    SplitCommand,
    clone_destination,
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
CONFIGURED_PROGRAM_COULD_HAVE_RUN = "a configured program could have run"
FIRST_RUN_CHANGED = "the first run changed {parts}"
READ_IN_ANOTHER_PLACE = "the proof after the first run was read in another repository, index or object directory"

# why: the proof parts cover everything these commands write; sequencer state and a remote are not proven
_ELIGIBLE_WRITERS = frozenset({"fetch", "commit", "add"})
# why: a plain checkout may move a branch or overwrite files; only a detached checkout restarts cleanly
_ELIGIBLE_CHECKOUT_OPTION = "--detach"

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


@dataclass(frozen=True)
class FirstRunRecord:
    refusal: str = ""
    snapshot: RepositorySnapshot | None = None


@dataclass(frozen=True)
class RetryVerdict:
    run_again: bool
    reason: str = ""
    commit_landed: bool = False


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


def _parents_fit_some_commit(
    parents: list[str], old_head: str, parents_of_old_head: Callable[[], list[str] | None]
) -> bool:
    if not old_head:
        return not parents
    return parents[:1] == [old_head] or parents == parents_of_old_head()


def _is_logged_with_its_own_message(read: GitRead, global_options: list[str], subject: str, commit: str) -> bool:
    message = read_listing(read, global_options, [*COMMIT_MESSAGE_READ, commit]) or ""
    first_line = _BLANKS_IN_A_REFLOG_ENTRY.sub(" ", message.split("\n", 1)[0]).strip(" ")
    return bool(first_line) and subject.endswith(f": {first_line}")


def _is_on_the_same_branch_or_stays_detached(before: RepositorySnapshot, after: RepositorySnapshot) -> bool:
    head_files = (before.head_file.strip(), after.head_file.strip())
    if any(head_file.startswith(SYMBOLIC_REF_PREFIX) for head_file in head_files):
        return head_files[0] == head_files[1]
    return True


def _commit_landed(
    read: GitRead, global_options: list[str], before: RepositorySnapshot, after: RepositorySnapshot
) -> bool:
    if not after.head or after.head == before.head or not _is_on_the_same_branch_or_stays_detached(before, after):
        return False
    newest_entry = read_listing(read, global_options, NEWEST_HEAD_REFLOG_ENTRY_READ) or ""
    told = newest_entry.removesuffix("\n").split("\0")
    # why: without an entry for the new HEAD nothing tells a commit from a reset to a commit that existed before
    if len(told) != _REFLOG_ENTRY_FIELDS or told[0] != after.head:
        return False
    subject, parents = told[2], told[1].split()
    parents_of_old_head = functools.partial(_parents_of, read, global_options, before.head)
    by_a_commit = _ENTRY_OF_A_COMMIT.fullmatch(subject)
    if by_a_commit:
        return _parents_fit_the_action(by_a_commit["action"], parents, before.head, parents_of_old_head)
    # why: under GIT_REFLOG_ACTION every command logs the caller's words; only a commit ends them with its own message
    if not _is_logged_with_its_own_message(read, global_options, subject, after.head):
        return False
    return _parents_fit_some_commit(parents, before.head, parents_of_old_head)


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
    # why: a commit that lands before its object read fails is done also when its second run is refused
    is_recorded = split.subcommand == "commit" or (not refusal and _is_eligible_writer(split))
    if probe is None or not is_recorded:
        return FirstRunRecord(refusal)
    return FirstRunRecord(refusal, read_record(probe.read, split.global_options, _lists_the_work_tree(split)))


def _changed_parts(before: RepositorySnapshot, after: RepositorySnapshot) -> list[str]:
    parts = (
        ("HEAD", (before.head, before.head_file) == (after.head, after.head_file)),
        ("the index", index_is_unchanged(before.index, after.index)),
        ("the work tree", before.work_tree == after.work_tree),
        ("a ref", before.refs == after.refs),
        ("the configuration", before.configuration == after.configuration),
    )
    return [name for name, is_unchanged in parts if not is_unchanged]


def _program_that_could_have_run(
    split: SplitCommand, before: RepositorySnapshot, after: RepositorySnapshot, read_after_failure: GitRead
) -> str:
    if hook_could_run(split, before.executable_hooks | after.executable_hooks):
        return HOOK_COULD_HAVE_RUN
    configured = configured_programs(read_after_failure, split.global_options)
    # why: a hook named in the configuration runs like one in the hooks directory, in a bare repository as well
    if configured.holds_a_hook:
        return HOOK_COULD_HAVE_RUN
    # why: a filter or a file system monitor writes where the record does not look, unless the work tree was listed
    work_tree_is_known_unchanged = after.places.is_bare or _lists_the_work_tree(split)
    if work_tree_is_known_unchanged:
        return ""
    if configured.starts_a_file_system_monitor:
        return CONFIGURED_PROGRAM_COULD_HAVE_RUN
    if filter_could_run(split, after.places, configured.configured_filters, read_after_failure):
        return CONFIGURED_PROGRAM_COULD_HAVE_RUN
    return ""


def _reason_not_to_run_again(
    split: SplitCommand, before: RepositorySnapshot, after: RepositorySnapshot, read_after_failure: GitRead
) -> str:
    changed = _changed_parts(before, after)
    if changed:
        return FIRST_RUN_CHANGED.format(parts=", ".join(changed))
    return _program_that_could_have_run(split, before, after, read_after_failure)


def _writer_verdict(split: SplitCommand, before: FirstRunRecord, probe: GitProbe | None) -> RetryVerdict:
    recorded = before.snapshot
    if recorded is None or probe is None:
        return RetryVerdict(False, before.refusal or UNREADABLE_PROOF)
    read_after_failure = probe.after_failure_reader()
    after = read_record(read_after_failure, split.global_options, _lists_the_work_tree(split))
    if after is None or after.places != recorded.places:
        return RetryVerdict(False, before.refusal or (UNREADABLE_PROOF if after is None else READ_IN_ANOTHER_PLACE))
    if split.subcommand == "commit" and _commit_landed(read_after_failure, split.global_options, recorded, after):
        return RetryVerdict(False, commit_landed=True)
    reason = before.refusal or _reason_not_to_run_again(split, recorded, after, read_after_failure)
    return RetryVerdict(not reason, reason)


def decide_retry(command: Sequence[str], before: FirstRunRecord, probe: GitProbe | None) -> RetryVerdict:
    split = split_global_options(command)
    if split is None:
        return RetryVerdict(False, before.refusal)
    # why: a commit that landed is done, whatever refuses its second run
    if split.subcommand == "commit":
        return _writer_verdict(split, before, probe)
    if before.refusal:
        return RetryVerdict(False, before.refusal)
    if split.subcommand in READ_ONLY_SUBCOMMANDS:
        return RetryVerdict(True)
    if split.subcommand == "clone":
        clone_refusal = _clone_refusal(split, probe)
        return RetryVerdict(not clone_refusal, clone_refusal)
    return _writer_verdict(split, before, probe)
