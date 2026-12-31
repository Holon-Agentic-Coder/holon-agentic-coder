from __future__ import annotations

import hashlib
import os
from collections.abc import Callable
from typing import Any

from sandbox_executor.flow.host_flow_records import _HostRecord, _HostRecordError, _RecordKind
from sandbox_executor.plan_paths import bare_branch

_PART_MERGES = _RecordKind(
    "flow-part-merges",
    "the record of the merged parts of plan branch",
    "plan_branch",
    "merge_commits",
)
_MERGED_STATUS = "merged"
_REVIEW_DONE_STATUS = "review_done"
_PENDING_STATUS = "pending"


def _part_merge_record(worktree: str, plan_branch: str) -> _HostRecord:
    plan = bare_branch(plan_branch)
    key = f"{os.path.realpath(worktree)}\0{plan}"
    return _HostRecord(worktree, _PART_MERGES, plan, hashlib.sha256(key.encode("utf-8")).hexdigest() + ".json")


def mark_part_merges_recorded(worktree: str, plan_branch: str) -> None:
    record = _part_merge_record(worktree, plan_branch)
    if record.read() is None:
        record.write(())


def read_part_merges(worktree: str, plan_branch: str) -> tuple[str, ...] | None:
    return _part_merge_record(worktree, plan_branch).read()


def record_part_merge(worktree: str, plan_branch: str, merge_commit: str | None) -> None:
    record = _part_merge_record(worktree, plan_branch)
    existing = record.read()
    if existing is None:
        return
    commit = str(merge_commit or "").strip()
    if not commit:
        raise _HostRecordError(
            f"the record of the merged parts of plan branch '{bare_branch(plan_branch)}' cannot be written: "
            "no merge commit was reported"
        )
    if commit in existing:
        return
    record.write((*existing, commit))


def record_merged_child(
    worktree: str, plan_branch: str, entry: dict[str, Any], merge_commit: str | None, dry_run: bool = False
) -> str | None:
    if dry_run:
        return None
    try:
        record_part_merge(worktree, plan_branch, merge_commit)
    except _HostRecordError as exc:
        entry["merge_error"] = str(exc)
        return str(exc)
    return None


def _demote_unrecorded_merged(
    worktree: str, plan_branch: str, progress: list[dict[str, Any]]
) -> tuple[set[str] | None, str | None]:
    try:
        recorded = read_part_merges(worktree, plan_branch)
    except _HostRecordError as exc:
        return None, str(exc)
    if recorded is None:
        return None, None
    recorded_set = set(recorded)
    for entry in progress:
        if entry.get("status") != _MERGED_STATUS:
            continue
        commit = str(entry.get("merge_commit") or "").strip()
        if commit and commit in recorded_set:
            continue
        entry["merge_commit"] = None
        entry["status"] = (
            _REVIEW_DONE_STATUS if entry.get("pr_number") or entry.get("execution_branch") else _PENDING_STATUS
        )
    return recorded_set, None


def reconcile_part_merges(
    context: Any,
    payload: dict[str, Any],
    reconcile: Callable[[str, list[dict[str, Any]], str], list[str]],
) -> str | None:
    worktree, plan_branch = context.target_worktree, str(payload["plan_branch"])
    progress = payload["children_progress"]
    recorded_set, error = _demote_unrecorded_merged(worktree, plan_branch, progress)
    if error is not None:
        return error
    for note in reconcile(worktree, progress, plan_branch):
        context.log(f"Stage 3: {note} (origin wins).")
    if recorded_set is None or context.dry_run:
        return None
    for entry in progress:
        if entry.get("status") != _MERGED_STATUS:
            continue
        commit = str(entry.get("merge_commit") or "").strip()
        if commit and commit in recorded_set:
            continue
        try:
            record_part_merge(worktree, plan_branch, commit)
        except _HostRecordError as exc:
            entry["status"] = _REVIEW_DONE_STATUS
            entry["merge_error"] = str(exc)
            return str(exc)
        recorded_set.add(commit)
    return None
