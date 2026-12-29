from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli.commands._flow_report import _report_flow_summary
from sandbox_executor.flow import (
    FlowContext,
    FlowStage,
    PipelineEngine,
    PlanCandidate,
    StageResult,
    StageStatus,
    adopt_existing_plan,
    plan_candidates,
    publish_planned_branches,
    record_plan_branch,
    run_intent_stage,
    run_plan_stage,
)
from sandbox_executor.flow.checkpoint import load_checkpoint, save_checkpoint
from sandbox_executor.flow.stages.plan_scope_guard import _PLAN_SCOPE_MISMATCH
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.naming import model_code, ticker_for

from tests.flow.helpers import (
    FakeRoleAgents,
    _append_jsonl,
    _dispatch_context,
    _git,
    _push_child_branch,
    stage4_halts_at_consensus,
)
from tests.flow.stage_templates import StageStart


def _plan_branches(repo: Path) -> list[str]:
    raw = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/")
    return sorted(
        name
        for line in raw.splitlines()
        if "/P-" in (name := line.strip()) and name.endswith("/_") and "/E-" not in name
    )


def _after_stage_1(
    stage_start: Callable[..., StageStart], checkpoint_path: Path | None = None
) -> tuple[Path, Path, FlowContext]:
    start = stage_start("intent")
    if checkpoint_path is not None:
        start.ctx.checkpoint_path = str(checkpoint_path)
    return start.host, start.origin, start.ctx


