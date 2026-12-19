from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.agent_capabilities import get_model_capabilities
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
from sandbox_executor.preflight_cooldown import model_marker_path, record_model_cooldown
from sandbox_executor.quota_park import ExhaustedRunner
from sandbox_executor.quota_step_down import execution_step_down, is_stall_text, step_down_for_stall
from sandbox_executor.runners import antigravity as antigravity_runner
from sandbox_executor.runners.registry import RUNNER_SPECS

NOW = datetime(2026, 12, 1, 4, 13, 0, tzinfo=UTC)
EXECUTE_STALL = BudgetBreach("execute", "stall", 90, 91.2).describe()
QUOTA_SUMMARY = "Plan execution failed: the executor exited with code 3 (quota (resets 2099-12-01T05:58Z))"
STALL_MESSAGE = _stall_failure_message(90, 3)


@dataclass
class _Target:
    agent: str
    model: str
    lines: list[str] = field(default_factory=list)

    def log(self, message: str) -> None:
        self.lines.append(message)


@pytest.fixture(autouse=True)
def isolated_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


@pytest.fixture(autouse=True)
def agy_reports_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(antigravity_runner, "_DISCOVERY_CACHE", [()])


def _stall(target: _Target) -> dict[str, Any] | None:
    return step_down_for_stall(target, ExhaustedRunner(target.agent, target.model), now=NOW)


def test_a_stall_steps_down_to_the_next_rung_and_records_the_cause() -> None:
    target = _Target("claude-agent", "claude-opus-5-5")
    record = _stall(target)

    assert record is not None
    assert (record["exhausted_model"], record["replacement_model"]) == ("claude-opus-5-5", "claude-sonnet-4-6")
    assert record["cause"] == "stall"
    assert target.model == "claude-sonnet-4-6"
    assert target.lines == ["Stall step-down: claude-agent / claude-opus-5-5 stalled; continuing on claude-sonnet-4-6."]
    assert Path(model_marker_path("claude-agent", "claude-opus-5-5")).exists()


def test_a_stall_on_the_last_rung_stops() -> None:
    target = _Target("claude-agent", "claude-haiku-4-5")

    assert _stall(target) is None
    assert target.model == "claude-haiku-4-5"


def test_a_stall_of_another_runner_is_not_stepped_down() -> None:
    target = _Target("claude-agent", "claude-opus-5-5")

    assert step_down_for_stall(target, ExhaustedRunner("antigravity-agent", "gemini-4-neon"), now=NOW) is None
    assert target.model == "claude-opus-5-5"


def test_no_fallback_stops_at_the_first_stall() -> None:
    target = _Target("claude-agent", "claude-opus-5-5")
    with flow_limits_scope(FlowLimits(no_fallback=True)):
        record = _stall(target)

    assert record is None
    assert target.model == "claude-opus-5-5"
    assert any("--no-fallback" in line and "stalled" in line for line in target.lines)


def test_a_rung_in_cooldown_is_skipped_on_a_stall() -> None:
    record_model_cooldown("claude-agent", "claude-sonnet-4-6", "quota", now=NOW.timestamp(), ttl_seconds=600.0)
    target = _Target("claude-agent", "claude-opus-5-5")
    record = _stall(target)

    assert record is not None and record["replacement_model"] == "claude-haiku-4-5"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (EXECUTE_STALL, True),
        ("plan stall budget of 90.5 s exceeded after 91.0 s", True),
        (BudgetBreach("execute", "turn", 90, 91.2).describe(), False),
        (QUOTA_SUMMARY, False),
        ("stall budget of  s exceeded", False),
        ("", False),
        (None, False),
    ],
)
def test_stall_text_is_recognised_only_from_a_rendered_stall_budget(text: object, expected: bool) -> None:
    assert is_stall_text(text) is expected


def _execution_row(model: str, summary: str) -> dict[str, str]:
    return {"agent": "claude-agent", "model": model, "summary": summary}


