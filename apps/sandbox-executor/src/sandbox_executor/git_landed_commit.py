from __future__ import annotations

import functools
import os
import re
import struct
from collections.abc import Callable
from dataclasses import dataclass

from sandbox_executor.git_caller_content import (
    CommitPreRunContext,
    caller_content_matches_commit,
)
from sandbox_executor.git_commit_options import CommitOptions, parse_commit_options
from sandbox_executor.git_retry_record import SYMBOLIC_REF_PREFIX, RepositorySnapshot
from sandbox_executor.git_retry_state import GitRead, SplitCommand, read_listing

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
_HEX_DIGITS = frozenset("0123456789abcdef")
_OBJECT_ID_BYTES = {"sha1": 20, "sha256": 32}
_PACK_IDX_V2_MAGIC = b"\xfftOc\x00\x00\x00\x02"
_PACK_FANOUT = struct.Struct(">256I")
_OTHER_CONTENT_REASON = "commit {commit} may have landed with other content"


@dataclass(frozen=True)
class ObjectInventory:
    loose_objects: frozenset[str]
    pack_indexes: tuple[str, ...]
    has_alternates: bool


@dataclass(frozen=True)
class LandedCommitStatus:
    landed: bool
    reason: str = ""


def _has_non_empty_alternates(object_directory: str) -> bool:
    alternates_path = os.path.join(object_directory, "info", "alternates")
    try:
        with open(alternates_path, encoding="utf-8", errors="surrogateescape") as file:
            return any(line.strip() and not line.startswith("#") for line in file)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _read_pack_indexes(object_directory: str) -> tuple[str, ...]:
    pack_dir = os.path.join(object_directory, "pack")
    try:
        return tuple(os.path.join(pack_dir, name) for name in sorted(os.listdir(pack_dir)) if name.endswith(".idx"))
    except (FileNotFoundError, NotADirectoryError):
        return ()


def read_object_inventory(object_directory: str) -> ObjectInventory | None:
    try:
        loose: set[str] = set()
        for bucket in os.listdir(object_directory):
            if len(bucket) != 2 or not set(bucket) <= _HEX_DIGITS:
                continue
            bucket_path = os.path.join(object_directory, bucket)
            if os.path.isdir(bucket_path):
                loose.update(bucket + entry for entry in os.listdir(bucket_path))
        return ObjectInventory(
            frozenset(loose), _read_pack_indexes(object_directory), _has_non_empty_alternates(object_directory)
        )
    except OSError:
        return None


def _pack_idx_contains(idx_path: str, target: bytes, object_id_bytes: int) -> bool:
    try:
        with open(idx_path, "rb") as file:
            if file.read(len(_PACK_IDX_V2_MAGIC)) != _PACK_IDX_V2_MAGIC:
                return True
            fanout_raw = file.read(_PACK_FANOUT.size)
            if len(fanout_raw) != _PACK_FANOUT.size:
                return True
            fanout = _PACK_FANOUT.unpack(fanout_raw)
            first = target[0]
            lo = 0 if first == 0 else fanout[first - 1]
            hi = fanout[first]
            oids_offset = len(_PACK_IDX_V2_MAGIC) + _PACK_FANOUT.size
            while lo < hi:
                mid = (lo + hi) // 2
                file.seek(oids_offset + mid * object_id_bytes)
                candidate = file.read(object_id_bytes)
                if len(candidate) != object_id_bytes:
                    return True
                if candidate == target:
                    return True
                if candidate < target:
                    lo = mid + 1
                else:
                    hi = mid
            return False
    except OSError:
        return True


def _object_existed_before(object_id: str, inventory: ObjectInventory | None, object_id_bytes: int) -> bool:
    if inventory is None or inventory.has_alternates:
        return True
    if object_id in inventory.loose_objects:
        return True
    try:
        target = bytes.fromhex(object_id)
    except ValueError:
        return True
    if len(target) != object_id_bytes:
        return True
    return any(_pack_idx_contains(idx_path, target, object_id_bytes) for idx_path in inventory.pack_indexes)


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
    options: CommitOptions, parents: list[str], old_head: str, parents_of_old_head: Callable[[], list[str] | None]
) -> bool:
    if options.amends:
        return bool(old_head) and parents == parents_of_old_head()
    if not old_head:
        return not parents
    return parents == [old_head] or (len(parents) > 1 and parents[0] == old_head)


