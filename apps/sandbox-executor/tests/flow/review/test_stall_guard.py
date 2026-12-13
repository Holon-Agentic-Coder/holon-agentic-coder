from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.budgets_timer import BudgetBreach
from sandbox_executor.flow import FlowContext, load_checkpoint, run_review_loop, save_checkpoint
from sandbox_executor.flow.review import local_tests, loop_iteration
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.stall_guard import (
    _ensemble_failure_summary,
    _every_reviewer_stalled,
    _stall_failure_message,
    _stall_retry_refusal,
)
from sandbox_executor.flow.stages.review import _halted_review_message
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _git
from tests.review_fakes import FakeEnsemble, clean_reviewer, failed_reviewer
from tests.review_flow_repo import LEDGER, append_row, flow_worktree_copy
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx, _ledger, _LoopStubs

STALL_SECONDS = "75"
RAISED_SECONDS = "120"


def _stall_reason(budget_seconds: float = 75.0) -> str:
    return f"review turn cut short: {BudgetBreach('review', 'stall', budget_seconds, budget_seconds).describe()}"


def _stalled_reviewer(index: int) -> Any:
    return failed_reviewer(index, _stall_reason())


def _stalled_ensemble() -> FakeEnsemble:
    return FakeEnsemble([_stalled_reviewer(i) for i in (1, 2, 3)])


