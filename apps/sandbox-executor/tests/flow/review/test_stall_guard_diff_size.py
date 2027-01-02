from __future__ import annotations

import os
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.budgets import ENV_TURN_STALL
from sandbox_executor.budgets_timer import BudgetBreach
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.stall_guard import _handle_all_stall_round, _stall_retry_refusal
from sandbox_executor.git import run_git
from sandbox_executor.review_ensemble_serialization import deserialize_reviewer_result, serialize_reviewer_result
from sandbox_executor.review_ensemble_types import ReviewerResult, ReviewerStatus
from sandbox_executor.review_target import ReviewTarget

from tests.review_fakes import failed_reviewers
from tests.review_loop_stubs import EXEC_TARGET

FABLE_MODEL = "claude-fable-5-2"
STALLED_HEAD_SHA = "stalled-head-26"


def _clear_holon_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith("HOLON_"):
            monkeypatch.delenv(key)


def _stalled_state(head_sha: str, *, diff_paths: int | None) -> _ReviewLoopState:
    stall_reason = f"review turn cut short: {BudgetBreach('review', 'stall', 920.0, 920.0).describe()}"
    state = _ReviewLoopState.create(1, 2, False, review_target=EXEC_TARGET)
    state.resolved_target = ReviewTarget(EXEC_TARGET, EXEC_TARGET, head_sha)
    reviewers = failed_reviewers(1, 2, 3, reason=stall_reason)
    if diff_paths is not None:
        reviewers = [replace(reviewer, diff_paths=diff_paths) for reviewer in reviewers]
    state.reviewers = reviewers
    return state


def _git_repo_with_n_files(repo_dir: Path, count: int) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    git = partial(run_git, cwd=str(repo_dir))
    git(["init", "--quiet", "--initial-branch=main"])
    (repo_dir / "base.txt").write_text("base\n", encoding="utf-8")
    git(["add", "base.txt"])
    git(["commit", "--quiet", "-m", "base"])
    git(["checkout", "--quiet", "-b", "feature"])
    for i in range(count):
        target = repo_dir / f"file_{i:02d}.py"
        target.write_text(f"val = {i}\n", encoding="utf-8")
    git(["add", "."])
    git(["commit", "--quiet", "-m", f"add {count} files"])
    return git(["rev-parse", "HEAD"]).stdout.strip()


def test_all_stalled_round_records_diff_scaled_budget_and_refuses_same_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_holon_env(monkeypatch)
    context = FlowContext(repo_dir="/nonexistent", execution_branch=EXEC_TARGET, token_reduce=False, model=FABLE_MODEL)
    state = _stalled_state(STALLED_HEAD_SHA, diff_paths=26)
    rt: Any = SimpleNamespace(context=context)

    assert _handle_all_stall_round(rt, state) is True
    stop = context.review_state["review_stall_stop"]
    assert stop["stall_budget_seconds"] == 920.0
    assert stop["diff_paths"] == 26
    assert "920 s turn stall budget" in stop["message"]
    assert "600 s" not in stop["message"]

    refusal = _stall_retry_refusal(context, "/nonexistent", _stalled_state(STALLED_HEAD_SHA, diff_paths=26))
    assert refusal is not None
    assert refusal["error"] == stop["message"]

    monkeypatch.setenv(ENV_TURN_STALL, "1200")
    assert _stall_retry_refusal(context, "/nonexistent", _stalled_state(STALLED_HEAD_SHA, diff_paths=26)) is None


