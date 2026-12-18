from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.agent_defaults import get_model_capabilities
from sandbox_executor.budgets import BudgetBreach
from sandbox_executor.entrypoint import planner_run
from sandbox_executor.entrypoint.planner_stall_detail import record_stall_detail
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.stall_guard import _STALL_STOP_KEY, _stall_failure_message, _stall_retry_refusal
from sandbox_executor.flow.stages import review as review_stage
from sandbox_executor.flow.stages.review_step_down import _next_review_step_down
from sandbox_executor.flow_limits import FlowLimits, flow_limits_scope
from sandbox_executor.model_tiers import fallback_ladder
from sandbox_executor.plan_attempt import PLAN_FAILURE_DETAIL_REL, read_failure_detail
from sandbox_executor.preflight_cooldown import record_model_cooldown
from sandbox_executor.quota_park import ExhaustedRunner
from sandbox_executor.quota_step_down import execution_step_down, is_stall_text, step_down_for_stall
from sandbox_executor.runners import RUNNER_SPECS
from sandbox_executor.runners import antigravity as antigravity_runner

NOW = datetime(2026, 12, 1, 4, 13, 0, tzinfo=UTC)
STALL_MESSAGE = _stall_failure_message(90, 3)
EXECUTE_STALL = BudgetBreach("execute", "stall", 90, 91.2).describe()
QUOTA_SUMMARY = "Plan execution failed with exit code 3 (quota (resets 2026-12-01T05:58Z))"
LADDER_RUNNERS = sorted(runner for runner in RUNNER_SPECS if fallback_ladder(runner))


@dataclass
class Target:
    agent: str
    model: str
    logs: list[str] = field(default_factory=list)

    def log(self, message: str) -> None:
        self.logs.append(message)


@pytest.fixture(autouse=True)
def isolated_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def _stall_step_down(target: Target) -> dict[str, Any] | None:
    return step_down_for_stall(target, ExhaustedRunner(target.agent, target.model), now=NOW)


def _stalled_review_context(tmp_path: Path) -> FlowContext:
    context = FlowContext(target_worktree=str(tmp_path), agent="claude-agent", model="claude-opus-5-5")
    context.review_iterations_done = 1
    context.review_state[_STALL_STOP_KEY] = {
        "head_sha": "abc123",
        "stall_budget_seconds": 90.0,
        "message": STALL_MESSAGE,
    }
    return context


def test_stall_steps_from_opus_to_sonnet_and_records_the_cause() -> None:
    target = Target("claude-agent", "claude-opus-5-5")
    record = _stall_step_down(target)
    assert record is not None
    assert record["replacement_model"] == "claude-sonnet-4-6"
    assert record["exhausted_model"] == "claude-opus-5-5"
    assert record["cause"] == "stall"
    assert target.model == "claude-sonnet-4-6"
    assert target.logs == ["Stall step-down: claude-agent / claude-opus-5-5 stalled; continuing on claude-sonnet-4-6."]


def test_stall_on_the_last_rung_stops() -> None:
    target = Target("claude-agent", "claude-haiku-4-5")
    assert _stall_step_down(target) is None
    assert target.model == "claude-haiku-4-5"


def test_stall_of_another_runner_does_not_step_down() -> None:
    target = Target("claude-agent", "claude-opus-5-5")
    assert step_down_for_stall(target, ExhaustedRunner("antigravity-agent", "gemini-4-neon"), now=NOW) is None
    assert target.model == "claude-opus-5-5"


def test_no_fallback_stops_at_the_first_stall() -> None:
    target = Target("claude-agent", "claude-opus-5-5")
    with flow_limits_scope(FlowLimits(no_fallback=True)):
        assert _stall_step_down(target) is None
    assert target.model == "claude-opus-5-5"
    assert any("--no-fallback" in line for line in target.logs)