@contextmanager
def _kill_stage2_at(attr: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:

    def _kill(*_args: Any, **_kwargs: Any) -> Any:
        raise KeyboardInterrupt("simulated kill")

    with monkeypatch.context() as mp:
        mp.setattr(f"sandbox_executor.flow.stages.plan.{attr}", _kill)
        yield


def _resume_from_plan(
    checkpoint_path: Path,
    tmp_path: Path,
    origin: Path,
    clock_offset: int = 5,
) -> tuple[FlowContext, FakeRoleAgents, dict[str, StageResult]]:
    checkpoint = load_checkpoint(str(checkpoint_path))
    ctx = checkpoint.context
    agents = FakeRoleAgents(tmp_path, origin, clock_offset=clock_offset)
    ctx.dispatcher = agents
    with stage4_halts_at_consensus():
        results = PipelineEngine(ctx, from_stage=FlowStage.PLAN, checkpoint_path=str(checkpoint_path)).run()
    return ctx, agents, results


class _KillBeforePushAgents(FakeRoleAgents):
    def _plan(self, work: Path, args: list[str], kwargs: dict[str, Any]) -> int:
        super()._plan(work, args, kwargs)
        raise KeyboardInterrupt("killed after planner commit, before host push")


class _KillInsidePlannerAgents(FakeRoleAgents):
    def _plan(self, work: Path, args: list[str], _kwargs: dict[str, Any]) -> int:
        intent_branch, agent, model = args
        plan_id = f"P-{self.now()}-{ticker_for(agent)}-{model_code(model)}"
        plan_branch = f"{intent_branch.removesuffix('/_')}/{plan_id}/_"
        _git(work, "checkout", "-q", "-B", plan_branch, f"refs/remotes/origin/{intent_branch}")
        raise KeyboardInterrupt("killed inside planner before plan commit")


class TestKillWindowResume:
    def test_w3_kill_after_push_resumes_and_adopts_pushed_plan_branch(self, flow_repos, tmp_path, monkeypatch):
        host, origin = flow_repos
        cp_path = tmp_path / "checkpoint.json"
        first_agents = FakeRoleAgents(tmp_path, origin, clock_offset=0)
        first_ctx = _dispatch_context(host, first_agents)

        with (
            stage4_halts_at_consensus(),
            _kill_stage2_at("_fetch_refspecs_error", monkeypatch),
            pytest.raises(KeyboardInterrupt),
        ):
            PipelineEngine(first_ctx, checkpoint_path=str(cp_path)).run()

        origin_before = _plan_branches(origin)
        assert len(origin_before) == 1
        pushed_branch = origin_before[0]
        killed_cp = load_checkpoint(str(cp_path))
        assert killed_cp.current_stage == FlowStage.PLAN
        assert killed_cp.context.plan_branch == pushed_branch
        assert "plan" not in killed_cp.completed_stages

        resumed_ctx, resumed_agents, results = _resume_from_plan(cp_path, tmp_path, origin, clock_offset=10)

        assert results["plan"].status == StageStatus.SUCCESS, results["plan"].error
        assert _plan_branches(origin) == [pushed_branch]
        assert _plan_branches(host) == [pushed_branch]
        assert "planner" not in resumed_agents.roles()
        assert resumed_ctx.plan_branch == pushed_branch
        assert results["execute"].status == StageStatus.SUCCESS
        assert any(pushed_branch in line and "adopt" in line.lower() for line in resumed_ctx.logs)

    def test_w2_kill_before_push_resumes_publishes_and_adopts_local_plan_branch(self, flow_repos, tmp_path):
        host, origin = flow_repos
        cp_path = tmp_path / "checkpoint.json"
        first_agents = _KillBeforePushAgents(tmp_path, origin, clock_offset=0)
        first_ctx = _dispatch_context(host, first_agents)

        with stage4_halts_at_consensus(), pytest.raises(KeyboardInterrupt):
            PipelineEngine(first_ctx, checkpoint_path=str(cp_path)).run()

        local_before = _plan_branches(host)
        assert len(local_before) == 1
        local_branch = local_before[0]
        assert _plan_branches(origin) == []

        resumed_ctx, resumed_agents, results = _resume_from_plan(cp_path, tmp_path, origin, clock_offset=10)

        assert results["plan"].status == StageStatus.SUCCESS, results["plan"].error
        assert _plan_branches(origin) == [local_branch]
        assert _plan_branches(host) == [local_branch]
        assert "planner" not in resumed_agents.roles()
        assert resumed_ctx.plan_branch == local_branch
        assert results["execute"].status == StageStatus.SUCCESS
        assert any(local_branch in line and "adopt" in line.lower() for line in resumed_ctx.logs)

    def test_w1_kill_inside_planner_ignores_incomplete_local_branch_and_plans_afresh(self, flow_repos, tmp_path):
        host, origin = flow_repos
        cp_path = tmp_path / "checkpoint.json"
        first_agents = _KillInsidePlannerAgents(tmp_path, origin, clock_offset=0)
        first_ctx = _dispatch_context(host, first_agents)

        with stage4_halts_at_consensus(), pytest.raises(KeyboardInterrupt):
            PipelineEngine(first_ctx, checkpoint_path=str(cp_path)).run()

        local_before = _plan_branches(host)
        assert len(local_before) == 1
        stale_branch = local_before[0]
        assert _plan_branches(origin) == []

        resumed_ctx, resumed_agents, results = _resume_from_plan(cp_path, tmp_path, origin, clock_offset=10)

        assert resumed_agents.roles().count("planner") == 1
        assert results["plan"].status == StageStatus.SUCCESS, results["plan"].error
        assert results["execute"].status == StageStatus.SUCCESS, results["execute"].error
        origin_after = _plan_branches(origin)
        assert len(origin_after) == 1
        new_branch = origin_after[0]
        assert new_branch != stale_branch
        assert resumed_ctx.plan_branch == new_branch
        assert any(stale_branch in line and "ignored" in line.lower() for line in resumed_ctx.logs)


class TestPlanCandidatesAndAdoption:
    def test_branch_without_plans_jsonl_row_is_incomplete(self, stage_start, tmp_path):
        host, origin, ctx = _after_stage_1(stage_start)
        intent_prefix = ctx.intent_branch.removesuffix("/_")
        stale = _push_child_branch(tmp_path, origin, ctx.intent_branch, "P-1000-CLA-CO5.5")
        _git(host, "fetch", "-q", "origin")

        candidates = plan_candidates(str(host), intent_prefix)

        assert [c.branch for c in candidates] == [stale]
        assert candidates[0].published is True
        assert candidates[0].complete is False
        assert candidates[0].missing == "no plans.jsonl row"

    def test_branch_whose_row_names_an_absent_plan_file_is_incomplete(self, stage_start):
        host, _origin, ctx = _after_stage_1(stage_start)
        intent_prefix = ctx.intent_branch.removesuffix("/_")
        plan_id = "P-1000-CLA-CO5.5"
        plan_branch = f"{intent_prefix}/{plan_id}/_"
        _git(host, "checkout", "-q", "-B", plan_branch, f"refs/remotes/origin/{ctx.intent_branch}")
        _append_jsonl(
            host / "holon-knowledge/ledger/plans.jsonl",
            {"plan_id": plan_id, "intent_branch": ctx.intent_branch, "plan_file": f"plans/{plan_id}.md"},
        )
        _git(host, "add", "-A")
        _git(host, "commit", "-q", "-m", "row without plan file")

        candidates = plan_candidates(str(host), intent_prefix)

        assert len(candidates) == 1
        assert candidates[0] == PlanCandidate(
            branch=plan_branch,
            ref=f"refs/heads/{plan_branch}",
            published=False,
            missing="plan file not found",
        )
        assert candidates[0].complete is False

    def test_fake_planner_branch_is_complete_locally_and_when_pushed(self, stage_start):
        host, _origin, ctx = _after_stage_1(stage_start)
        agents = ctx.dispatcher
        intent_prefix = ctx.intent_branch.removesuffix("/_")
        agents("planner", ctx.agent, ctx.model, [ctx.intent_branch, ctx.agent, ctx.model], target_worktree=str(host))

        (local_cand,) = plan_candidates(str(host), intent_prefix)
        assert local_cand.complete is True
        assert local_cand.published is False
        assert local_cand.ref == f"refs/heads/{local_cand.branch}"

        _git(host, "push", "-q", "origin", local_cand.branch)
        (pushed_cand,) = plan_candidates(str(host), intent_prefix)
        assert pushed_cand.complete is True
        assert pushed_cand.published is True
        assert pushed_cand.ref == f"refs/remotes/origin/{local_cand.branch}"

    def test_candidates_order_by_numeric_timestamp_then_branch_name(self, stage_start):
        host, _origin, ctx = _after_stage_1(stage_start)
        intent_prefix = ctx.intent_branch.removesuffix("/_")
        for plan_id in ("P-1000-CLA-CO5.5", "P-999-ZZZ-CO5.5", "P-1000-ANA-G4A"):
            _git(host, "branch", f"{intent_prefix}/{plan_id}/_", f"refs/remotes/origin/{ctx.intent_branch}")

        candidates = plan_candidates(str(host), intent_prefix)

        assert [c.branch for c in candidates] == [
            f"{intent_prefix}/P-999-ZZZ-CO5.5/_",
            f"{intent_prefix}/P-1000-ANA-G4A/_",
            f"{intent_prefix}/P-1000-CLA-CO5.5/_",
        ]

    def test_adopt_existing_plan_returns_empty_with_no_or_only_incomplete_candidates_or_replan_feedback(
        self, stage_start, tmp_path
    ):
        host, origin, ctx = _after_stage_1(stage_start)
        agents = ctx.dispatcher
        intent_prefix = ctx.intent_branch.removesuffix("/_")

        assert adopt_existing_plan(ctx, intent_prefix) == ("", None)

        _push_child_branch(tmp_path, origin, ctx.intent_branch, "P-1000-CLA-CO5.5")
        _git(host, "fetch", "-q", "origin")
        assert adopt_existing_plan(ctx, intent_prefix) == ("", None)

        agents("planner", ctx.agent, ctx.model, [ctx.intent_branch, ctx.agent, ctx.model], target_worktree=str(host))
        ctx.intent_data["replan_feedback"] = "over budget: write a smaller plan"
        assert adopt_existing_plan(ctx, intent_prefix) == ("", None)

    def test_adopt_existing_plan_publishes_local_only_complete_branch_and_reports_push_errors(
        self, stage_start, host_push_waits
    ):
        host, origin, ctx = _after_stage_1(stage_start)
        agents = ctx.dispatcher
        intent_prefix = ctx.intent_branch.removesuffix("/_")
        agents("planner", ctx.agent, ctx.model, [ctx.intent_branch, ctx.agent, ctx.model], target_worktree=str(host))
        (local_branch,) = _plan_branches(host)

        _git(host, "config", "remote.origin.pushurl", "https://127.0.0.1:9/unreachable/repo.git")
        adopted, err = adopt_existing_plan(ctx, intent_prefix)
        assert adopted == ""
        assert err is not None and f"host push of '{local_branch}'" in err
        assert _plan_branches(origin) == []

        _git(host, "config", "--unset", "remote.origin.pushurl")
        adopted, err = adopt_existing_plan(ctx, intent_prefix)
        assert err is None
        assert adopted == local_branch
        assert _plan_branches(origin) == [local_branch]
        assert host_push_waits == [1.0, 2.0]


class TestStage2AdoptionWiring:
    def test_two_complete_plan_branches_adopt_the_newest_without_redispatching(self, flow_repos, tmp_path):
        host, origin = flow_repos
        first_agents = FakeRoleAgents(tmp_path, origin, clock_offset=0)
        ctx = _dispatch_context(host, first_agents)
        assert run_intent_stage(ctx).status == StageStatus.SUCCESS
        assert run_plan_stage(ctx).status == StageStatus.SUCCESS
        first_branch = ctx.plan_branch
        assert first_branch is not None

        second_agents = FakeRoleAgents(tmp_path, origin, clock_offset=10)
        ctx.dispatcher = second_agents
        ctx.intent_data["replan_feedback"] = "re-plan requested"
        ctx.plan_branch = None
        assert run_plan_stage(ctx).status == StageStatus.SUCCESS
        assert second_agents.roles() == ["planner"]
        second_branch = ctx.plan_branch
        assert second_branch is not None and second_branch != first_branch

        third_agents = FakeRoleAgents(tmp_path, origin, clock_offset=20)
        ctx.dispatcher = third_agents
        ctx.intent_data.pop("replan_feedback", None)
        ctx.logs.clear()
        res = run_plan_stage(ctx)

        assert res.status == StageStatus.SUCCESS
        assert "planner" not in third_agents.roles()
        assert ctx.plan_branch == second_branch
        assert _plan_branches(origin) == sorted([first_branch, second_branch])
        assert any(first_branch in line and second_branch in line for line in ctx.logs)
        assert any(second_branch in line and "newest complete" in line for line in ctx.logs)

    def test_no_complete_plan_branch_dispatches_planner_and_succeeds(self, stage_start, tmp_path):
        _host, origin, ctx = _after_stage_1(stage_start)
        agents = ctx.dispatcher

        stale = _push_child_branch(tmp_path, origin, ctx.intent_branch, "P-1000-CLA-CO5.5")
        res = run_plan_stage(ctx)

        assert res.status == StageStatus.SUCCESS
        assert agents.roles() == ["planner"]
        assert ctx.plan_branch is not None and ctx.plan_branch != stale
        assert any(stale in line and "ignored" in line for line in ctx.logs)

    def test_failed_push_of_local_only_complete_branch_fails_stage2_and_leaves_plan_branch_unset(
        self, stage_start, host_push_waits
    ):
        host, _origin, ctx = _after_stage_1(stage_start)
        agents = ctx.dispatcher
        agents("planner", ctx.agent, ctx.model, [ctx.intent_branch, ctx.agent, ctx.model], target_worktree=str(host))
        agents.calls.clear()
        (local_branch,) = _plan_branches(host)

        _git(host, "config", "remote.origin.pushurl", "https://127.0.0.1:9/unreachable/repo.git")
        ctx.plan_branch = None
        res = run_plan_stage(ctx)

        assert res.status == StageStatus.FAILED
        assert f"host push of '{local_branch}'" in (res.error or "")
        assert ctx.plan_branch is None
        assert host_push_waits == [1.0, 2.0]
        assert "planner" not in agents.roles()


class TestRecordPlanBranchBeforePush:
    def test_checkpoint_records_plan_branch_before_failed_push(self, stage_start, tmp_path, host_push_waits):
        cp_path = tmp_path / "checkpoint.json"
        host, origin, ctx = _after_stage_1(stage_start, checkpoint_path=cp_path)
        _git(host, "config", "remote.origin.pushurl", "https://127.0.0.1:9/unreachable/repo.git")

        res = run_plan_stage(ctx)

        assert res.status == StageStatus.FAILED
        assert "host push of" in (res.error or "")
        assert host_push_waits == [1.0, 2.0]
        assert _plan_branches(origin) == []
        (local_branch,) = _plan_branches(host)
        recorded_cp = load_checkpoint(str(cp_path))
        assert recorded_cp.current_stage == FlowStage.PLAN
        assert recorded_cp.context.plan_branch == local_branch
        assert "plan" not in recorded_cp.completed_stages
        assert ctx.plan_branch is None

    def test_save_error_fails_stage2_before_push_and_next_run_adopts_without_planner(
        self, stage_start, tmp_path, monkeypatch
    ):
        cp_path = tmp_path / "checkpoint.json"
        host, origin, ctx = _after_stage_1(stage_start, checkpoint_path=cp_path)
        agents = ctx.dispatcher

        def _disk_full(*_args: Any, **_kwargs: Any) -> Any:
            raise OSError("disk full")

        with monkeypatch.context() as mp:
            mp.setattr("sandbox_executor.flow.stages.plan_resume.save_checkpoint", _disk_full)
            res = run_plan_stage(ctx)

        assert res.status == StageStatus.FAILED
        (local_branch,) = _plan_branches(host)
        assert str(cp_path) in (res.error or "")
        assert local_branch in (res.error or "")
        assert _plan_branches(origin) == []
        assert ctx.plan_branch is None

        agents.calls.clear()
        res_retry = run_plan_stage(ctx)
        assert res_retry.status == StageStatus.SUCCESS
        assert "planner" not in agents.roles()
        assert ctx.plan_branch == local_branch
        assert _plan_branches(origin) == [local_branch]

    def test_replan_record_never_persists_replan_feedback_and_restores_live_context(self, stage_start, tmp_path):
        cp_path = tmp_path / "checkpoint.json"
        _host, _origin, ctx = _after_stage_1(stage_start, checkpoint_path=cp_path)
        ctx.plan_branch = "I-1-old/P-1-CLA-CO5.5/_"
        ctx.stage_results["plan"] = StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)
        ctx.intent_data["replan_feedback"] = "over budget: shrink plan"
        new_branch = f"{ctx.intent_branch.removesuffix('/_')}/P-2-CLA-CO5.5/_"

        err = record_plan_branch(ctx, new_branch)

        assert err is None
        saved_cp = load_checkpoint(str(cp_path))
        assert saved_cp.current_stage == FlowStage.PLAN
        assert saved_cp.context.plan_branch == new_branch
        assert "plan" not in saved_cp.completed_stages
        assert "replan_feedback" not in saved_cp.context.intent_data
        assert ctx.plan_branch == "I-1-old/P-1-CLA-CO5.5/_"
        assert ctx.stage_results["plan"].status == StageStatus.SUCCESS
        assert ctx.intent_data["replan_feedback"] == "over budget: shrink plan"

    def test_successful_stage2_leaves_live_context_with_plan_branch_and_success_result(self, stage_start, tmp_path):
        cp_path = tmp_path / "checkpoint.json"
        _host, _origin, ctx = _after_stage_1(stage_start, checkpoint_path=cp_path)

        res = run_plan_stage(ctx)

        assert res.status == StageStatus.SUCCESS
        assert ctx.plan_branch is not None
        assert ctx.stage_results["plan"].status == StageStatus.SUCCESS
        assert publish_planned_branches is not None


