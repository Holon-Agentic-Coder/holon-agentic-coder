from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from sandbox_executor.flow.conflict_classes import classify_merge_conflicts
from sandbox_executor.flow.conflict_classes_resolve import resolve_mechanical
from sandbox_executor.flow.host_remote import push_commit
from sandbox_executor.flow.merge_git import git_out, has_conflict_markers
from sandbox_executor.flow.resolved_merge_record import (
    _record_resolved_merge,
    _record_staged_merge,
    _record_what_a_hook_changed,
)
from sandbox_executor.flow.target_probe import TargetProbe, probe_target
from sandbox_executor.flow.target_sync_record import append_sync_row
from sandbox_executor.flow.target_sync_result import SyncRequest, SyncResult
from sandbox_executor.git import run_git
from sandbox_executor.ledger.fragments import ledger_commit_paths
from sandbox_executor.ledger.promoted_fragment import PromotedFragmentRefused
from sandbox_executor.merge_commit_guard import (
    MergeGuardError,
    MergeRecord,
    end_failed_merge,
    record_merge,
    recorded_merge,
    resumed_merge,
    settle_leftover_merge,
    start_merge,
    verify_merge_commit,
)
from sandbox_executor.plan_paths import SYNC_MERGE_PREFIX
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.turn_identity import turn_identity as _turn_identity

logger = logging.getLogger(__name__)

_Step = Callable[[SyncRequest, TargetProbe, SyncResult], SyncResult]


@dataclass(frozen=True)
class _OpenedMerge:
    record: MergeRecord
    scan: tuple[str, ...] = ()
    is_adopted: bool = False


