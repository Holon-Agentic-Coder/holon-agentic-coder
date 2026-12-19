from __future__ import annotations

from pathlib import Path
from typing import Any

from sandbox_executor.flow import StageStatus
from sandbox_executor.flow_limits import FlowLimits, flow_limits_scope
from sandbox_executor.plan_attempt import PLAN_FAILURE_DETAIL_REL
from sandbox_executor.quota_park import PAYLOAD_KEY as QUOTA_PARK_KEY

from tests.flow.stages.test_plan_quota_step_down import _QuotaThenPlanPlanner, _run_plan

STALL_DETAIL = (
    "plan stall budget of 90 s exceeded after 91.0 s (raise HOLON_TURN_STALL_SECONDS for long-thinking models); "
    "resume did not recover"
)


class _StallThenPlanPlanner(_QuotaThenPlanPlanner):
    def _plan(self, work: Path, args: list[str], kwargs: dict[str, Any]) -> int:
        exit_code = super()._plan(work, args, kwargs)
        if exit_code:
            (work / PLAN_FAILURE_DETAIL_REL).write_text(STALL_DETAIL, encoding="utf-8")
        return exit_code


def _planner_models(agents: _StallThenPlanPlanner) -> list[str]:
    return [call["args"][2] for call in agents.calls if call["role"] == "planner"]


def test_a_planner_stall_retries_the_planner_on_the_next_rung(flow_repos, tmp_path):
    host, origin = flow_repos
    agents = _StallThenPlanPlanner(tmp_path, origin)
    ctx, result = _run_plan(host, agents)

    assert result.status == StageStatus.SUCCESS, result.error
    assert _planner_models(agents) == ["claude-opus-5-5", "claude-sonnet-4-6"]
    assert ctx.model == "claude-sonnet-4-6"
    assert ctx.plan_branch not in agents.salvage_branches
    [step_down] = result.payload["model_step_downs"]
    assert (step_down["exhausted_model"], step_down["cause"]) == ("claude-opus-5-5", "stall")


def test_a_planner_stall_on_the_last_rung_fails_without_parking(flow_repos, tmp_path):
    host, origin = flow_repos
    agents = _StallThenPlanPlanner(tmp_path, origin)
    _ctx, result = _run_plan(host, agents, model="claude-haiku-4-5")

    assert result.status == StageStatus.FAILED
    assert "stall budget of 90 s exceeded" in (result.error or "")
    assert QUOTA_PARK_KEY not in result.payload
    assert _planner_models(agents) == ["claude-haiku-4-5"]


def test_no_fallback_stops_the_plan_stage_at_the_first_stall(flow_repos, tmp_path):
    host, origin = flow_repos
    agents = _StallThenPlanPlanner(tmp_path, origin)
    with flow_limits_scope(FlowLimits(no_fallback=True)):
        _ctx, result = _run_plan(host, agents)

    assert result.status == StageStatus.FAILED
    assert _planner_models(agents) == ["claude-opus-5-5"]
    assert not result.payload.get("model_step_downs")