class _FailingPlannerAgents(FakeRoleAgents):
    def _plan(self, _work: Path, _args: list[str], _kwargs: dict[str, Any]) -> int:
        return 2


class TestStage2ClearsStaleDownstreamResults:
    def test_narrowed_scope_resume_clears_stale_stage3_overlap_refusal_everywhere(
        self, flow_repos, tmp_path, capsys: pytest.CaptureFixture[str]
    ):
        host, origin = flow_repos
        cp_path = tmp_path / "checkpoint.json"
        first_agents = FakeRoleAgents(tmp_path, origin, clock_offset=0)
        ctx = _dispatch_context(
            host,
            first_agents,
            intent_data={
                **default_assumptions_fields(),
                "slug": "stale-overlap-narrowed",
                "goal": "Update app and extra",
                "scope": ["src/app.py", "src/extra.py"],
                "labels": ["flow"],
            },
        )
        assert run_intent_stage(ctx).status == StageStatus.SUCCESS
        assert run_plan_stage(ctx).status == StageStatus.SUCCESS
        ctx.stage_results["execute"] = StageResult(
            stage=FlowStage.EXECUTE,
            status=StageStatus.FAILED,
            error="Execute stage failed: overlap refusal with PR #42",
        )
        save_checkpoint(ctx, str(cp_path))

        loaded_ctx = load_checkpoint(str(cp_path)).context
        resumed_agents = FakeRoleAgents(tmp_path, origin, clock_offset=10)
        loaded_ctx.dispatcher = resumed_agents
        loaded_ctx.intent_data["scope"] = ["src/app.py"]

        results = PipelineEngine(loaded_ctx, from_stage=FlowStage.PLAN, checkpoint_path=str(cp_path)).run()

        assert results["plan"].status == StageStatus.FAILED
        assert results["plan"].payload["failure_reason"] == _PLAN_SCOPE_MISMATCH
        assert "overlap refusal" not in (results["plan"].error or "")
        assert "execute" not in results
        assert "execute" not in loaded_ctx.stage_results
        assert results["intent"].status == StageStatus.SUCCESS
        assert "planner" not in resumed_agents.roles()

        reloaded_cp = load_checkpoint(str(cp_path))
        assert "execute" not in reloaded_cp.context.stage_results
        assert reloaded_cp.context.stage_results["intent"].status == StageStatus.SUCCESS
        assert reloaded_cp.context.stage_results["plan"].status == StageStatus.FAILED

        _report_flow_summary(loaded_ctx, loaded_ctx.to_dict(), json_output=False)
        summary_output = capsys.readouterr().out
        assert "execute: not run" in summary_output
        assert "overlap refusal" not in summary_output
        assert "--amend-intent" in summary_output
        assert "fresh Stage 1" not in summary_output

    def test_non_scope_stage2_failure_clears_stale_stage3_overlap_refusal(self, flow_repos, tmp_path):
        host, origin = flow_repos
        cp_path = tmp_path / "checkpoint.json"
        first_agents = FakeRoleAgents(tmp_path, origin, clock_offset=0)
        ctx = _dispatch_context(host, first_agents)
        assert run_intent_stage(ctx).status == StageStatus.SUCCESS
        ctx.stage_results["plan"] = StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)
        ctx.stage_results["execute"] = StageResult(
            stage=FlowStage.EXECUTE,
            status=StageStatus.FAILED,
            error="Execute stage failed: overlap refusal with PR #42",
        )
        save_checkpoint(ctx, str(cp_path))

        loaded_ctx = load_checkpoint(str(cp_path)).context
        loaded_ctx.dispatcher = _FailingPlannerAgents(tmp_path, origin, clock_offset=10)

        results = PipelineEngine(loaded_ctx, from_stage=FlowStage.PLAN, checkpoint_path=str(cp_path)).run()

        assert results["plan"].status == StageStatus.FAILED
        assert "overlap refusal" not in (results["plan"].error or "")
        assert "execute" not in results
        assert "execute" not in loaded_ctx.stage_results
        assert results["intent"].status == StageStatus.SUCCESS

        reloaded_cp = load_checkpoint(str(cp_path))
        assert "execute" not in reloaded_cp.context.stage_results
        assert reloaded_cp.context.stage_results["plan"].status == StageStatus.FAILED