def test_stall_skips_a_rung_in_cooldown() -> None:
    record_model_cooldown("claude-agent", "claude-sonnet-4-6", "stall", now=NOW.timestamp(), ttl_seconds=600.0)
    target = Target("claude-agent", "claude-opus-5-5")
    record = _stall_step_down(target)
    assert record is not None
    assert record["replacement_model"] == "claude-haiku-4-5"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (EXECUTE_STALL, True),
        ("plan stall budget of 90.5 s exceeded after 91.0 s", True),
        (BudgetBreach("execute", "turn", 90, 91.2).describe(), False),
        (QUOTA_SUMMARY, False),
        ("stall budget of many s exceeded", False),
        ("", False),
        (None, False),
    ],
)
def test_is_stall_text_matches_only_a_rendered_stall_breach(text: object, expected: bool) -> None:
    assert is_stall_text(text) is expected


def _execution_row(model: str, summary: str) -> dict[str, str]:
    return {"agent": "claude-agent", "model": model, "summary": summary}


def test_execution_step_down_steps_down_on_a_stall_summary() -> None:
    target = Target("claude-agent", "claude-opus-5-5")
    summary = f"Plan execution stopped: {EXECUTE_STALL}; resume did not recover"
    record = execution_step_down(target, _execution_row("claude-opus-5-5", summary))
    assert record is not None
    assert record["cause"] == "stall"
    assert target.model == "claude-sonnet-4-6"


def test_execution_step_down_stops_on_a_stall_at_the_last_rung_and_under_no_fallback() -> None:
    summary = f"Plan execution stopped: {EXECUTE_STALL}"
    assert (
        execution_step_down(Target("claude-agent", "claude-haiku-4-5"), _execution_row("claude-haiku-4-5", summary))
        is None
    )
    target = Target("claude-agent", "claude-opus-5-5")
    with flow_limits_scope(FlowLimits(no_fallback=True)):
        assert execution_step_down(target, _execution_row("claude-opus-5-5", summary)) is None
    assert target.model == "claude-opus-5-5"


def test_execution_step_down_keeps_the_quota_record_for_a_quota_summary() -> None:
    target = Target("claude-agent", "claude-opus-5-5")
    record = execution_step_down(target, _execution_row("claude-opus-5-5", QUOTA_SUMMARY))
    assert record is not None
    assert "cause" not in record
    assert target.model == "claude-sonnet-4-6"


def test_next_review_step_down_steps_down_after_an_all_stall_round(tmp_path: Path) -> None:
    context = _stalled_review_context(tmp_path)
    record = _next_review_step_down(context, {"error": STALL_MESSAGE, "reviewers": []})
    assert record is not None
    assert record["cause"] == "stall"
    assert context.model == "claude-sonnet-4-6"
    assert _STALL_STOP_KEY not in context.review_state


def _exhaust_iterations(context: FlowContext) -> None:
    context.review_iterations_done = context.max_review_iterations


@pytest.mark.parametrize(
    ("error", "prepare"),
    [
        ("the reviewer ensemble did not complete", lambda context: None),
        (STALL_MESSAGE, lambda context: context.review_state.clear()),
        (STALL_MESSAGE, _exhaust_iterations),
    ],
    ids=["mismatching-error", "empty-state", "iterations-exhausted"],
)
def test_next_review_step_down_leaves_the_state_when_the_stall_does_not_apply(
    tmp_path: Path, error: str, prepare: Any
) -> None:
    context = _stalled_review_context(tmp_path)
    prepare(context)
    state_before = dict(context.review_state)
    assert _next_review_step_down(context, {"error": error, "reviewers": []}) is None
    assert context.review_state == state_before
    assert context.model == "claude-opus-5-5"


def test_next_review_step_down_keeps_the_quota_record(tmp_path: Path) -> None:
    context = FlowContext(target_worktree=str(tmp_path), agent="claude-agent", model="claude-opus-5-5")
    reviewer = {"agent": "claude-agent", "model": "claude-opus-5-5", "failure_reason": QUOTA_SUMMARY}
    record = _next_review_step_down(context, {"consensus": {"approved": False}, "reviewers": [reviewer]})
    assert record is not None
    assert "cause" not in record
    assert context.model == "claude-sonnet-4-6"