def _parents_fit_without_reflog(
    options: CommitOptions,
    parents: list[str],
    old_head: str,
    merge_heads: tuple[str, ...],
    parents_of_old_head: Callable[[], list[str] | None],
) -> bool:
    if options.amends:
        return bool(old_head) and not merge_heads and parents == parents_of_old_head()
    if not old_head:
        return not parents and not merge_heads
    if merge_heads:
        return parents == [old_head, *merge_heads]
    return parents == [old_head]


def _is_logged_with_its_own_message(subject: str, message: str) -> bool:
    first_line = _BLANKS_IN_A_REFLOG_ENTRY.sub(" ", message.split("\n", 1)[0]).strip(" ")
    return bool(first_line) and subject.endswith(f": {first_line}")


def _is_on_the_same_branch_or_stays_detached(before: RepositorySnapshot, after: RepositorySnapshot) -> bool:
    head_files = (before.head_file.strip(), after.head_file.strip())
    if any(head_file.startswith(SYMBOLIC_REF_PREFIX) for head_file in head_files):
        return head_files[0] == head_files[1]
    return True


def _reflog_proves_new_commit(
    read: GitRead,
    global_options: list[str],
    options: CommitOptions,
    heads: tuple[str, str],
    told: list[str],
) -> bool:
    before_head, after_head = heads
    parents_of_old_head = functools.partial(_parents_of, read, global_options, before_head)
    subject, parents = told[2], told[1].split()
    by_a_commit = _ENTRY_OF_A_COMMIT.fullmatch(subject)
    if by_a_commit:
        return _parents_fit_the_action(
            by_a_commit["action"], parents, before_head, parents_of_old_head
        ) and _parents_fit_commit_options(options, parents, before_head, parents_of_old_head)
    # why: under GIT_REFLOG_ACTION every command logs the caller's words; only a commit ends them with its message
    message = read_listing(read, global_options, [*COMMIT_MESSAGE_READ, after_head])
    if message is None or not _is_logged_with_its_own_message(subject, message):
        return False
    return _parents_fit_commit_options(options, parents, before_head, parents_of_old_head)


def _new_commit_proven(
    read: GitRead,
    global_options: list[str],
    options: CommitOptions,
    snapshots: tuple[RepositorySnapshot, RepositorySnapshot],
    pre_run: tuple[ObjectInventory | None, tuple[str, ...]],
) -> bool:
    before, after = snapshots
    inventory, merge_heads = pre_run
    newest_entry = read_listing(read, global_options, NEWEST_HEAD_REFLOG_ENTRY_READ)
    if newest_entry is None:
        return False
    told = newest_entry.removesuffix("\n").split("\0")
    if len(told) == _REFLOG_ENTRY_FIELDS and told[0] == after.head:
        return _reflog_proves_new_commit(read, global_options, options, (before.head, after.head), told)
    if newest_entry:
        return False
    object_id_bytes = _OBJECT_ID_BYTES.get(before.places.object_format)
    if object_id_bytes is None or _object_existed_before(after.head, inventory, object_id_bytes):
        return False
    parents = _parents_of(read, global_options, after.head)
    if parents is None:
        return False
    parents_of_old_head = functools.partial(_parents_of, read, global_options, before.head)
    return _parents_fit_without_reflog(options, parents, before.head, merge_heads, parents_of_old_head)


def commit_landed_status(
    read: GitRead,
    split: SplitCommand,
    snapshots: tuple[RepositorySnapshot, RepositorySnapshot],
    context: CommitPreRunContext | None,
    inventory: ObjectInventory | None = None,
) -> LandedCommitStatus:
    before, after = snapshots
    if (
        context is None
        or not after.head
        or after.head == before.head
        or not _is_on_the_same_branch_or_stays_detached(before, after)
    ):
        return LandedCommitStatus(False)
    options = parse_commit_options(split.arguments)
    if not _new_commit_proven(read, split.global_options, options, snapshots, (inventory, context.merge_heads)):
        return LandedCommitStatus(False)
    if caller_content_matches_commit(read, split, options, snapshots, context):
        return LandedCommitStatus(True)
    return LandedCommitStatus(False, _OTHER_CONTENT_REASON.format(commit=after.head))