def merge_in_progress(worktree: str) -> bool:
    return run_git(["rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=worktree, check=False).returncode == 0


def unmerged_paths(worktree: str) -> list[str]:
    return [path for path in git_out(worktree, "diff", "--name-only", "--diff-filter=U", "-z").split("\0") if path]


def merge_verification_error(worktree: str, conflicted_paths: tuple[str, ...] | list[str]) -> str:
    remaining = unmerged_paths(worktree)
    if remaining:
        return f"unmerged paths remain: {', '.join(remaining)}"
    # why: only conflicted paths are scanned, so a cleanly merged file with marker-like lines never blocks every sync
    files = [(p, Path(worktree) / p) for p in conflicted_paths]
    marked = [p for p, file in files if file.is_file() and has_conflict_markers(file)]
    return f"conflict markers remain in: {', '.join(marked)}" if marked else ""


def abort_merge(worktree: str) -> None:
    if merge_in_progress(worktree):
        git = functools.partial(run_git, cwd=worktree, check=False)
        # why: ended through the guard, so no record of the ended merge stays and makes the host refuse the branch
        end_failed_merge(git, resumed_merge(git))


def _resolve(request: SyncRequest, probe: TargetProbe, result: SyncResult, record: MergeRecord) -> SyncResult:
    conflicted = unmerged_paths(request.worktree)
    try:
        outcome = resolve_mechanical(request.worktree, classify_merge_conflicts(request.worktree, conflicted))
    except PromotedFragmentRefused as exc:
        return replace(result, status="blocked", error=str(exc), conflicted_paths=tuple(conflicted))
    resolutions = tuple((path, cls.value, "mechanical") for path, cls in outcome.resolved)
    result = replace(result, conflicted_paths=tuple(conflicted), resolutions=resolutions)
    if not outcome.code_paths:
        return result
    with _turn_identity(stage=request.stage):
        code = request.code_resolver(request.worktree, list(outcome.code_paths), probe)
    if code.resolved:
        # why: a resumed merge finds its conflicts again, but nothing else tells which other files the resolver edited
        _record_staged_merge(request.worktree, record, sorted(code.test_edits))
    result = replace(
        result,
        code_paths=tuple(outcome.code_paths),
        resolver_test_edits=tuple(code.test_edits),
        resolver_tier=code.tier,
        attempts=code.attempts,
        test_result=code.test_result,
        test_mode=code.test_mode,
        test_seconds=code.test_seconds,
        test_runs=code.test_runs,
    )
    if not code.resolved:
        return replace(result, status="blocked", error=f"code conflicts unresolved: {', '.join(outcome.code_paths)}")
    code_resolutions = tuple((path, "code", code.tier or "code_resolver") for path in outcome.code_paths)
    return replace(result, resolutions=resolutions + code_resolutions)


def _commit_message(probe: TargetProbe, result: SyncResult) -> str:
    classes = sorted({cls for _, cls, _ in result.resolutions}) or ["clean"]
    return f"{SYNC_MERGE_PREFIX}{probe.target_ref} at {probe.target_sha[:12]} ({', '.join(classes)})"


def _commit_and_push(request: SyncRequest, probe: TargetProbe, result: SyncResult, opened: _OpenedMerge) -> SyncResult:
    # why: the row joins the merge commit, so its success records the local commit and a push failure is reported
    # why: by the returned blocked result, not by a second row
    git = functools.partial(run_git, cwd=request.worktree, check=False)
    record = resumed_merge(git)
    if record != opened.record:
        # why: a resolver container can write the branch, MERGE_HEAD and the merge record, and would choose what the
        # why: host publishes
        started, found = (f"{merge.merged_tip} into {merge.head}" for merge in (opened.record, record))
        raise RuntimeError(f"the open merge on branch '{request.branch}' was changed from {started} to {found}")
    # why: recorded for each content before the worktree gets it, so no stop of the host leaves it without its record
    resolved = _record_resolved_merge(request.worktree, record, result, opened.is_adopted)
    result = append_sync_row(request, replace(result, status="merged"))
    ledger_paths = list(ledger_commit_paths(request.worktree, "executions.jsonl"))
    resolved = _record_staged_merge(request.worktree, record, resolved, ledger_paths)
    git(["add", "--", *ledger_paths])
    commit = git(["commit", "--no-edit", "-m", _commit_message(probe, result)])
    ending = verify_merge_commit(git, record)
    if not ending.landed:
        git_text = redact_agent_secrets((commit.stderr or "").strip())
        raise RuntimeError(f"merge commit failed: {git_text} {ending.message}")
    # why: once the merge commit with its row has landed, a later error keeps the row id so the merge is never aborted
    try:
        head_after = git_out(request.worktree, "rev-parse", "HEAD").strip()
        _record_what_a_hook_changed(request.worktree, head_after, resolved)
        changed = git_out(request.worktree, "diff", "--name-only", "-z", f"{result.head_before}..{head_after}")
        result = replace(result, head_after=head_after, changed_paths=tuple(p for p in changed.split("\0") if p))
        if request.push:
            push_commit(request.worktree, head_after, request.branch)
    except Exception as exc:
        logger.warning("Target sync of %s merged locally but was not pushed: %s", request.branch, exc)
        detail = str(exc) or f"push failed: {type(exc).__name__}"
        error = f"push of the target sync merge commit of '{request.branch}' to origin failed: {detail}"
        # why: the row written before the push keeps the resolved paths; the blocked result describes only the push
        return replace(result, status="blocked", error=error, conflicted_paths=(), code_paths=())
    return result


def _changed_on_both_sides(worktree: str) -> tuple[str, ...]:
    base = git_out(worktree, "merge-base", "HEAD", "MERGE_HEAD").strip()
    ours, theirs = (
        git_out(worktree, "diff", "--name-only", "-z", base, side).split("\0") for side in ("HEAD", "MERGE_HEAD")
    )
    return tuple(p for p in theirs if p and p in set(ours)) if base else ()


def _complete(request: SyncRequest, probe: TargetProbe, result: SyncResult, opened: _OpenedMerge) -> SyncResult:
    result = _resolve(request, probe, result, opened.record)
    if result.status == "blocked":
        return result
    error = merge_verification_error(request.worktree, tuple(dict.fromkeys((*result.conflicted_paths, *opened.scan))))
    if error:
        return replace(result, status="blocked", error=error)
    return _commit_and_push(request, probe, result, opened)


def _merge_and_resolve(request: SyncRequest, probe: TargetProbe, result: SyncResult) -> SyncResult:
    message = _commit_message(probe, result)
    git = functools.partial(run_git, cwd=request.worktree, check=False)
    record = record_merge(git, probe.target_sha)
    # why: a --no-ff merge of the probed SHA, never a rebase or forced push; --no-commit lets the ledger row join it
    start = start_merge(git, record, ["merge", "--no-ff", "--no-commit", "-m", message, probe.target_sha])
    if not start.in_progress:
        end_failed_merge(git, record)
        error = "git merge did not start (is the worktree clean?)"
        return replace(result, status="blocked", error=f"{error}: {start.git_text}" if start.git_text else error)
    return _complete(request, probe, result, _OpenedMerge(record))


def _step_result(request: SyncRequest, probe: TargetProbe, step: _Step, started: SyncResult) -> SyncResult:
    try:
        return step(request, probe, started)
    except MergeGuardError:
        raise
    except Exception as exc:
        logger.warning("Target sync of %s aborted: %s", request.branch, exc)
        result = replace(started, status="blocked", error=str(exc))
        # why: a moved HEAD alone proves nothing; the guard judges a commit whose record is still stored
        settle_leftover_merge(functools.partial(run_git, cwd=request.worktree, check=False))
        head = git_out(request.worktree, "rev-parse", "HEAD").strip()
        # why: the merge commit with its row landed and was proven right, so it stays
        return replace(result, head_after=head) if head and head != probe.head_sha else result


def _stopped_by_the_guard(request: SyncRequest, started: SyncResult, error: MergeGuardError) -> SyncResult:
    logger.warning("Target sync of %s stopped by the merge guard: %s", request.branch, error)
    # why: no blocked row is committed, because a row on a wrong branch would be built on the stray commit
    return replace(started, status="blocked", error=str(error))


def _guarded(request: SyncRequest, probe: TargetProbe, step: _Step, *, record_blocked: bool = True) -> SyncResult:
    started = SyncResult("merged", probe.head_sha, probe.head_sha, probe.target_sha, probe=probe)
    try:
        result = _step_result(request, probe, step, started)
        if result.status != "blocked" or result.ledger_row_id or result.head_after != probe.head_sha:
            return result
        settle_leftover_merge(functools.partial(run_git, cwd=request.worktree, check=False))
    except MergeGuardError as exc:
        return _stopped_by_the_guard(request, started, exc)
    return _commit_blocked_row(request, append_sync_row(request, result)) if record_blocked else result


def _commit_blocked_row(request: SyncRequest, result: SyncResult) -> SyncResult:
    # why: the blocked row is committed alone, unpushed, so the next merge of a target that changed the ledger can start
    message = f"sync: record blocked target sync of {result.target_sha[:12]}"
    # why: the row may create its fragment, and an empty pathspec would make `git commit --` commit the whole index
    ledger_paths = ledger_commit_paths(request.worktree, "executions.jsonl")
    if not ledger_paths:
        logger.warning("Could not commit the blocked target_sync row: no ledger path exists")
        return result
    run_git(["add", "--", *ledger_paths], cwd=request.worktree, check=False)
    commit = run_git(["commit", "-q", "-m", message, "--", *ledger_paths], cwd=request.worktree, check=False)
    if commit.returncode != 0:
        logger.warning("Could not commit the blocked target_sync row: %s", (commit.stderr or "").strip())
        return result
    return replace(result, head_after=git_out(request.worktree, "rev-parse", "HEAD").strip() or result.head_after)


def merge_target(request: SyncRequest, probe: TargetProbe) -> SyncResult:
    # why: uncommitted tracked changes such as the running stage's ledger rows must never be swept into a sync commit
    if git_out(request.worktree, "status", "--porcelain", "--untracked-files=no").strip():
        logger.warning("Target sync of %s blocked: the worktree has uncommitted tracked changes", request.branch)
        error = "the worktree has uncommitted tracked changes; commit them before the target sync"
        return SyncResult("blocked", probe.head_sha, probe.head_sha, probe.target_sha, probe=probe, error=error)
    git = functools.partial(run_git, cwd=request.worktree, check=False)
    try:
        has_leftover = recorded_merge(git) is not None
        settle_leftover_merge(git)
    except MergeGuardError as exc:
        started = SyncResult("merged", probe.head_sha, probe.head_sha, probe.target_sha, probe=probe)
        return _stopped_by_the_guard(request, started, exc)
    if has_leftover:
        # why: settling may move HEAD, and the row, the changed paths and the conflicts must start from the settled one
        probe = probe_target(request.worktree, request.target_branch, fetch=False)
        if not probe.moved:
            return SyncResult("unchanged", probe.head_sha, probe.head_sha, probe.target_sha, probe=probe)
    return _guarded(request, probe, _merge_and_resolve)


def complete_merge(request: SyncRequest, probe: TargetProbe) -> SyncResult:
    # why: a path staged before the interruption is no longer unmerged, so every path changed on both sides is scanned
    scan = _changed_on_both_sides(request.worktree)

    def resumed(req: SyncRequest, prb: TargetProbe, res: SyncResult) -> SyncResult:
        record = resumed_merge(functools.partial(run_git, cwd=req.worktree, check=False))
        return _complete(req, prb, res, _OpenedMerge(record, scan, is_adopted=True))

    # why: an unfinishable resumed merge is aborted without a row because the caller redoes the sync
    return _guarded(request, probe, resumed, record_blocked=False)