def _forbid(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("the forbidden seam was reached")


def _fixed_reviewed_head(monkeypatch: pytest.MonkeyPatch, head_sha: str) -> None:
    monkeypatch.setattr(
        loop_iteration,
        "_resolve_reviewed_target",
        lambda *_args, **_kwargs: (ReviewTarget(EXEC_TARGET, EXEC_TARGET, head_sha), None),
    )


def _recorded_stop(context: Any) -> dict[str, Any]:
    return dict(context.review_state.get("review_stall_stop") or {})


def _refusal_state(head_sha: str, recorded_budget: float, message: str) -> tuple[Any, Any]:
    context = _bare_context()
    context.review_state["review_stall_stop"] = {
        "head_sha": head_sha,
        "stall_budget_seconds": recorded_budget,
        "message": message,
    }
    state = _ReviewLoopState.create(1, 2, False, review_target=EXEC_TARGET)
    state.resolved_target = ReviewTarget(EXEC_TARGET, EXEC_TARGET, head_sha)
    return context, state


def _bare_context() -> Any:
    return FlowContext(repo_dir="/nonexistent", execution_branch=EXEC_TARGET, token_reduce=False)


def test_every_reviewer_stalled_requires_all_nonempty_and_stall_cut():
    assert _every_reviewer_stalled([]) is False
    assert _every_reviewer_stalled([clean_reviewer(1), clean_reviewer(2)]) is False
    assert _every_reviewer_stalled([_stalled_reviewer(1), clean_reviewer(2)]) is False
    assert _every_reviewer_stalled([_stalled_reviewer(1), _stalled_reviewer(2)]) is True
    assert _every_reviewer_stalled([failed_reviewer(1), failed_reviewer(2)]) is False


def test_stall_failure_message_names_the_budget_and_the_env_var():
    message = _stall_failure_message(75.0, 3)
    assert "all 3 reviewers" in message
    assert "75 s turn stall budget" in message
    assert "HOLON_TURN_STALL_SECONDS" in message


def test_stall_retry_refusal_tracks_head_and_budget(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", STALL_SECONDS)
    message = _stall_failure_message(75.0, 3)
    context, state = _refusal_state("stalled-head", 75.0, message)
    refusal = _stall_retry_refusal(context, "/nonexistent", state)
    assert refusal is not None
    assert refusal["error"] == message
    assert refusal["consensus"]["status"] == "failed"
    assert refusal["total_iterations"] == 0

    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", RAISED_SECONDS)
    assert _stall_retry_refusal(context, "/nonexistent", state) is None

    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", STALL_SECONDS)
    moved = _ReviewLoopState.create(1, 2, False, review_target=EXEC_TARGET)
    moved.resolved_target = ReviewTarget(EXEC_TARGET, EXEC_TARGET, "new-code-head")
    assert _stall_retry_refusal(context, "/nonexistent", moved) is None


def test_stall_retry_refusal_accepts_bookkeeping_only_move(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", STALL_SECONDS)
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "code")
    code_head = _git(tmp_path, "rev-parse", "HEAD").strip()
    append_row(tmp_path, {"execution_id": "E-stall-stop"})
    _git(tmp_path, "add", LEDGER)
    _git(tmp_path, "commit", "-q", "-m", "chore(review): record review ledger rows")
    ledger_head = _git(tmp_path, "rev-parse", "HEAD").strip()

    message = _stall_failure_message(75.0, 3)
    context, _state = _refusal_state(code_head, 75.0, message)
    moved = _ReviewLoopState.create(1, 2, False, review_target=EXEC_TARGET)
    moved.resolved_target = ReviewTarget(EXEC_TARGET, EXEC_TARGET, ledger_head)
    refusal = _stall_retry_refusal(context, str(tmp_path), moved)
    assert refusal is not None
    assert refusal["error"] == message


def test_ensemble_failure_summary_falls_back_to_the_old_text(tmp_path: Path):
    context = _ensemble_ctx(tmp_path)
    summaries = "reviewer 1 failed"
    assert _ensemble_failure_summary(context, summaries) == f"the reviewer ensemble did not complete ({summaries})"
    context.review_state["review_stall_stop"] = {"message": "stall message"}
    assert _ensemble_failure_summary(context, summaries) == "stall message"


def test_all_stalled_round_is_not_counted_as_a_review_iteration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", STALL_SECONDS)
    monkeypatch.setattr(local_tests, "run_measurement", _forbid)
    monkeypatch.setattr(loop_iteration, "inspect_ci", _forbid)
    _fixed_reviewed_head(monkeypatch, "stalled-head")
    ctx = _ensemble_ctx(tmp_path)
    ensemble = _stalled_ensemble()
    with _LoopStubs():
        res = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=2, ensemble_size=3, run_ensemble_fn=ensemble)
    assert ensemble.calls
    assert res["total_iterations"] == 0
    assert res["consensus"]["passes"] == 0
    assert res["consensus"]["status"] == "failed"
    assert "75 s turn stall budget" in res["error"]
    assert "HOLON_TURN_STALL_SECONDS" in res["error"]
    assert not [row for row in _ledger(tmp_path) if row.get("review_iteration")]
    stop = _recorded_stop(ctx)
    assert stop["head_sha"] == "stalled-head"
    assert stop["stall_budget_seconds"] == 75.0
    assert "HOLON_TURN_STALL_SECONDS" in stop["message"]


def test_identical_head_and_budget_retry_is_refused_across_a_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", STALL_SECONDS)
    _fixed_reviewed_head(monkeypatch, "stalled-head")
    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs():
        run_review_loop(ctx, target=EXEC_TARGET, max_iterations=2, ensemble_size=3, run_ensemble_fn=_stalled_ensemble())
        checkpoint_path = save_checkpoint(ctx, str(tmp_path / "checkpoint.json"))
        restored = load_checkpoint(checkpoint_path).context
        retry_ensemble = _stalled_ensemble()
        res = run_review_loop(
            restored,
            target=EXEC_TARGET,
            max_iterations=2,
            ensemble_size=3,
            run_ensemble_fn=retry_ensemble,
            run_resolver_fn=_forbid,
        )
    assert retry_ensemble.calls == []
    assert res["consensus"]["approved"] is False
    assert res["consensus"]["status"] == "failed"
    assert res["consensus"]["passes"] == 0
    assert res["total_iterations"] == 0
    assert res["reviewers"] == []
    assert "75 s turn stall budget" in res["error"]
    assert "HOLON_TURN_STALL_SECONDS" in res["error"]


def test_bookkeeping_only_ledger_commit_still_refuses_the_retry(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", STALL_SECONDS)
    _origin, work = flow_worktree_copy(tmp_path_factory, tmp_path / "repo")
    code_head = _git(work, "rev-parse", "HEAD").strip()
    _fixed_reviewed_head(monkeypatch, code_head)
    ctx = _ensemble_ctx(work)
    with _LoopStubs():
        run_review_loop(ctx, target=EXEC_TARGET, max_iterations=2, ensemble_size=3, run_ensemble_fn=_stalled_ensemble())
        assert _recorded_stop(ctx)["head_sha"] == code_head
        append_row(work, {"execution_id": "E-stall-stop"})
        _git(work, "add", LEDGER)
        _git(work, "commit", "-q", "-m", "chore(review): record review ledger rows")
        ledger_head = _git(work, "rev-parse", "HEAD").strip()
        _fixed_reviewed_head(monkeypatch, ledger_head)
        retry_ensemble = _stalled_ensemble()
        res = run_review_loop(
            ctx, target=EXEC_TARGET, max_iterations=2, ensemble_size=3, run_ensemble_fn=retry_ensemble
        )
    assert retry_ensemble.calls == []
    assert res["consensus"]["status"] == "failed"
    assert "HOLON_TURN_STALL_SECONDS" in res["error"]


def test_raised_stall_budget_allows_the_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
):
    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", STALL_SECONDS)
    _origin, work = flow_worktree_copy(tmp_path_factory, tmp_path / "repo")
    _fixed_reviewed_head(monkeypatch, _git(work, "rev-parse", "HEAD").strip())
    ctx = _ensemble_ctx(work)
    with _LoopStubs():
        run_review_loop(ctx, target=EXEC_TARGET, max_iterations=2, ensemble_size=3, run_ensemble_fn=_stalled_ensemble())
        assert _recorded_stop(ctx)["stall_budget_seconds"] == 75.0
        monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", RAISED_SECONDS)
        retry_ensemble = _stalled_ensemble()
        res = run_review_loop(
            ctx, target=EXEC_TARGET, max_iterations=2, ensemble_size=3, run_ensemble_fn=retry_ensemble
        )
    assert retry_ensemble.calls
    assert "120 s turn stall budget" in res["error"]
    assert _recorded_stop(ctx)["stall_budget_seconds"] == 120.0


def test_advanced_code_head_allows_the_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", STALL_SECONDS)
    _fixed_reviewed_head(monkeypatch, "stalled-head")
    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs():
        run_review_loop(ctx, target=EXEC_TARGET, max_iterations=2, ensemble_size=3, run_ensemble_fn=_stalled_ensemble())
        _fixed_reviewed_head(monkeypatch, "advanced-head")
        retry_ensemble = _stalled_ensemble()
        res = run_review_loop(
            ctx, target=EXEC_TARGET, max_iterations=2, ensemble_size=3, run_ensemble_fn=retry_ensemble
        )
    assert retry_ensemble.calls
    assert _recorded_stop(ctx)["head_sha"] == "advanced-head"
    assert res["total_iterations"] == 0


def test_a_non_all_stalled_round_clears_the_recorded_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", STALL_SECONDS)
    _fixed_reviewed_head(monkeypatch, "stalled-head")
    ctx = _ensemble_ctx(tmp_path)
    with _LoopStubs():
        run_review_loop(ctx, target=EXEC_TARGET, max_iterations=2, ensemble_size=3, run_ensemble_fn=_stalled_ensemble())
        assert "review_stall_stop" in ctx.review_state
        monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", RAISED_SECONDS)
        run_review_loop(ctx, target=EXEC_TARGET, max_iterations=2, ensemble_size=3, run_ensemble_fn=FakeEnsemble())
        assert "review_stall_stop" not in ctx.review_state
        monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", STALL_SECONDS)
        retry_ensemble = _stalled_ensemble()
        res = run_review_loop(
            ctx, target=EXEC_TARGET, max_iterations=2, ensemble_size=3, run_ensemble_fn=retry_ensemble
        )
    assert "HOLON_TURN_STALL_SECONDS" not in str(res.get("error") or "")
    assert res["consensus"]["status"] != "failed"


def test_partial_stall_keeps_iteration_counting_and_error_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", STALL_SECONDS)
    _fixed_reviewed_head(monkeypatch, "stalled-head")
    ctx = _ensemble_ctx(tmp_path)
    reviewers = [_stalled_reviewer(1), _stalled_reviewer(2), clean_reviewer(3)]
    with _LoopStubs():
        res = run_review_loop(
            ctx, target=EXEC_TARGET, max_iterations=1, ensemble_size=3, run_ensemble_fn=FakeEnsemble(reviewers)
        )
    assert res["total_iterations"] == 1
    assert res.get("error") is None
    assert "review_stall_stop" not in ctx.review_state


def test_quota_stopped_ensemble_keeps_its_existing_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    quota_reason = "the reviewer exited with code 1 (quota: You've hit your monthly spend limit.)"
    monkeypatch.setattr(local_tests, "run_measurement", _forbid)
    _fixed_reviewed_head(monkeypatch, "quota-head")
    ctx = _ensemble_ctx(tmp_path)
    reviewers = [failed_reviewer(i, quota_reason) for i in (1, 2, 3)]
    with _LoopStubs():
        res = run_review_loop(
            ctx, target=EXEC_TARGET, max_iterations=1, ensemble_size=3, run_ensemble_fn=FakeEnsemble(reviewers)
        )
    assert res["total_iterations"] == 1
    assert res["ensemble_verdict"] == "FAILED"
    assert res.get("error") is None
    assert "review_stall_stop" not in ctx.review_state


def test_halted_review_message_falls_back_to_the_recorded_stall_message(tmp_path: Path):
    ctx = _ensemble_ctx(tmp_path)
    loop_res = {"ensemble_verdict": "FAILED"}
    summaries = "reviewer 1 failed"
    ctx.review_state["review_stall_stop"] = {
        "head_sha": "stalled-head",
        "stall_budget_seconds": 75.0,
        "message": _stall_failure_message(75.0, 3),
    }
    stalled_message = _halted_review_message(ctx, loop_res, None, {}, summaries)
    assert stalled_message is not None
    assert "75 s turn stall budget" in stalled_message
    assert "HOLON_TURN_STALL_SECONDS" in stalled_message
    del ctx.review_state["review_stall_stop"]
    plain_message = _halted_review_message(ctx, loop_res, None, {}, summaries)
    assert plain_message == f"Autonomous review failed: the reviewer ensemble did not complete ({summaries})."
