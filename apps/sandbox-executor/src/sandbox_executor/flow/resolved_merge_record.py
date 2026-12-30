from __future__ import annotations

import logging
import os
import shutil
import tempfile

from sandbox_executor.flow.host_flow_records import (
    _automatic_merge,
    _cause,
    _HostRecord,
    _HostRecordError,
    _merge_content_record,
    _merge_record,
    _restore_cut_history,
    _run_unforged_git,
    _scratch_repository,
)
from sandbox_executor.flow.host_remote import HostRemoteError
from sandbox_executor.flow.target_sync_result import SyncResult
from sandbox_executor.git import GitCommandError, run_git
from sandbox_executor.merge_commit_guard import MergeRecord

_logger = logging.getLogger(__name__)


def _log_unrecorded(merge: str, exc: Exception) -> None:
    reason = str(exc) if isinstance(exc, (_HostRecordError, HostRemoteError)) else _cause(exc)
    _logger.warning("The files resolved in the merge of %s count as edits: %s", merge, reason)


def _confirmed_conflicts(worktree: str, result: SyncResult, merge: MergeRecord, adopted: bool) -> set[str]:
    resolved = {path for path, _conflict_class, _tier in result.resolutions}
    parents, shown = [merge.head, merge.merged_tip], f"{merge.merged_tip} into {merge.head}"
    try:
        _restore_cut_history(worktree, merge.merged_tip, parents)
        # why: the index of the worktree is agent-writable, so an unmerged entry in it does not prove a conflict
        with _scratch_repository(worktree) as scratch:
            bases = _run_unforged_git(scratch, ["merge-base", "--all", *parents]).stdout.split()
            # why: git takes the attributes of the first parent, but the flow could forge a conflict with its own ones
            sources = [parents[0], *bases] if adopted else [None, parents[1]]
            merges = [_automatic_merge(scratch, parents, attributes_of) for attributes_of in sources]
    except (HostRemoteError, GitCommandError, OSError) as exc:
        _log_unrecorded(shown, exc)
        return set()
    told = all(merges) if adopted else any(merges)
    found = [merged[1] if merged else set() for merged in merges]
    conflicts = set.intersection(*found) if adopted else set.union(*found)
    if (unconfirmed := sorted(resolved - conflicts)) or not told:
        cause = f"an automatic merge of its parents {'shows no conflict in them' if told else 'gave no result'}"
        named = ", ".join(unconfirmed) or "The files resolved"
        _logger.warning("%s in the merge of %s count as edits: %s", named, shown, cause)
    # why: a conflict staged before the interruption is no longer unmerged, so no resolution names it
    return conflicts if adopted else resolved & conflicts


def _record_resolved_merge(worktree: str, merge: MergeRecord, result: SyncResult, adopted: bool = False) -> list[str]:
    needs_merging = adopted or bool(result.resolutions)
    if not (needs_merging or result.resolver_test_edits):
        return []
    confirmed = _confirmed_conflicts(worktree, result, merge, adopted) if needs_merging else set()
    try:
        # why: a host that stopped before the commit recorded this same content, and only it knew the resolver's edits
        earlier = _staged_merge_record(worktree, merge).read() if adopted else None
    except (_HostRecordError, GitCommandError, OSError) as exc:
        _log_unrecorded(f"{merge.merged_tip} into {merge.head}", exc)
        earlier = None
    listed = sorted(confirmed | set(result.resolver_test_edits) | set(earlier or ()))
    return _record_staged_merge(worktree, merge, listed)


def _tree_with(worktree: str, added: list[str]) -> str:
    if not added:
        return run_git(["write-tree"], cwd=worktree).stdout.strip()
    located = run_git(["rev-parse", "--path-format=absolute", "--git-path", "index"], cwd=worktree).stdout.strip()
    with tempfile.TemporaryDirectory() as scratch:
        # why: a host that stops between staging the files and recording them would leave a tree without a record
        env = {**os.environ, "GIT_INDEX_FILE": shutil.copy(located, scratch)}
        run_git(["add", "--", *added], cwd=worktree, env=env)
        return run_git(["write-tree"], cwd=worktree, env=env).stdout.strip()


def _staged_merge_record(worktree: str, merge: MergeRecord, added: list[str] | None = None) -> _HostRecord:
    tree = _tree_with(worktree, added or [])
    parents = [merge.head, merge.merged_tip]
    return _merge_content_record(worktree, tree, parents, f"{merge.merged_tip} into {merge.head}")


def _record_staged_merge(
    worktree: str, merge: MergeRecord, listed: list[str], added: list[str] | None = None
) -> list[str]:
    if not listed:
        return []
    try:
        _staged_merge_record(worktree, merge, added).write(listed)
    except (_HostRecordError, GitCommandError, OSError) as exc:
        _log_unrecorded(f"{merge.merged_tip} into {merge.head}", exc)
        return []
    return listed


def _record_what_a_hook_changed(worktree: str, merge_commit: str, listed: list[str]) -> None:
    if not listed:
        return
    try:
        # why: a commit hook of the repository can change the tree after it was recorded
        record = _merge_record(worktree, merge_commit)
        if record.read() is None:
            record.write(listed)
    except (_HostRecordError, GitCommandError, OSError) as exc:
        _log_unrecorded(merge_commit, exc)