def test_an_execution_stall_summary_steps_down_one_rung() -> None:
    target = _Target("claude-agent", "claude-opus-5-5")
    summary = f"Plan execution stopped: {EXECUTE_STALL}; resume did not recover"
    record = execution_step_down(target, _execution_row("claude-opus-5-5", summary))

    assert record is not None and record["cause"] == "stall"
    assert target.model == "claude-sonnet-4-6"


def test_an_execution_stall_stops_at_the_last_rung_and_under_no_fallback() -> None:
    summary = f"Plan execution stopped: {EXECUTE_STALL}"
    last_rung = _Target("claude-agent", "claude-haiku-4-5")
    no_fallback = _Target("claude-agent", "claude-opus-5-5")
    with flow_limits_scope(FlowLimits(no_fallback=True)):
        stopped = execution_step_down(no_fallback, _execution_row("claude-opus-5-5", summary))

    assert execution_step_down(last_rung, _execution_row("claude-haiku-4-5", summary)) is None
    assert stopped is None and no_fallback.model == "claude-opus-5-5"


def test_an_execution_quota_summary_keeps_the_quota_record() -> None:
    target = _Target("claude-agent", "claude-opus-5-5")
    record = execution_step_down(target, _execution_row("claude-opus-5-5", QUOTA_SUMMARY))

    assert record is not None and "cause" not in record
    assert record["reset_at"] == "2099-12-01T05:58:00Z"


def _review_context(tmp_path: Path, *, iterations_done: int = 0) -> FlowContext:
    return FlowContext(
        target_worktree=str(tmp_path),
        execution_branch="feat/stalled",
        agent="claude-agent",
        model="claude-opus-5-5",
        review_iterations_done=iterations_done,
        max_review_iterations=3,
    )


def _record_stall_stop(context: FlowContext) -> None:
    context.review_state[_STALL_STOP_KEY] = {
        "head_sha": "abc123",
        "stall_budget_seconds": 90.0,
        "message": STALL_MESSAGE,
    }


def test_a_stall_ended_review_round_steps_down_and_clears_the_stop(tmp_path: Path) -> None:
    context = _review_context(tmp_path)
    _record_stall_stop(context)
    record = _next_review_step_down(context, {"error": STALL_MESSAGE, "reviewers": []})

    assert record is not None and record["cause"] == "stall"
    assert context.model == "claude-sonnet-4-6"
    assert _STALL_STOP_KEY not in context.review_state


@pytest.mark.parametrize(
    ("error", "records_stop", "iterations_done"),
    [("the reviewer ensemble did not complete", True, 0), (STALL_MESSAGE, False, 0), (STALL_MESSAGE, True, 3)],
    ids=["mismatching-error", "no-recorded-stop", "iterations-exhausted"],
)
def test_a_review_round_without_a_matching_stall_does_not_step_down(
    tmp_path: Path, error: str, records_stop: bool, iterations_done: int
) -> None:
    context = _review_context(tmp_path, iterations_done=iterations_done)
    if records_stop:
        _record_stall_stop(context)
    state_before = dict(context.review_state)

    assert _next_review_step_down(context, {"error": error, "reviewers": []}) is None
    assert context.model == "claude-opus-5-5"
    assert context.review_state == state_before


def test_a_quota_review_round_still_returns_the_quota_record(tmp_path: Path) -> None:
    context = _review_context(tmp_path)
    reviewer = {
        "agent": "claude-agent",
        "model": "claude-opus-5-5",
        "status": "FAILED",
        "failure_reason": "the reviewer exited with code 3 (quota (resets 2099-12-01T05:58Z))",
    }
    record = _next_review_step_down(context, {"consensus": {"approved": False}, "reviewers": [reviewer]})

    assert record is not None and "cause" not in record
    assert record["replacement_model"] == "claude-sonnet-4-6"