def _record_amendment_row(host: Path, ctx: FlowContext, **changes: Any) -> None:
    _git(host, "checkout", "-q", "-B", str(ctx.intent_branch), f"refs/remotes/origin/{ctx.intent_branch}")
    ledger = host / "holon-knowledge/ledger/intents.jsonl"
    earlier = json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])
    _append_jsonl(ledger, {**earlier, **changes, "status": "amended", "amended_at": "2100-01-01T00:00:00Z"})
    _git(host, "add", "-A")
    _git(host, "commit", "-q", "-m", "intent: amended")
    _git(host, "push", "-q", "origin", str(ctx.intent_branch))


class TestAdoptionAfterAmendment:
    @staticmethod
    def _published_plan(host: Path, ctx: FlowContext) -> str:
        ctx.dispatcher(
            "planner", ctx.agent, ctx.model, [ctx.intent_branch, ctx.agent, ctx.model], target_worktree=str(host)
        )
        (plan_branch,) = _plan_branches(host)
        _git(host, "push", "-q", "origin", plan_branch)
        return plan_branch

    def test_stage2_skips_plan_branch_predating_goal_amendment(self, stage_start):
        host, _origin, ctx = _after_stage_1(stage_start)
        plan_branch = self._published_plan(host, ctx)
        _record_amendment_row(host, ctx, goal="Change the application and greet by name")

        assert adopt_existing_plan(ctx, ctx.intent_branch.removesuffix("/_")) == ("", None)
        assert any(f"'{plan_branch}' predates the amendment of goal and is not adopted" in line for line in ctx.logs)

    def test_stage2_adopts_when_only_scope_was_amended(self, stage_start):
        host, _origin, ctx = _after_stage_1(stage_start)
        plan_branch = self._published_plan(host, ctx)
        _record_amendment_row(host, ctx, scope=["src/app.py", "src/extra.py"])

        assert adopt_existing_plan(ctx, ctx.intent_branch.removesuffix("/_")) == (plan_branch, None)
        assert not any("predates the amendment" in line for line in ctx.logs)
