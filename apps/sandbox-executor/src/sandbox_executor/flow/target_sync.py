from __future__ import annotations

import logging
import time

from sandbox_executor.flow.host_flow_records import _record_resolved_merge
from sandbox_executor.flow.target_probe import TargetProbe, probe_target
from sandbox_executor.flow.target_sync_merge import merge_target
from sandbox_executor.flow.target_sync_result import SyncBoundary, SyncRequest, SyncResult
from sandbox_executor.flow.telemetry import record_overhead_to_dir

logger = logging.getLogger(__name__)


def _preflight_sync(
    worktree: str,
    target_branch: str,
    boundary: SyncBoundary,
    last_probe: TargetProbe | None = None,
    *,
    head_ref: str = "HEAD",
) -> tuple[TargetProbe, SyncResult | None]:
    started = time.monotonic()
    try:
        probe = probe_target(worktree, target_branch, last_probe, head_ref=head_ref)
    finally:
        elapsed = time.monotonic() - started
        record_overhead_to_dir(worktree, boundary.value, "git_sync_push", elapsed, detail=f"probe {target_branch}")
    if not probe.moved:
        return probe, SyncResult("unchanged", probe.head_sha, probe.head_sha, probe.target_sha, probe=probe)
    # why: a conflict-free target that moved mid-stage is merged at the next stage boundary instead of every turn
    if boundary is SyncBoundary.TURN and not probe.conflicted_paths:
        return probe, SyncResult("deferred", probe.head_sha, probe.head_sha, probe.target_sha, probe=probe)
    return probe, None


def sync_with_target(request: SyncRequest, *, probe: TargetProbe | None = None) -> SyncResult:
    if probe is None:
        probe, early = _preflight_sync(request.worktree, request.target_branch, request.boundary, request.last_probe)
        if early is not None:
            return early
    started = time.monotonic()
    status = "raised"
    try:
        result = merge_target(request, probe)
        status = result.status
    finally:
        elapsed = time.monotonic() - started
        merge_detail = f"merge {request.branch} with {request.target_branch}: {status}"
        record_overhead_to_dir(request.worktree, request.boundary.value, "git_sync_push", elapsed, detail=merge_detail)
    _record_resolved_merge(request.worktree, result)
    logger.info(
        "target sync of '%s' with '%s' at %s: %s in %.1f s",
        request.branch,
        request.target_branch,
        request.boundary.value,
        result.status,
        elapsed,
    )
    return result