def test_legacy_stall_stop_without_diff_paths_allows_first_resume_on_large_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_holon_env(monkeypatch)
    large_repo = tmp_path / "large"
    large_head = _git_repo_with_n_files(large_repo, 26)
    large_ctx = FlowContext(
        repo_dir=str(large_repo), execution_branch=EXEC_TARGET, token_reduce=False, model=FABLE_MODEL
    )
    large_ctx.review_state["review_stall_stop"] = {
        "head_sha": large_head,
        "stall_budget_seconds": 600.0,
        "message": "all 3 reviewers were cut short by the 600 s turn stall budget",
    }
    large_state = _stalled_state(large_head, diff_paths=None)
    assert _stall_retry_refusal(large_ctx, str(large_repo), large_state) is None

    small_repo = tmp_path / "small"
    small_head = _git_repo_with_n_files(small_repo, 5)
    small_ctx = FlowContext(
        repo_dir=str(small_repo), execution_branch=EXEC_TARGET, token_reduce=False, model=FABLE_MODEL
    )
    small_ctx.review_state["review_stall_stop"] = {
        "head_sha": small_head,
        "stall_budget_seconds": 600.0,
        "message": "all 3 reviewers were cut short by the 600 s turn stall budget",
    }
    small_state = _stalled_state(small_head, diff_paths=None)
    refusal = _stall_retry_refusal(small_ctx, str(small_repo), small_state)
    assert refusal is not None
    assert "600 s" in refusal["error"]


def test_legacy_stall_stop_resolves_origin_only_base_ref(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_holon_env(monkeypatch)
    repo = tmp_path / "remote_only"
    head_sha = _git_repo_with_n_files(repo, 26)
    git = partial(run_git, cwd=str(repo))
    base_sha = git(["rev-parse", "refs/heads/main"]).stdout.strip()
    git(["update-ref", "refs/remotes/origin/main", base_sha])
    git(["branch", "-D", "main"])

    context = FlowContext(repo_dir=str(repo), execution_branch=EXEC_TARGET, token_reduce=False, model=FABLE_MODEL)
    context.review_state["review_stall_stop"] = {
        "head_sha": head_sha,
        "stall_budget_seconds": 600.0,
        "message": "all 3 reviewers were cut short by the 600 s turn stall budget",
    }
    state = _stalled_state(head_sha, diff_paths=None)
    assert _stall_retry_refusal(context, str(repo), state) is None


def test_older_container_result_without_diff_paths_deserializes_and_records_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_holon_env(monkeypatch)
    legacy_payload = {
        "index": 1,
        "agent": "claude-agent",
        "model": FABLE_MODEL,
        "status": "FAILED",
        "verdict": None,
        "counts": {"critical": 0, "important": 0, "nit": 0},
        "findings": [],
        "report_path": "tmp/review/iter-1/reviewer-1/report.md",
        "failure_reason": f"review turn cut short: {BudgetBreach('review', 'stall', 600.0, 600.0).describe()}",
    }
    deserialized = deserialize_reviewer_result(legacy_payload)
    assert deserialized.status is ReviewerStatus.FAILED
    assert deserialized.diff_paths is None

    context = FlowContext(repo_dir="/nonexistent", execution_branch=EXEC_TARGET, token_reduce=False, model=FABLE_MODEL)
    state = _ReviewLoopState.create(1, 2, False, review_target=EXEC_TARGET)
    state.resolved_target = ReviewTarget(EXEC_TARGET, EXEC_TARGET, STALLED_HEAD_SHA)
    state.reviewers = [deserialized]
    rt: Any = SimpleNamespace(context=context)
    assert _handle_all_stall_round(rt, state) is True
    stop = context.review_state["review_stall_stop"]
    assert stop["stall_budget_seconds"] == 600.0
    assert "diff_paths" not in stop


def test_reviewer_result_diff_paths_round_trips_and_is_excluded_from_equality() -> None:
    base = ReviewerResult.failed(1, "claude-agent", FABLE_MODEL, "tmp/review/iter-1/reviewer-1/report.md", "cut")
    tagged = replace(base, diff_paths=26)
    assert base == tagged
    assert "diff_paths" not in serialize_reviewer_result(base)
    payload = serialize_reviewer_result(tagged)
    assert payload["diff_paths"] == 26
    restored = deserialize_reviewer_result(payload)
    assert restored.diff_paths == 26
    assert restored == base
