from pathlib import Path

import pytest
from sandbox_executor.flow import (
    FlowContext,
    StageStatus,
    load_checkpoint,
    run_review_stage,
    save_checkpoint,
)


def _exhausted_context(tmp_path: Path, done: int, budget: int) -> FlowContext:
    ctx = FlowContext(
        repo_dir=str(tmp_path),
        intent_data={"slug": "exhausted-message"},
        execution_branch="I-1-exhausted-message/P-2-a-m/E-3-a-m/_",
        dry_run=True,
        token_reduce=False,
        max_review_iterations=budget,
        review_iterations_done=done,
    )
    path = save_checkpoint(ctx, str(tmp_path / "checkpoint.json"))
    return load_checkpoint(path).context


def _fail_if_dispatched(*_args, **_kwargs):
    raise AssertionError("review loop dispatched past an exhausted budget")


def test_exhausted_budget_message_clamps_a_negative_stored_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ctx = _exhausted_context(tmp_path, done=-2, budget=0)
    monkeypatch.setattr("sandbox_executor.flow.review.loop.run_review_loop", _fail_if_dispatched)

    result = run_review_stage(ctx)

    assert result.status == StageStatus.FAILED
    assert "exhausted after 0 iteration(s)" in str(result.error)
    assert "-2" not in str(result.error)
    assert result.payload["consensus"]["iterations"] == 0


def test_exhausted_budget_message_keeps_the_non_negative_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ctx = _exhausted_context(tmp_path, done=5, budget=5)
    monkeypatch.setattr("sandbox_executor.flow.review.loop.run_review_loop", _fail_if_dispatched)

    result = run_review_stage(ctx)

    assert result.status == StageStatus.FAILED
    assert "exhausted after 5 iteration(s)" in str(result.error)
    assert result.payload["consensus"]["iterations"] == 5
