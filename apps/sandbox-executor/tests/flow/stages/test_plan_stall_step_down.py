from __future__ import annotations

import pytest
from sandbox_executor.flow import StageStatus
from sandbox_executor.flow_limits import FlowLimits, flow_limits_scope
from sandbox_executor.quota_park import PAYLOAD_KEY as QUOTA_PARK_KEY

from tests.flow.stages import test_plan_quota_step_down as quota_planner
from tests.flow.stages.test_plan_quota_step_down import _QuotaThenPlanPlanner, _run_plan

STALL_DETAIL = (
    "plan stall budget of 90 s exceeded after 91.0 s (raise HOLON_TURN_STALL_SECONDS for long-thinking models); "
    "resume did not recover"
)


@pytest.fixture
def stalling_planner(flow_repos, tmp_path, monkeypatch):
    monkeypatch.setattr(quota_planner, "QUOTA_DETAIL", STALL_DETAIL)
    host, origin = flow_repos
    return host, _QuotaThenPlanPlanner(tmp_path, origin)


def _planner_models(agents: _QuotaThenPlanPlanner) -> list[str]:
    return [call["args"][2] for call in agents.calls if call["role"] == "planner"]


def test_a_planner_stall_retries_on_the_next_rung_and_records_the_stall(stalling_planner):
    host, agents = stalling_planner
    ctx, result = _run_plan(host, agents)

    assert result.status == StageStatus.SUCCESS, result.error
    assert _planner_models(agents) == ["claude-opus-5-5", "claude-sonnet-4-6"]
    assert ctx.model == "claude-sonnet-4-6"
    [step_down] = result.payload["model_step_downs"]
    assert (step_down["cause"], step_down["replacement_model"]) == ("stall", "claude-sonnet-4-6")
    assert QUOTA_PARK_KEY not in result.payload


def test_a_planner_stall_on_the_last_rung_fails_without_a_quota_park(stalling_planner):
    host, agents = stalling_planner
    _ctx, result = _run_plan(host, agents, model="claude-haiku-4-5")

    assert result.status == StageStatus.FAILED
    assert _planner_models(agents) == ["claude-haiku-4-5"]
    assert "stall budget of 90 s exceeded" in str(result.error)
    assert QUOTA_PARK_KEY not in result.payload


def test_no_fallback_stops_the_plan_stage_at_the_first_stall(stalling_planner):
    host, agents = stalling_planner
    with flow_limits_scope(FlowLimits(no_fallback=True)):
        _ctx, result = _run_plan(host, agents)

    assert result.status == StageStatus.FAILED
    assert _planner_models(agents) == ["claude-opus-5-5"]
    assert QUOTA_PARK_KEY not in result.payload
