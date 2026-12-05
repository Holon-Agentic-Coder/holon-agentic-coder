from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import StageStatus, run_intent_stage, run_plan_stage
from sandbox_executor.flow.context import FlowContext, FlowStage
from sandbox_executor.flow.dispatch import _stage_failure
from sandbox_executor.flow.stages.plan import PlanStage
from sandbox_executor.naming import model_code, ticker_for
from sandbox_executor.plan_attempt import PLAN_FAILURE_DETAIL_REL
from sandbox_executor.preflight_cooldown import model_marker_path, record_model_cooldown
from sandbox_executor.quota_park import PAYLOAD_KEY as QUOTA_PARK_KEY

from tests.flow.helpers import FakeRoleAgents, _dispatch_context, _git

QUOTA_DETAIL = "the planner agent exited with code 3 (quota (resets 2099-12-01T05:58Z))"
QUOTA_ERROR = f"Plan stage failed: {QUOTA_DETAIL} (planner agent exited with code 1)"


class _QuotaThenPlanPlanner(FakeRoleAgents):
    def __init__(self, root: Path, origin: Path, *, quota_attempts: int = 1) -> None:
        super().__init__(root, origin)
        self.quota_attempts = quota_attempts
        self.salvage_branches: list[str] = []

    def _plan(self, work: Path, args: list[str], kwargs: dict[str, Any]) -> int:
        if len(self.salvage_branches) >= self.quota_attempts:
            return super()._plan(work, args, kwargs)
        intent_branch, agent, model = args
        plan_id = f"P-{self.now()}-{ticker_for(agent)}-{model_code(model)}"
        salvage_branch = f"{intent_branch.removesuffix('/_')}/{plan_id}/_"
        _git(work, "checkout", "-q", "-B", salvage_branch, f"refs/remotes/origin/{intent_branch}")
        (work / "plans").mkdir(exist_ok=True)
        (work / "plans" / f"{plan_id}.md").write_text("# Partial plan cut off by quota\n", encoding="utf-8")
        self._commit(work, f"plan: salvage {plan_id}")
        detail = work / PLAN_FAILURE_DETAIL_REL
        detail.parent.mkdir(parents=True, exist_ok=True)
        detail.write_text(QUOTA_DETAIL, encoding="utf-8")
        self.salvage_branches.append(salvage_branch)
        return 1


def _run_plan(host: Path, agents: FakeRoleAgents, **overrides: Any):
    ctx = _dispatch_context(host, agents, **overrides)
    assert run_intent_stage(ctx).status == StageStatus.SUCCESS
    return ctx, run_plan_stage(ctx)


def test_a_quota_stop_retries_the_planner_on_the_next_rung_and_adopts_only_its_branch(flow_repos, tmp_path):
    host, origin = flow_repos
    agents = _QuotaThenPlanPlanner(tmp_path, origin)
    ctx, result = _run_plan(host, agents)

    assert result.status == StageStatus.SUCCESS, result.error
    planner_calls = [call for call in agents.calls if call["role"] == "planner"]
    assert [call["args"][2] for call in planner_calls] == ["claude-opus-5-5", "claude-sonnet-4-6"]
    assert ctx.model == "claude-sonnet-4-6"
    assert ctx.plan_branch.endswith("-CLA-CS4.6/_")
    assert ctx.plan_branch not in agents.salvage_branches
    [step_down] = result.payload["model_step_downs"]
    assert step_down["exhausted_model"] == "claude-opus-5-5"
    assert step_down["replacement_model"] == "claude-sonnet-4-6"
    assert step_down["reset_at"] == "2099-12-01T05:58:00Z"
    assert QUOTA_PARK_KEY not in result.payload
    assert Path(model_marker_path("claude-agent", "claude-opus-5-5")).exists()


def test_an_exhausted_ladder_parks_the_plan_stage(flow_repos, tmp_path):
    host, origin = flow_repos
    agents = _QuotaThenPlanPlanner(tmp_path, origin, quota_attempts=2)
    _ctx, result = _run_plan(host, agents, model="claude-sonnet-4-6")

    assert result.status == StageStatus.FAILED
    park = result.payload[QUOTA_PARK_KEY]
    assert (park["stage"], park["exhausted_model"]) == ("plan", "claude-haiku-4-5")
    assert park["resume_after"] == "2099-12-01T05:59:00Z"
    assert [record["replacement_model"] for record in result.payload["model_step_downs"]] == ["claude-haiku-4-5"]