def test_review_loop_with_step_down_reruns_the_loop_on_the_next_rung_after_a_stall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _review_context(tmp_path)
    approved = {"consensus": {"approved": True}, "pr": None, "reviewers": []}
    loop_models: list[str] = []

    def review_loop(call_context: FlowContext, **_kwargs: Any) -> dict[str, Any]:
        loop_models.append(call_context.model)
        if len(loop_models) > 1:
            return approved
        _record_stall_stop(call_context)
        return {"consensus": {"approved": False}, "error": STALL_MESSAGE, "reviewers": []}

    monkeypatch.setattr(review_stage, "GitHubAdapter", lambda *_a, **_kw: object())
    monkeypatch.setattr(review_stage, "_run_engine_review_loop", review_loop)
    monkeypatch.setattr(review_stage, "hold_superseded_prs", lambda *_a, **_kw: None)
    loop_res, step_downs = review_stage._review_loop_with_step_down(context)

    assert loop_res is approved
    assert loop_models == ["claude-opus-5-5", "claude-sonnet-4-6"]
    assert [(record["cause"], record["replacement_model"]) for record in step_downs] == [("stall", "claude-sonnet-4-6")]
    assert context.model == "claude-sonnet-4-6"
    rerun_state = SimpleNamespace(reviewed_head_sha="abc123", reviewers=[], first_label=1, last_label=3)
    assert _stall_retry_refusal(context, str(tmp_path), rerun_state) is None


@pytest.mark.parametrize("runner", [runner for runner in RUNNER_SPECS if fallback_ladder(runner)])
def test_every_step_down_ladder_rung_is_a_model_the_models_listing_shows_in_the_same_order(runner: str) -> None:
    listed = [capability.canonical_model for capability in get_model_capabilities(runner)]
    for rung in fallback_ladder(runner):
        assert rung in listed, f"{runner} ladder rung {rung} is not in the models listing {listed}"
    positions = [listed.index(rung) for rung in fallback_ladder(runner)]
    assert positions == sorted(positions), f"{runner} ladder {fallback_ladder(runner)} is out of listing order"


PLAN_STALL = BudgetBreach("plan", "stall", 90, 91.0)


def test_a_planner_stall_is_recorded_as_the_failure_detail(tmp_path: Path) -> None:
    record_stall_detail(str(tmp_path), PLAN_STALL, "resume did not recover")

    assert read_failure_detail(str(tmp_path)) == f"{PLAN_STALL.describe()}; resume did not recover"


def test_a_planner_turn_breach_records_no_failure_detail(tmp_path: Path) -> None:
    record_stall_detail(str(tmp_path), BudgetBreach("plan", "turn", 90, 91.0), "resume did not recover")

    assert not (tmp_path / PLAN_FAILURE_DETAIL_REL).exists()


def _fail_on_breach(tmp_path: Path, breach: BudgetBreach, monkeypatch: pytest.MonkeyPatch) -> int | str | None:
    monkeypatch.setattr(planner_run, "_quota_stop_of", lambda _outcome: None)
    monkeypatch.setattr(planner_run, "detect_api_error", lambda *_texts: None)
    monkeypatch.setattr(planner_run, "_record_plan_budget_failure", lambda *_a, **_kw: None)
    ctx = SimpleNamespace(repo_dir=str(tmp_path), plan_md_rel="plans/P-1.md")
    outcome = SimpleNamespace(report=None, turns=[], budget_failure=breach, follow_up="resume")
    stage_timer = SimpleNamespace(summary=lambda _status: "stage plan failed")
    with pytest.raises(SystemExit) as exit_info:
        planner_run._fail_on_outcome_errors(ctx, outcome, "", stage_timer, run_cmd_fn=lambda *_a, **_kw: None)
    return exit_info.value.code


def test_a_planner_stall_exits_with_its_detail_for_the_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _fail_on_breach(tmp_path, PLAN_STALL, monkeypatch) == 1
    assert read_failure_detail(str(tmp_path)) == f"{PLAN_STALL.describe()}; resume did not recover"


def test_a_planner_turn_breach_exits_without_a_detail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _fail_on_breach(tmp_path, BudgetBreach("plan", "turn", 90, 91.0), monkeypatch) == 1
    assert not (tmp_path / PLAN_FAILURE_DETAIL_REL).exists()
