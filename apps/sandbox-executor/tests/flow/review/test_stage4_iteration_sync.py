from __future__ import annotations

from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext, sync_after_resolver_turn, sync_iteration_mergeability
from sandbox_executor.flow.review import sync_points
from sandbox_executor.flow.review.approval_gates import DiffGate, record_diff_gate
from sandbox_executor.flow.review.main_baseline_guard import BaselineSeams, baseline_sync_refusal
from sandbox_executor.flow.target_sync_result import SyncBoundary
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _git
from tests.flow.sync_boundary_repos import CLEAN_TARGET_MOVE, CODE_BASE, FLOW_CODE
from tests.flow_repo_templates import FlowCommit, flow_history_copy
from tests.ledger_conflict_repos import FLOW_BRANCH

CLEAN_MERGEABILITY = {"mergeable": "MERGEABLE", "merge_state_status": "CLEAN", "is_dirty": False}


def _ctx(work: Path) -> FlowContext:
    return FlowContext(
        target_worktree=str(work),
        intent_data={"intent_id": "I-194", "slug": "stage4-sync", "target_branch": "main"},
        execution_branch=FLOW_BRANCH,
        agent="claude-agent",
        model="claude-opus-5-5",
        token_reduce=False,
    )


def test_sync_iteration_mergeability_merges_clean_moved_base_so_local_check_matches_merge_ref(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    base_only_path = "src/base_only.py"
    moved_base = FlowCommit("main", {base_only_path: "ADDED_ON_MAIN = True\n"}, "main adds new module")
    pr_commit = FlowCommit(
        FLOW_BRANCH,
        {"src/app.py": "x = 1\n", "src/pr_guard.py": f"FORBIDDEN = {base_only_path!r}\n"},
        "pr change with base-sensitive check",
    )
    repos = flow_history_copy(tmp_path_factory, tmp_path, CODE_BASE, (moved_base, pr_commit))
    main_sha, before_sha = repos.shas
    assert not (repos.work / base_only_path).exists()

    probe_calls = 0

    def mergeability_probe() -> dict[str, object]:
        nonlocal probe_calls
        probe_calls += 1
        return dict(CLEAN_MERGEABILITY)

    updated, mergeability, is_dirty, sync_error = sync_iteration_mergeability(
        _ctx(repos.work),
        ReviewTarget(raw=FLOW_BRANCH, head_branch=FLOW_BRANCH, head_sha=before_sha),
        "main",
        1,
        mergeability_probe,
    )

    assert sync_error is None
    assert is_dirty is False
    assert mergeability["merge_state_status"] == "CLEAN"
    assert updated is not None and updated.head_sha != before_sha
    assert probe_calls == 2
    assert _git(repos.work, "rev-list", "--parents", "-n", "1", updated.head_sha).split() == [
        updated.head_sha,
        before_sha,
        main_sha,
    ]
    assert _git(repos.origin, "rev-parse", f"refs/heads/{FLOW_BRANCH}") == updated.head_sha
    assert _git(repos.work, "rev-parse", "HEAD") == updated.head_sha
    assert (repos.work / base_only_path).exists()


def test_sync_after_resolver_turn_and_turn_boundary_keep_deferring_clean_moved_base(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    repos = flow_history_copy(tmp_path_factory, tmp_path, CODE_BASE, (CLEAN_TARGET_MOVE, FLOW_CODE))
    before_sha = repos.shas[1]
    ctx = _ctx(repos.work)

    turn_result = sync_points.sync_review_head(ctx, FLOW_BRANCH, "main", SyncBoundary.TURN)
    assert (turn_result.status, turn_result.head_before, turn_result.head_after) == (
        "deferred",
        before_sha,
        before_sha,
    )

    updated, sync_error = sync_after_resolver_turn(
        ctx, ReviewTarget(raw=FLOW_BRANCH, head_branch=FLOW_BRANCH, head_sha=before_sha), "main", 1
    )

    assert sync_error is None
    assert updated is not None and updated.head_sha == before_sha
    assert _git(repos.work, "rev-parse", FLOW_BRANCH) == before_sha
    assert _git(repos.origin, "rev-parse", f"refs/heads/{FLOW_BRANCH}") == before_sha
    assert not (repos.work / "docs/clean.md").exists()


def test_sync_iteration_mergeability_defers_when_approved_head_hits_red_main_baseline(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    repos = flow_history_copy(tmp_path_factory, tmp_path, CODE_BASE, (CLEAN_TARGET_MOVE, FLOW_CODE))
    before_sha = repos.shas[1]
    ctx = _ctx(repos.work)
    record_diff_gate(ctx, DiffGate(True, before_sha, None, "main"))
    red_seams = BaselineSeams(
        probe=lambda _sha: [{"name": "hygiene", "status": "completed", "conclusion": "failure", "run_id": "21"}],
        failing_paths=lambda _run_id: ("docs/clean.md",),
    )
    monkeypatch.setattr(
        sync_points, "baseline_sync_refusal", lambda context, probe: baseline_sync_refusal(context, probe, red_seams)
    )
    probe_calls = 0

    def mergeability_probe() -> dict[str, object]:
        nonlocal probe_calls
        probe_calls += 1
        return dict(CLEAN_MERGEABILITY)

    updated, _, is_dirty, sync_error = sync_iteration_mergeability(
        ctx, ReviewTarget(raw=FLOW_BRANCH, head_branch=FLOW_BRANCH, head_sha=before_sha), "main", 1, mergeability_probe
    )

    assert sync_error is None
    assert is_dirty is False
    assert updated is not None and updated.head_sha == before_sha
    assert probe_calls == 1
    assert _git(repos.work, "rev-parse", FLOW_BRANCH) == before_sha
    assert ctx.review_state["main_baseline"]["head_sha"] == before_sha


def test_sync_iteration_mergeability_is_noop_when_target_has_not_moved(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    repos = flow_history_copy(tmp_path_factory, tmp_path, CODE_BASE, (FLOW_CODE,))
    before_sha = repos.shas[0]
    probe_calls = 0

    def mergeability_probe() -> dict[str, object]:
        nonlocal probe_calls
        probe_calls += 1
        return dict(CLEAN_MERGEABILITY)

    updated, _, is_dirty, sync_error = sync_iteration_mergeability(
        _ctx(repos.work),
        ReviewTarget(raw=FLOW_BRANCH, head_branch=FLOW_BRANCH, head_sha=before_sha),
        "main",
        1,
        mergeability_probe,
    )

    assert sync_error is None
    assert is_dirty is False
    assert updated is not None and updated.head_sha == before_sha
    assert probe_calls == 1
    assert _git(repos.work, "rev-parse", FLOW_BRANCH) == before_sha