@pytest.fixture
def stage(tmp_path, monkeypatch) -> PlanStage:
    monkeypatch.setenv("HOME", str(tmp_path))
    context = FlowContext(
        target_worktree=str(tmp_path), intent_branch="I-1-x/_", agent="claude-agent", model="claude-opus-5-5"
    )
    plan_stage = PlanStage(context, "2026-12-01T00:00:00Z", "I-1-x", str(tmp_path))
    plan_stage.resolve_suffix()
    return plan_stage


def _failure(stage: PlanStage, error: str):
    return _stage_failure(stage.context, FlowStage.PLAN, stage.start_time, error)


def _dispatch_with(stage: PlanStage, outcomes: list[Any], monkeypatch: pytest.MonkeyPatch):
    models: list[str] = []
    snapshot_calls = 0

    def dispatch() -> Any:
        models.append(stage.context.model)
        outcome = outcomes.pop(0)
        return _failure(stage, outcome) if isinstance(outcome, str) else outcome

    def record_snapshot() -> None:
        nonlocal snapshot_calls
        snapshot_calls += 1

    monkeypatch.setattr(stage, "dispatch_planner", dispatch)
    monkeypatch.setattr(stage, "snapshot_existing_plans", record_snapshot)
    result = stage.dispatch_with_step_down()
    return result, models, snapshot_calls


def test_a_rung_in_model_cooldown_is_skipped(stage: PlanStage, monkeypatch: pytest.MonkeyPatch):
    record_model_cooldown("claude-agent", "claude-sonnet-4-6", "quota", ttl_seconds=600.0)
    result, models, snapshots = _dispatch_with(stage, [QUOTA_ERROR, None], monkeypatch)

    assert result is None
    assert models == ["claude-opus-5-5", "claude-haiku-4-5"]
    assert stage.preferred_suffix == "-CLA-CH4.5"
    assert snapshots == 1


def test_a_non_quota_failure_neither_steps_down_nor_parks(stage: PlanStage, monkeypatch: pytest.MonkeyPatch):
    result, models, snapshots = _dispatch_with(
        stage, ["Plan stage failed: boom (planner agent exited with code 1)"], monkeypatch
    )

    assert result is not None
    assert models == ["claude-opus-5-5"]
    assert QUOTA_PARK_KEY not in result.payload
    assert stage.model_step_downs == []
    assert snapshots == 0


def test_the_last_rung_parks_without_a_retry(stage: PlanStage, monkeypatch: pytest.MonkeyPatch):
    stage.context.model = "claude-haiku-4-5"
    result, models, _snapshots = _dispatch_with(stage, [QUOTA_ERROR], monkeypatch)

    assert result is not None
    assert models == ["claude-haiku-4-5"]
    assert result.payload[QUOTA_PARK_KEY]["stage"] == "plan"
    assert stage.context.model == "claude-haiku-4-5"


ACCOUNT_WIDE_ERROR = (
    "Plan stage failed: the planner agent exited with code 3 (quota (resets 2099-12-01T05:58Z): account-wide) "
    "(planner agent exited with code 1)"
)


def test_an_account_wide_quota_parks_on_the_same_model_without_a_step_down(
    stage: PlanStage, monkeypatch: pytest.MonkeyPatch
):
    stage.context.agent, stage.context.model = "antigravity-agent", "gemini-4-neon"
    result, models, snapshots = _dispatch_with(stage, [ACCOUNT_WIDE_ERROR], monkeypatch)

    assert result is not None
    assert models == ["gemini-4-neon"]
    assert stage.model_step_downs == []
    assert snapshots == 0
    record = result.payload[QUOTA_PARK_KEY]
    assert (record["stage"], record["exhausted_agent"], record["exhausted_model"]) == (
        "plan",
        "antigravity-agent",
        "gemini-4-neon",
    )
    assert (record["reset_at"], record["resume_after"]) == ("2099-12-01T05:58:00Z", "2099-12-01T05:59:00Z")
    assert stage.context.model == "gemini-4-neon"
    assert not Path(model_marker_path("antigravity-agent", "gemini-4-neon")).exists()


def test_a_per_model_quota_still_steps_down(stage: PlanStage, monkeypatch: pytest.MonkeyPatch):
    result, models, _snapshots = _dispatch_with(stage, [QUOTA_ERROR, None], monkeypatch)

    assert result is None
    assert models == ["claude-opus-5-5", "claude-sonnet-4-6"]
    assert [record["replacement_model"] for record in stage.model_step_downs] == ["claude-sonnet-4-6"]