def test_review_loop_with_step_down_reruns_the_loop_on_the_next_rung_after_a_stall(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    context = _stalled_review_context(tmp_path)
    context.review_state.clear()
    approved = {"consensus": {"approved": True}, "pr": None, "reviewers": []}
    loop_models: list[str] = []

    def fake_loop(call_context: FlowContext, **_kwargs: Any) -> dict[str, Any]:
        loop_models.append(call_context.model)
        if len(loop_models) > 1:
            return approved
        call_context.review_state[_STALL_STOP_KEY] = {
            "head_sha": "abc123",
            "stall_budget_seconds": 90.0,
            "message": STALL_MESSAGE,
        }
        return {"error": STALL_MESSAGE, "reviewers": []}

    monkeypatch.setattr(review_stage, "GitHubAdapter", lambda *_a, **_kw: object())
    monkeypatch.setattr(review_stage, "_run_engine_review_loop", fake_loop)
    monkeypatch.setattr(review_stage, "hold_superseded_prs", lambda *_a, **_kw: None)

    loop_res, step_downs = review_stage._review_loop_with_step_down(context)

    assert loop_res is approved
    assert loop_models == ["claude-opus-5-5", "claude-sonnet-4-6"]
    assert [record["cause"] for record in step_downs] == ["stall"]
    assert context.model == "claude-sonnet-4-6"
    rerun_state = SimpleNamespace(reviewed_head_sha="abc123", reviewers=[], first_label=2, last_label=3)
    assert _stall_retry_refusal(context, str(tmp_path), rerun_state) is None


@pytest.mark.parametrize("runner", LADDER_RUNNERS)
def test_every_step_down_ladder_rung_is_a_model_the_models_listing_shows_in_the_same_order(
    monkeypatch: pytest.MonkeyPatch, runner: str
) -> None:
    monkeypatch.setattr(antigravity_runner, "_DISCOVERY_CACHE", [()])
    listing = [capability.canonical_model for capability in get_model_capabilities(runner)]
    for rung in fallback_ladder(runner):
        assert rung in listing, f"{runner} ladder rung {rung} is not in the models listing {listing}"
    positions = [listing.index(rung) for rung in fallback_ladder(runner)]
    assert positions == sorted(set(positions)), f"{runner} ladder {fallback_ladder(runner)} breaks the listing order"


def test_record_stall_detail_writes_the_breach_for_a_stall(tmp_path: Path) -> None:
    breach = BudgetBreach("plan", "stall", 90, 91.0)
    record_stall_detail(str(tmp_path), breach, "resume did not recover")
    assert read_failure_detail(str(tmp_path)) == f"{breach.describe()}; resume did not recover"


def test_record_stall_detail_ignores_a_turn_breach(tmp_path: Path) -> None:
    record_stall_detail(str(tmp_path), BudgetBreach("plan", "turn", 90, 91.0), "resume did not recover")
    assert not (tmp_path / PLAN_FAILURE_DETAIL_REL).exists()


def _fail_on_budget_breach(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, breach: BudgetBreach) -> None:
    monkeypatch.setattr(planner_run, "_quota_stop_of", lambda _outcome: None)
    monkeypatch.setattr(planner_run, "detect_api_error", lambda *_texts: None)
    monkeypatch.setattr(planner_run, "_record_plan_budget_failure", lambda *_a, **_kw: None)
    ctx = SimpleNamespace(repo_dir=str(tmp_path), plan_md_rel="plans/P-1.md")
    outcome = SimpleNamespace(report=None, turns=[], follow_up="resume", budget_failure=breach)
    stage_timer = SimpleNamespace(summary=lambda status: f"plan: {status}")
    with pytest.raises(SystemExit) as stopped:
        planner_run._fail_on_outcome_errors(ctx, outcome, "", stage_timer, lambda *_a, **_kw: None)
    assert stopped.value.code == 1


def test_a_planner_stall_leaves_the_breach_as_the_failure_detail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    breach = BudgetBreach("plan", "stall", 90, 91.0)
    _fail_on_budget_breach(monkeypatch, tmp_path, breach)
    detail = read_failure_detail(str(tmp_path))
    assert detail is not None
    assert breach.describe() in detail


def test_a_planner_turn_breach_leaves_no_failure_detail(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _fail_on_budget_breach(monkeypatch, tmp_path, BudgetBreach("plan", "turn", 90, 91.0))
    assert not (tmp_path / PLAN_FAILURE_DETAIL_REL).exists()
