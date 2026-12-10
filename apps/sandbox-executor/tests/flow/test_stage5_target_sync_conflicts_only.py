from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.calibrate_target_sync import sync_before_calibration
from sandbox_executor.flow.review.approval_gates import DiffGate, record_diff_gate

from tests.flow.sync_boundary_repos import CLEAN_TARGET_MOVE, CODE_BASE, FLOW_CODE, ledger_conflict
from tests.flow_repo_templates import FlowCommit, flow_history_copy
from tests.ledger_conflict_repos import FLOW_BRANCH

START = "2026-12-10T00:00:00Z"


def _rev_parse(work: Path, ref: str) -> str:
    return subprocess.run(
        ["git", "rev-parse", ref], cwd=work, check=True, capture_output=True, text=True
    ).stdout.strip()


def _is_ancestor(work: Path, ancestor: str, descendant: str) -> bool:
    merged = subprocess.run(["git", "merge-base", "--is-ancestor", ancestor, descendant], cwd=work, check=False)
    return merged.returncode == 0


def _sync_before_calibration_over(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    commits: tuple[FlowCommit, ...],
) -> tuple[FlowContext, Path, str, list[tuple[str, bool]]]:
    repos = flow_history_copy(tmp_path_factory, tmp_path, CODE_BASE, commits)
    approved = _rev_parse(repos.work, FLOW_BRANCH)
    ctx = FlowContext(
        target_worktree=str(repos.work),
        intent_data={"intent_id": "I-1", "slug": "x", "target_branch": "main"},
        execution_branch=FLOW_BRANCH,
        token_reduce=False,
    )
    record_diff_gate(ctx, DiffGate(True, approved, None, "main"))
    gated: list[tuple[str, bool]] = []

    def merged_head_gate(_context: FlowContext, *, defer_ci_wait: bool = False) -> tuple[None, dict]:
        gated.append((_rev_parse(repos.work, FLOW_BRANCH), defer_ci_wait))
        return None, {}

    monkeypatch.setattr("sandbox_executor.flow.calibrate_target_sync.baseline_sync_refusal", lambda *_a: None)
    monkeypatch.setattr("sandbox_executor.flow.review_restart.stage5_merged_head_gate", merged_head_gate)
    assert sync_before_calibration(ctx, START) is None
    return ctx, repos.work, approved, gated


def test_a_conflict_free_target_move_leaves_the_approved_head_to_the_merge_queue(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, work, approved, gated = _sync_before_calibration_over(
        tmp_path, tmp_path_factory, monkeypatch, (CLEAN_TARGET_MOVE, FLOW_CODE)
    )
    target = _rev_parse(work, "origin/main")
    assert _rev_parse(work, FLOW_BRANCH) == approved
    assert _rev_parse(work, f"origin/{FLOW_BRANCH}") == approved
    assert gated == []
    assert "deferred_merged_head" not in ctx.review_state and "main_baseline" not in ctx.review_state
    notices = [line for line in ctx.logs if "merge queue" in line]
    assert len(notices) == 1 and target in notices[0] and approved in notices[0]


def test_a_conflicting_target_move_is_merged_and_gated_once_on_the_merged_head(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, work, approved, gated = _sync_before_calibration_over(
        tmp_path, tmp_path_factory, monkeypatch, (*ledger_conflict(1), FLOW_CODE)
    )
    merged = _rev_parse(work, FLOW_BRANCH)
    assert merged != approved
    assert _is_ancestor(work, approved, merged) and _is_ancestor(work, "origin/main", merged)
    assert gated == [(merged, True)]
    assert not any("merge queue" in line for line in ctx.logs)
