from __future__ import annotations

import ast
import inspect
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar

import pytest
from sandbox_executor import flow as flow_module
from sandbox_executor.budgets import MAX_SUB_INTENT_DEPTH
from sandbox_executor.flow import FlowContext, FlowStage, PipelineEngine, StageResult, StageStatus
from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.child_progress import next_child_action
from sandbox_executor.flow.github.merge import MergeResult
from sandbox_executor.flow.github.pr_metadata import generate_semantic_pr_metadata
from sandbox_executor.flow.stages.children import _build_child_intent, _child_context, _child_run_error, resume_children
from sandbox_executor.flow.stages.integration import integrate_children
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.plan_paths import plan_file_for_branch

from tests.flow.decomposition_fakes import (
    AGENT,
    MODEL,
    UNSYNCED_GATE,
    ChildReviews,
    NestedRoleAgents,
    child_branch,
    decomposed_flow,
    halted_review,
    name_children_without_origin,
)
from tests.flow.helpers import SUB_INTENT_LIST, BudgetRoleAgents, _budget_context, _git


class _Recorder:
    def __init__(self, return_value: Any = None, side_effect: Callable[..., Any] | None = None) -> None:
        self.return_value = return_value
        self.side_effect = side_effect
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        if self.side_effect is not None:
            return self.side_effect(*args, **kwargs)
        return self.return_value


def _decomposed_context(host: Path, origin: Path, tmp_path: Path) -> tuple[FlowContext, BudgetRoleAgents]:
    agents = NestedRoleAgents(tmp_path, origin, plans=[(9.0, SUB_INTENT_LIST), (2.0, "")])
    return _budget_context(host, agents, 5.0), agents


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    return subprocess.run(["git", "merge-base", "--is-ancestor", ancestor, descendant], cwd=repo).returncode == 0


def _plan_file(execution_branch: str) -> str:
    plan_id = execution_branch.removesuffix("/_").split("/")[-2]
    return f"src/{plan_id.replace('-', '_')}.py"


def _tip_a_child_was_cut_from(origin: Path, child: str) -> str:
    created = f"--grep=intent: created {child}"
    intent_commit = _git(origin, "rev-list", "-1", "--fixed-strings", created, f"refs/heads/{child}")
    return _git(origin, "rev-parse", f"{intent_commit}^")


def _assert_children_nest_under_the_plan_branch_and_ran_one_after_another(
    origin: Path, plan: str, reviews: ChildReviews, execute: StageResult
) -> None:
    first, second = execute.payload["children_progress"]
    original_plan_tip = _git(origin, "rev-parse", f"refs/heads/{plan}^1^1")
    for entry in (first, second):
        assert entry["intent_branch"].startswith(plan.removesuffix("/_") + "/P-")
        assert entry["slug"] not in entry["intent_branch"] and "--" not in entry["intent_branch"]
        assert reviews.gh.prs[entry["pr_number"]]["base"] == plan
        assert entry["status"] == "merged"
    assert _tip_a_child_was_cut_from(origin, first["intent_branch"]) == original_plan_tip
    assert _tip_a_child_was_cut_from(origin, second["intent_branch"]) == first["merge_commit"]
    assert _is_ancestor(origin, first["merge_commit"], second["execution_branch"])
    first_file = _plan_file(first["execution_branch"])
    assert _git(origin, "show", f"refs/heads/{second['execution_branch']}:{first_file}").startswith("PLAN = ")
    merges = _git(origin, "rev-list", "--first-parent", "--merges", "--parents", f"refs/heads/{plan}").splitlines()
    assert [line.split()[0] for line in reversed(merges)] == [first["merge_commit"], second["merge_commit"]]
    assert all(len(line.split()) == 3 for line in merges)
    assert [line.split()[2] for line in reversed(merges)] == [
        _git(origin, "rev-parse", f"refs/heads/{entry['execution_branch']}") for entry in (first, second)
    ]
    merge_calls = reviews.gh.merge_calls()
    assert [call[2] for call in merge_calls] == [str(first["pr_number"]), str(second["pr_number"])]
    assert all(
        "--merge" in call and not {"--squash", "--rebase", "--delete-branch"} & set(call) for call in merge_calls
    )


def test_children_of_a_squash_only_repository_are_squashed_into_the_plan_branch(flow_repos, tmp_path):
    host, origin = flow_repos
    ctx, _agents = _decomposed_context(host, origin, tmp_path)

    with decomposed_flow(origin, tmp_path) as reviews:
        reviews.gh.allow_merge_commit = False
        results = PipelineEngine(ctx).run()

    execute = results["execute"]
    assert execute.status == StageStatus.SUCCESS
    first, second = execute.payload["children_progress"]
    assert (first["status"], second["status"]) == ("merged", "merged")
    assert _git(origin, "rev-parse", f"{second['merge_commit']}^") == first["merge_commit"]
    assert _tip_a_child_was_cut_from(origin, second["intent_branch"]) == first["merge_commit"]
    for entry in (first, second):
        assert len(_git(origin, "rev-list", "--parents", "-n", "1", entry["merge_commit"]).split()) == 2
    merge_calls = reviews.gh.merge_calls()
    assert len(merge_calls) == 2
    assert all(
        "--squash" in call and not {"--merge", "--rebase", "--delete-branch"} & set(call) for call in merge_calls
    )


def _resume_execute_stage(host: Path, agents: BudgetRoleAgents) -> StageResult:
    checkpoint = load_checkpoint(get_default_checkpoint_path(str(host), "budget-test"))
    checkpoint.context.dispatcher = agents
    return PipelineEngine(checkpoint.context, from_stage=checkpoint.current_stage).run()["execute"]


def test_an_attribution_line_in_a_squashed_child_halts_stage_3_and_every_resume(flow_repos, tmp_path):
    host, origin = flow_repos
    ctx, agents = _decomposed_context(host, origin, tmp_path)
    co_author = "Co-authored-by: Agent <agent@example.test>"

    with decomposed_flow(origin, tmp_path) as reviews:
        reviews.gh.allow_merge_commit = False
        reviews.gh.appended_attribution_line = co_author
        halted = PipelineEngine(ctx).run()["execute"]
        merged_as = _git(origin, "rev-parse", f"refs/heads/{ctx.plan_branch}")
        dispatched_before, reviewed_before = list(agents.calls), list(reviews.reviewed)
        resumed = _resume_execute_stage(host, agents)

    assert halted.status == resumed.status == StageStatus.FAILED
    assert halted.error == resumed.error
    assert halted.error == (
        f"Execute stage failed: sub-intent 1/2 'add-the-parser' could not be merged into '{ctx.plan_branch}' "
        f"(PR #101): PR #101 is merged as {merged_as}, but its message carries the attribution line '{co_author}'"
    )
    for execute in (halted, resumed):
        assert [e["status"] for e in execute.payload["children_progress"]] == ["review_done", "pending"]
    assert len(reviews.gh.merge_calls()) == 1
    assert (agents.calls, reviews.reviewed) == (dispatched_before, reviewed_before)
    assert [p["slug"] for p in agents.intent_payloads[1:]] == ["add-the-parser"]


def test_a_child_pr_whose_base_is_main_is_refused_and_stage_3_fails_naming_it(flow_repos, tmp_path):
    host, origin = flow_repos
    ctx, agents = _decomposed_context(host, origin, tmp_path)

    with decomposed_flow(origin, tmp_path, bases={"add-the-parser": "main"}) as reviews:
        results = PipelineEngine(ctx).run()

    execute = results["execute"]
    assert execute.status == StageStatus.FAILED
    assert execute.error.startswith(
        f"Execute stage failed: sub-intent 1/2 'add-the-parser' could not be merged into '{ctx.plan_branch}' "
        "(PR #101): "
    )
    assert "'main' is main, master or the repository default branch" in execute.error
    assert reviews.gh.merge_calls() == []
    assert reviews.gh.prs[101]["state"] == "OPEN"
    assert _git(origin, "rev-parse", "refs/heads/main") == _git(host, "rev-parse", "origin/main")
    assert _git(origin, "rev-list", "--merges", f"refs/heads/{ctx.plan_branch}") == ""
    # why: refused only at the merge, so the child stays review_done and a resume retries the merge
    first, second = execute.payload["children_progress"]
    assert (first["status"], second["status"]) == ("review_done", "pending")
    assert "'main' is main, master or the repository default branch" in first["merge_error"]
    assert next_child_action(first) == "merge"
    assert [p["slug"] for p in agents.intent_payloads[1:]] == ["add-the-parser"]
    assert "review" not in results


def test_a_resume_continues_the_failed_child_without_dispatching_anything_again(flow_repos, tmp_path):
    host, origin = flow_repos
    ctx, agents = _decomposed_context(host, origin, tmp_path)

    with decomposed_flow(origin, tmp_path, fail_once_for="add-the-cli-flag") as reviews:
        first_run = PipelineEngine(ctx).run()
        assert first_run["execute"].status == StageStatus.FAILED
        assert "sub-intent 2/2 'add-the-cli-flag' failed at stage 'review'" in first_run["execute"].error
        progress = first_run["execute"].payload["children_progress"]
        assert [e["status"] for e in progress] == ["merged", "failed"]
        dispatched_before = list(agents.calls)
        created_before = list(reviews.created)
        first_child_checkpoint = Path(
            get_default_checkpoint_path(ctx.target_worktree, progress[0]["intent_branch"].removesuffix("/_"))
        ).read_bytes()

        checkpoint = load_checkpoint(get_default_checkpoint_path(str(host), "budget-test"))
        assert checkpoint.current_stage.value == "execute"
        resumed_ctx = checkpoint.context
        resumed_ctx.dispatcher = agents
        resumed = PipelineEngine(resumed_ctx, from_stage=checkpoint.current_stage).run()

    assert agents.calls == dispatched_before
    (combined,) = [n for n in reviews.created if n not in created_before]
    assert reviews.gh.prs[combined]["base"] == "main"
    assert reviews.gh.prs[combined]["head"] == resumed_ctx.execution_branch
    second = [r for r in reviews.reviewed if r["slug"] == "add-the-cli-flag"]
    assert len(second) == 2 and second[0]["number"] == second[1]["number"]
    assert (
        Path(
            get_default_checkpoint_path(ctx.target_worktree, progress[0]["intent_branch"].removesuffix("/_"))
        ).read_bytes()
        == first_child_checkpoint
    )
    assert any("Stage 3 resume: the plan was already decomposed" in line for line in resumed_ctx.logs)
    execute = resumed["execute"]
    assert execute.status == StageStatus.SUCCESS
    assert [e["status"] for e in execute.payload["children_progress"]] == ["merged", "merged"]
    assert [call[2] for call in reviews.gh.merge_calls()] == [str(e["pr_number"]) for e in progress]
    assert resumed["review"].status == StageStatus.HALTED_FOR_HUMAN


def _assert_the_parent_branch_carries_every_record_and_stage_4_halts(
    origin: Path, ctx: FlowContext, results: dict[str, StageResult], reviews: ChildReviews
) -> None:
    execute = results["execute"]
    assert execute.status == StageStatus.SUCCESS and execute.payload["integrated"] is True
    exec_ref = f"refs/heads/{ctx.execution_branch}"
    files = set(_git(origin, "ls-tree", "-r", "--name-only", exec_ref).splitlines())
    parent_plan_file = f"plans/{ctx.plan_branch.removesuffix('/_').rsplit('/', 1)[-1]}.md"
    child_plan_files = {plan_file_for_branch(e["intent_branch"]) for e in execute.payload["children_progress"]}
    assert {parent_plan_file, *child_plan_files} <= files
    rows = read_merged_rows_at_ref(str(origin), exec_ref, "executions.jsonl")
    parent_rows = [r for r in rows if r.get("execution_id") == execute.payload["execution_id"]]
    assert [r.get("integrated", False) for r in parent_rows] == [False, True]
    superseding = parent_rows[-1]
    assert superseding["status"] == "decomposed" and superseding["ledger_revision"] == 2
    assert superseding["plan_branch"] == ctx.plan_branch
    assert [c["slug"] for c in superseding["children"]] == ["add-the-parser", "add-the-cli-flag"]
    assert all(c["merge_commit"] and c["pr_number"] for c in superseding["children"])
    child_ids = {e["execution_branch"].removesuffix("/_").rsplit("/", 1)[-1] for e in execute.payload["children"]}
    assert child_ids <= {r.get("execution_id") for r in rows}
    assert _is_ancestor(origin, f"refs/heads/{ctx.plan_branch}", exec_ref)
    assert reviews.reviewed[-1] == {
        "slug": "budget-test",
        "head": ctx.execution_branch,
        "base": "main",
        "number": reviews.reviewed[-1]["number"],
    }
    assert results["review"].status == StageStatus.HALTED_FOR_HUMAN
    assert any("Pipeline safely halted for human intervention at stage 'review'" in line for line in ctx.logs)
    assert reviews.gh.prs[reviews.reviewed[-1]["number"]]["state"] == "OPEN"

    head_before = _git(origin, "rev-parse", exec_ref)
    again = integrate_children(ctx, "2026-11-09T00:00:00Z", dict(execute.payload))
    assert again.status == StageStatus.SUCCESS
    assert _git(origin, "rev-parse", exec_ref) == head_before
    rows = read_merged_rows_at_ref(str(origin), exec_ref, "executions.jsonl")
    assert sum(bool(r.get("integrated")) for r in rows) == 1


def _plan_rows_on_origin(origin: Path, plan_branch: str) -> list[dict[str, Any]]:
    plan_id = plan_branch.removesuffix("/_").rsplit("/", 1)[-1]
    return [
        r
        for r in read_merged_rows_at_ref(str(origin), f"refs/heads/{plan_branch}", "plans.jsonl")
        if r.get("plan_id") == plan_id
    ]


def _assert_stage_3_ran_the_children_the_plan_row_records(
    origin: Path, ctx: FlowContext, execute: StageResult, parent_execution: dict[str, Any]
) -> None:
    # why: the planner's row already records the decision, so the flow writes no plan row of its own
    (plan_row,) = _plan_rows_on_origin(origin, str(ctx.plan_branch))
    assert plan_row["decomposition_decision"] == "decomposed"
    assert [c["slug"] for c in execute.payload["children"]] == [i["slug"] for i in plan_row["sub_intents"]]
    assert parent_execution["record"]["sub_intents"] == plan_row["sub_intents"]
    assert parent_execution["record"]["plan_branch"] == ctx.plan_branch
    summaries = [
        row
        for row in read_merged_rows_at_ref(str(origin), f"refs/heads/{parent_execution['branch']}", "executions.jsonl")
        if row.get("entry_type") == "summary"
    ]
    assert summaries, "the execution branch carries no summary row"
    assert summaries[0]["status"] == "decomposed"
    assert "sub_intents" not in summaries[0]
    assert summaries[0]["plan_decision"]["sub_intent_count"] == len(plan_row["sub_intents"])


def _checkpoint_crashed_before_the_second_merge(host: Path) -> FlowContext:
    context = load_checkpoint(get_default_checkpoint_path(str(host), "budget-test")).context
    execute = context.stage_results["execute"]
    execute.status = StageStatus.RUNNING
    execute.payload["children_progress"][1].update(status="review_done", merge_commit=None)
    return context


def test_children_nest_under_the_plan_branch_in_order_and_a_resume_after_a_crash_mid_child_reruns_none(
    flow_repos, tmp_path
):
    # why: one costly decomposed run also carries the former integration and plan-decision tests' assertions
    host, origin = flow_repos
    ctx, agents = _decomposed_context(host, origin, tmp_path)
    parent_execution: dict[str, Any] = {}
    run_decomposed = flow_module._run_decomposed_plan

    def spy(context, start_time, record, base_payload):
        parent_execution.update(branch=context.execution_branch, record=record)
        return run_decomposed(context, start_time, record, base_payload)

    with decomposed_flow(origin, tmp_path) as reviews:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("sandbox_executor.flow.stages.execute_outcome._run_decomposed_plan", spy)
            results = PipelineEngine(ctx).run()
        finished = results["execute"]
        assert finished.status == StageStatus.SUCCESS, finished.error
        _assert_children_nest_under_the_plan_branch_and_ran_one_after_another(
            origin, ctx.plan_branch, reviews, finished
        )
        _assert_stage_3_ran_the_children_the_plan_row_records(origin, ctx, finished, parent_execution)
        _assert_the_parent_branch_carries_every_record_and_stage_4_halts(origin, ctx, results, reviews)
        context = _checkpoint_crashed_before_the_second_merge(host)
        dispatched_before = list(agents.calls)
        context.dispatcher = agents

        resumed = PipelineEngine(context, from_stage="execute").run()

    assert agents.calls == dispatched_before
    # why: origin already shows the PR merged, so reconciliation promotes the child without a second merge
    assert len(reviews.gh.merge_calls()) == 2
    assert resumed["execute"].status == StageStatus.SUCCESS
    assert resumed["execute"].payload["children_progress"][1]["status"] == "merged"


class TestChildLoopWithStubbedPipelines:
    _READY: ClassVar[dict[str, StageResult]] = {
        "intent": StageResult(stage=FlowStage.INTENT, status=StageStatus.SUCCESS),
        "review": halted_review(7, "https://github.com/o/r/pull/7"),
        "calibrate": StageResult(
            stage=FlowStage.CALIBRATE, status=StageStatus.SKIPPED, payload={"skipped_by_flag": True}
        ),
    }

    @pytest.fixture(autouse=True)
    def _empty_cwd_repository(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # why: the stage lists the child branches of the cwd repository, so an empty one stands in for the checkout
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        monkeypatch.chdir(tmp_path)

    @classmethod
    def _run_children(
        cls,
        intent_data: dict[str, Any],
        row: dict[str, Any],
        child_results: dict[str, StageResult] | None = None,
        reconcile: Callable[..., Any] | None = None,
        **ctx_kw,
    ) -> tuple[StageResult, FlowContext, list[FlowContext]]:
        ctx = FlowContext(token_reduce=False, intent_data=intent_data, agent=AGENT, model=MODEL, **ctx_kw)
        children: list[FlowContext] = []
        done = child_results or cls._READY

        def fake_run(engine: PipelineEngine) -> dict[str, StageResult]:
            children.append(engine.context)
            return done

        def integrated(context: FlowContext, start_time: str, payload: dict[str, Any]) -> StageResult:
            result = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload=payload)
            context.stage_results["execute"] = result
            return result

        base = {"execution_id": "E-1", "execution_branch": "I-1-parent/P-2-agent-model/E-3-agent-model/_"}
        with pytest.MonkeyPatch.context() as mp:
            name_children_without_origin(mp)
            mp.setattr("sandbox_executor.flow.stages.children._sync_and_retest_child", lambda *_a: UNSYNCED_GATE)
            mp.setattr(PipelineEngine, "run", fake_run)
            mp.setattr(
                "sandbox_executor.flow.stages.children.merge_child_pr", lambda *_a, **_k: MergeResult(True, "m1")
            )
            mp.setattr("sandbox_executor.flow.stages.children.integrate_children", integrated)
            mp.setattr("sandbox_executor.flow.stages.children.save_checkpoint", lambda *_a, **_k: None)
            mp.setattr("sandbox_executor.flow.stages.children._fetch_refspecs_error", lambda *_a, **_k: None)
            mp.setattr("sandbox_executor.flow.stages.children.check_child_plan_base_ci", lambda *_a, **_k: None)
            # why: reconciliation fetches from the real origin, which is unreachable in the review-loop container
            mp.setattr(
                "sandbox_executor.flow.stages.children.reconcile_with_origin", reconcile or (lambda *_a, **_k: [])
            )
            res = flow_module._run_decomposed_plan(ctx, "2026-10-26T00:00:00Z", row, base)
        return res, ctx, children

    _ROW: ClassVar[dict[str, Any]] = {
        "status": "decomposed",
        "plan_branch": "I-1-parent/P-2-agent-model/_",
        "entropy_budget": 5.0,
        "sub_intents": [{"slug": "first", "description": "Add the parser\n- with tests", "goal": "Add the parser"}],
    }

    def test_child_at_exactly_the_depth_cap_runs(self):
        res, ctx, children = self._run_children(
            {"slug": "parent", "sub_intent_depth": MAX_SUB_INTENT_DEPTH - 1},
            self._ROW,
            intent_branch="I-1-parent/_",
            plan_branch="I-1-parent/P-2-agent-model/_",
        )

        assert res.status == StageStatus.SUCCESS
        assert [c.intent_data["sub_intent_depth"] for c in children] == [MAX_SUB_INTENT_DEPTH]
        assert any(
            line.endswith("] Stage 3: all 1 sub-intent(s) merged into 'I-1-parent/P-2-agent-model/_'.")
            for line in ctx.logs
        )

    def test_child_one_deeper_than_the_cap_is_refused(self):
        res, _ctx, children = self._run_children(
            {"slug": "parent", "sub_intent_depth": MAX_SUB_INTENT_DEPTH}, self._ROW, intent_branch="I-1-parent/_"
        )

        assert res.status == StageStatus.FAILED
        assert "deeper than the limit" in (res.error or "")
        assert children == []

    def test_child_payload_fallbacks_and_copies(self):
        labels = ["flow"]
        row = {
            "status": "decomposed",
            "plan_branch": "I-1-parent/P-2-agent-model/_",
            "sub_intents": [{"goal": "Add the parser"}, {"description": "Add the flag\n- detail"}, "not-an-item"],
        }
        res, ctx, children = self._run_children({"slug": "parent", "labels": labels}, row)

        assert res.status == StageStatus.SUCCESS
        plan = "I-1-parent/P-2-agent-model/_"
        assert res.payload["plan_branch"] == plan
        assert [c.intent_data["target_branch"] for c in children] == [plan] * 2
        assert [c.intent_data["parent_intent_id"] for c in children] == ["I-1-parent"] * 2
        assert [c.intent_data["parent_intent_branch"] for c in children] == ["I-1-parent/_"] * 2
        assert [c.intent_data["deciding_branch"] for c in children] == [plan] * 2
        assert [c.intent_data["parent_plan_id"] for c in children] == ["P-2-agent-model"] * 2
        assert not any("parent_execution_id" in c.intent_data for c in children)
        assert [c.intent_data["branch"] for c in children] == [
            child_branch(plan, 100).removesuffix("/_"),
            child_branch(plan, 100, "-2").removesuffix("/_"),
        ]
        first, second = (c.intent_data for c in children)
        assert (first["slug"], first["description"], first["goal"]) == (
            "sub-intent-1",
            "Add the parser",
            "Add the parser",
        )
        assert (second["slug"], second["goal"]) == ("sub-intent-2", "Add the flag\n- detail")
        assert second["description"] == "Add the flag\n- detail"
        assert [c["sub_intent"] for c in (first, second)] == [
            {"slug": "sub-intent-1", "acceptance": "Add the parser"},
            {"slug": "sub-intent-2", "acceptance": "Add the flag\n- detail"},
        ]
        assert "entropy_budget" not in first
        # why: labels are copied, not shared, so a child cannot change its parent's labels
        assert first["labels"] == labels and first["labels"] is not labels
        assert res.payload["sub_intents"] == row["sub_intents"][:2]
        assert ctx.stage_results["execute"] is res
        assert any(line.endswith("] Stage 3: running sub-intent 1 'sub-intent-1'.") for line in ctx.logs)
        assert [e["status"] for e in res.payload["children_progress"]] == ["merged", "merged"]

    def test_child_context_inherits_a_copy_of_the_superseded_pull_requests(self):
        parent = FlowContext(token_reduce=False, superseded_pull_requests=[7])
        child = _child_context(parent, {"slug": "child"})

        assert child.superseded_pull_requests == [7]
        child.superseded_pull_requests.append(9)
        assert parent.superseded_pull_requests == [7]

    def test_child_payload_prefers_the_context_plan_branch_and_hands_down_the_budget(self):
        row = {k: v for k, v in self._ROW.items() if k != "plan_branch"}
        res, _ctx, children = self._run_children(
            {"slug": "parent", "labels": "flow"}, row, intent_branch="I-9-parent/_", plan_branch="I-9-parent/P-3-a-m/_"
        )

        assert res.payload["plan_branch"] == "I-9-parent/P-3-a-m/_"
        (child,) = (c.intent_data for c in children)
        assert child["target_branch"] == child["deciding_branch"] == "I-9-parent/P-3-a-m/_"
        assert child["parent_intent_id"] == "I-9-parent"
        assert child["parent_intent_branch"] == _ctx.intent_branch == "I-9-parent/_"
        assert child["entropy_budget"] == 5.0
        assert (child["description"], child["goal"]) == ("Add the parser\n- with tests", "Add the parser")
        assert "labels" not in child

    def test_without_a_known_plan_branch_no_child_runs_and_the_intent_branch_is_never_the_fallback(self):
        row = {k: v for k, v in self._ROW.items() if k != "plan_branch"}
        res, _ctx, children = self._run_children({"slug": "parent"}, row, intent_branch="I-9-parent/_")

        assert res.status == StageStatus.FAILED
        assert res.error == (
            "Execute stage failed: no plan branch is known, so the sub-intents cannot be nested under it."
        )
        assert children == []

    @pytest.mark.parametrize("review_status", [StageStatus.APPROVED, StageStatus.HALTED_FOR_HUMAN])
    def test_child_at_either_consensus_boundary_status_merges(self, review_status):
        approved = {**self._READY, "review": halted_review(7, "https://github.com/o/r/pull/7", status=review_status)}
        res, _ctx, _children = self._run_children(
            {"slug": "parent"}, self._ROW, child_results=approved, plan_branch=self._ROW["plan_branch"]
        )

        assert res.status == StageStatus.SUCCESS
        assert res.payload["children_progress"][0]["status"] == "merged"

    def test_a_child_that_is_not_ready_to_merge_or_is_refused_fails_the_stage_naming_it(self):
        skipped = {**self._READY, "review": StageResult(stage=FlowStage.REVIEW, status=StageStatus.SKIPPED)}
        res, _ctx, _children = self._run_children(
            {"slug": "parent"}, self._ROW, child_results=skipped, plan_branch=self._ROW["plan_branch"]
        )
        assert res.error == (
            "Execute stage failed: sub-intent 1/1 'first' is not ready to merge into 'I-1-parent/P-2-agent-model/_': "
            "its Stage 4 did not reach consensus approval (status skipped)"
        )
        assert res.payload["children_progress"][0]["status"] == "failed"

        refused = MergeResult(False, reason="the PR base 'main' is main, master or the repository default branch")
        merge = _Recorder(return_value=refused)
        ctx = FlowContext(
            token_reduce=False,
            intent_data={"slug": "parent"},
            agent=AGENT,
            model=MODEL,
            plan_branch=self._ROW["plan_branch"],
        )
        with pytest.MonkeyPatch.context() as mp:
            name_children_without_origin(mp)
            mp.setattr("sandbox_executor.flow.stages.children._sync_and_retest_child", lambda *_a: UNSYNCED_GATE)
            mp.setattr("sandbox_executor.flow.stages.children.merge_child_pr", merge)
            mp.setattr(PipelineEngine, "run", lambda _self, *_a, **_k: self._READY)
            mp.setattr("sandbox_executor.flow.stages.children.save_checkpoint", lambda *_a, **_k: None)
            mp.setattr("sandbox_executor.flow.stages.children._fetch_refspecs_error", lambda *_a, **_k: None)
            mp.setattr("sandbox_executor.flow.stages.children.check_child_plan_base_ci", lambda *_a, **_k: None)
            mp.setattr("sandbox_executor.flow.stages.children.reconcile_with_origin", lambda *_a, **_k: [])
            res = flow_module._run_decomposed_plan(ctx, "2026-10-26T00:00:00Z", self._ROW, {"execution_id": "E-1"})
        # why: the stubbed child records no execution branch, so the expected head is empty and fails closed
        assert merge.calls == [((".", 7, "I-1-parent/P-2-agent-model/_", UNSYNCED_GATE.gh), {"expected_head": ""})]
        assert res.payload["children_progress"][0]["status"] == "review_done"
        assert res.status == StageStatus.FAILED
        assert res.error == (
            "Execute stage failed: sub-intent 1/1 'first' could not be merged into 'I-1-parent/P-2-agent-model/_' "
            "(PR #7): the PR base 'main' is main, master or the repository default branch"
        )

    @pytest.mark.parametrize("execute_failed_too", [False, True], ids=["plan-only", "plan-and-execute"])
    def test_failed_child_names_its_own_error_and_final_stage(self, execute_failed_too):
        failed = {
            "intent": StageResult(stage=FlowStage.INTENT, status=StageStatus.SUCCESS),
            "plan": StageResult(stage=FlowStage.PLAN, status=StageStatus.FAILED, error="Plan stage failed: no plan"),
        }
        if execute_failed_too:
            failed["execute"] = StageResult(
                stage=FlowStage.EXECUTE, status=StageStatus.FAILED, error="Execute stage failed: over budget"
            )
        res, _ctx, _children = self._run_children(
            {"slug": "parent"}, self._ROW, child_results=failed, intent_branch="I-1-parent/_"
        )

        assert res.error == (
            "Execute stage failed: sub-intent 1/1 'first' failed at stage 'plan': Plan stage failed: no plan"
        )
        (child,) = res.payload["children"]
        assert child["final_stage"] == ("execute" if execute_failed_too else "plan")
        assert child["status"] == "failed"

    @pytest.mark.parametrize("sub_intents", [5, "abc"], ids=["number", "string"])
    def test_decomposed_row_with_a_non_list_sub_intent_value_fails_stage(self, sub_intents):
        row = {"status": "decomposed", "plan_branch": "I-1-parent/P-2-agent-model/_", "sub_intents": sub_intents}
        res, _ctx, children = self._run_children({"slug": "parent"}, row, intent_branch="I-1-parent/_")

        assert res.status == StageStatus.FAILED
        assert "without any sub-intent list items" in (res.error or "")
        assert children == []

    def test_decomposed_summary_names_the_parent_intents_own_target_branch(self):
        res, _ctx, _children = self._run_children(
            {"slug": "parent", "goal": "Change the application", "target_branch": "release/1.x"},
            self._ROW,
            intent_branch="I-1-parent/_",
        )

        assert res.status == StageStatus.SUCCESS
        assert res.payload["parent_target_branch"] == "release/1.x"
        assert flow_module.format_decomposition_summary(res)[-1] == (
            "Combined PR: Stage 4 raises and reviews 'I-1-parent/P-2-agent-model/E-3-agent-model/_' (with "
            "'I-1-parent/P-2-agent-model/_' merged in) into 'release/1.x'."
        )

    def test_child_logs_reach_the_parent_and_progress_survives_when_a_child_pipeline_raises(self):
        ctx = FlowContext(
            token_reduce=False, intent_data={"slug": "parent"}, agent=AGENT, model=MODEL, intent_branch="I-1-parent/_"
        )

        def boom(engine: PipelineEngine) -> dict[str, StageResult]:
            engine.context.log("child progress before the crash")
            raise RuntimeError("child crashed")

        save = _Recorder()
        with pytest.MonkeyPatch.context() as mp:
            name_children_without_origin(mp)
            mp.setattr(PipelineEngine, "run", boom)
            mp.setattr("sandbox_executor.flow.stages.children._fetch_refspecs_error", lambda *_a, **_k: None)
            mp.setattr("sandbox_executor.flow.stages.children.check_child_plan_base_ci", lambda *_a, **_k: None)
            mp.setattr("sandbox_executor.flow.stages.children.reconcile_with_origin", lambda *_a, **_k: [])
            mp.setattr("sandbox_executor.flow.stages.children.save_checkpoint", save)
            res = flow_module._run_decomposed_plan(ctx, "2026-10-26T00:00:00Z", self._ROW, {"execution_id": "E-1"})

        assert any(
            line.startswith("[sub-intent first] ") and line.endswith("child progress before the crash")
            for line in ctx.logs
        )
        assert res.status == StageStatus.FAILED
        assert "raised RuntimeError: child crashed" in (res.error or "")
        assert [e["status"] for e in res.payload["children_progress"]] == ["in_progress"]
        assert res.payload["decomposed"] is True
        assert len(save.calls) >= 1

    def test_a_fresh_stage_3_reconciles_with_origin_so_a_child_with_a_merged_pr_is_not_dispatched(self):
        row = {**self._ROW, "sub_intents": [{"slug": "first", "goal": "One"}, {"slug": "second", "goal": "Two"}]}

        def origin_has_child_one(_repo: str, progress: list[dict[str, Any]], _plan: str) -> list[str]:
            progress[0].update(status="merged", execution_branch="I-1/E-1/_", pr_number=5, merge_commit="m0")
            return []

        reconcile = _Recorder(side_effect=origin_has_child_one)
        res, _ctx, children = self._run_children(
            {"slug": "parent"}, row, intent_branch="I-1-parent/_", reconcile=reconcile
        )

        assert len(reconcile.calls) == 1
        assert res.status == StageStatus.SUCCESS
        assert [c.intent_data["slug"] for c in children] == ["second"]
        assert [e["status"] for e in res.payload["children_progress"]] == ["merged", "merged"]

    def test_a_failing_checkpoint_save_in_the_exception_path_keeps_the_original_failure(self):
        def raise_origin_down(*_args, **_kwargs):
            raise RuntimeError("origin down")

        def raise_disk_full(*_args, **_kwargs):
            raise OSError("disk full")

        with pytest.MonkeyPatch.context() as mp:
            name_children_without_origin(mp)
            mp.setattr("sandbox_executor.flow.stages.children.reconcile_with_origin", raise_origin_down)
            mp.setattr("sandbox_executor.flow.stages.children.save_checkpoint", raise_disk_full)
            ctx = FlowContext(
                token_reduce=False,
                intent_data={"slug": "parent"},
                agent=AGENT,
                model=MODEL,
                intent_branch="I-1-parent/_",
            )
            res = flow_module._run_decomposed_plan(ctx, "2026-10-26T00:00:00Z", self._ROW, {"execution_id": "E-1"})

        assert res.status == StageStatus.FAILED
        assert "raised RuntimeError: origin down" in (res.error or "")
        assert "could not be saved either: OSError: disk full" in (res.error or "")
        assert [e["status"] for e in res.payload["children_progress"]] == ["pending"]

    @pytest.mark.parametrize("flag", ["dry_run", "skip_push"])
    def test_dry_run_and_skip_push_fail_at_the_first_child_and_start_no_later_one(self, flag):
        row = {**self._ROW, "sub_intents": [{"slug": "first", "goal": "One"}, {"slug": "second", "goal": "Two"}]}
        # why: without a real push there is no PR and no consensus approval, so Stage 4 records neither
        no_pr = {
            **self._READY,
            "review": StageResult(stage=FlowStage.REVIEW, status=StageStatus.SUCCESS, payload={}),
        }
        res, _ctx, children = self._run_children(
            {"slug": "parent"}, row, child_results=no_pr, intent_branch="I-1-parent/_", **{flag: True}
        )

        assert res.status == StageStatus.FAILED
        assert "sub-intent 1/2 'first' is not ready to merge" in (res.error or "")
        assert "its Stage 4 did not reach consensus approval" in (res.error or "")
        assert [c.intent_data["slug"] for c in children] == ["first"]
        assert getattr(children[0], flag) is True
        assert [e["status"] for e in res.payload["children_progress"]] == ["failed", "pending"]


def test_a_child_promoted_to_merged_on_resume_is_summarised_as_merged():
    entry = {"index": 1, "slug": "first", "intent_branch": "I-1-parent--first/_", "status": "review_done"}
    payload = {
        "decomposed": True,
        "plan_branch": "I-1-parent/P-2-agent-model/_",
        "children_progress": [entry],
        "children": [{"index": 1, "slug": "first", "status": "halted_for_human"}],
    }

    def promote(_repo: str, progress: list[dict[str, Any]], *_args: Any) -> list[str]:
        progress[0].update(status="merged", merge_commit="m9", pr_number=7)
        return []

    merge = _Recorder()
    stages = "sandbox_executor.flow.stages.children"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f"{stages}.reconcile_with_origin", promote)
        mp.setattr(
            f"{stages}.integrate_children",
            lambda _context, _start_time, payload: StageResult(
                stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload=payload
            ),
        )
        mp.setattr(f"{stages}.merge_child_pr", merge)
        res = resume_children(
            FlowContext(token_reduce=False, intent_data={"slug": "parent"}),
            StageResult(stage=FlowStage.EXECUTE, status=StageStatus.RUNNING, payload=payload),
        )

    assert merge.calls == []
    assert res.payload["children"] == [
        {"index": 1, "slug": "first", "status": "halted_for_human", "merged": True, "merge_commit": "m9"}
    ]


@pytest.mark.parametrize(("status", "keeps_the_note"), [("review_done", False), ("merged", True)])
def test_a_resume_installs_its_progress_without_the_test_outcome_of_the_earlier_halt(status, keeps_the_note):
    stale = {"names": ["tests/test_a.py::test_stale"], "omitted": 0}
    entry = {"index": 1, "slug": "first", "status": status, "intent_branch": "I-1-parent--first/_"}
    entry.update(failed_tests=stale, parent_sync_not_measured="not measured")
    payload = {"decomposed": True, "plan_branch": "P/_", "children_progress": [entry], "failed_tests": stale}
    context = FlowContext(token_reduce=False, intent_data={"slug": "parent"})
    seen: list[dict[str, Any]] = []
    stages = "sandbox_executor.flow.stages.children"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f"{stages}.run_children", lambda ctx, *_a, **_k: seen.append(ctx.stage_results["execute"].payload))
        resume_children(context, StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, payload=payload))

    assert "failed_tests" not in seen[0] and "failed_tests" not in seen[0]["children_progress"][0]
    assert ("parent_sync_not_measured" in seen[0]["children_progress"][0]) is keeps_the_note
    assert payload["failed_tests"] == entry["failed_tests"] == stale


@pytest.mark.parametrize("original", ["a-very-long-original-slug", None])
def test_child_intent_records_original_slug_only_when_shortened(original):
    context = FlowContext(token_reduce=False, intent_data={"slug": "parent"})
    entry = {"index": 1, "slug": "child", "intent_branch": "I-1-parent--1-child/_", "original_slug": original}
    payload = {"plan_branch": "I-1-parent/P-2-a-m/_", "sub_intents": [{"goal": "g"}]}

    child = _build_child_intent(context, payload, entry)

    assert child.get("original_slug") == original
    assert ("original_slug" in child) is (original is not None)


@pytest.mark.parametrize(
    ("child", "recorded"),
    [
        ("I-1-parent/P-2-a-m/P-3-CLA-CO5.5/_", {"slug": "child", "acceptance": "g"}),
        ("I-1-parent/P-2-a-m--1-child/_", None),
    ],
    ids=["new-form", "old-form"],
)
def test_only_a_child_named_as_a_plan_branch_records_the_sub_intent_it_serves(child, recorded):
    context = FlowContext(token_reduce=False, intent_data={"slug": "parent"})
    payload = {"plan_branch": "I-1-parent/P-2-a-m/_", "sub_intents": [{"goal": "g"}]}

    intent = _build_child_intent(context, payload, {"index": 1, "slug": "child", "intent_branch": child})

    assert intent["branch"] == child.removesuffix("/_")
    assert intent.get("sub_intent") == recorded


_READY_NO_PR = {
    "review": halted_review(7, "https://github.com/o/r/pull/7", status=StageStatus.APPROVED),
    "calibrate": StageResult(FlowStage.CALIBRATE, StageStatus.SUCCESS),
}


@pytest.mark.parametrize(
    ("results", "expected"),
    [
        ({}, "failed at stage 'none': no stage ran"),
        ({"plan": StageResult(FlowStage.PLAN, StageStatus.FAILED)}, "failed at stage 'plan': no stage ran"),
        (_READY_NO_PR, "is not ready to merge into 'P/_': its Stage 4 recorded no PR number"),
    ],
)
def test_child_run_error_edge_cases(results, expected):
    assert _child_run_error(results, {}, "P/_") == expected


def _two_child_payload(items: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "plan_branch": "I-1-parent/P-2-a-m/_",
        "sub_intents": items,
        "children_progress": [{"index": 1}, {"index": 2}],
    }


def test_decomposed_children_propagate_work_item_and_only_the_final_child_closes_it():
    parent = FlowContext(token_reduce=False, intent_data={"work_item": 815})
    entry = {"index": 1, "slug": "child", "intent_branch": "I-1-parent--1-child/_"}
    payload = _two_child_payload([{"goal": "first"}, {"goal": "second"}])

    first = _build_child_intent(parent, payload, entry)
    entry["index"] = 2
    final = _build_child_intent(parent, payload, entry)

    assert first["work_item"] == final["work_item"] == 815
    assert first["work_item_close"] is False
    assert final["work_item_close"] is True
    assert "Refs #815" in generate_semantic_pr_metadata(first)[1]
    assert "Closes #815" in generate_semantic_pr_metadata(final)[1]


def test_intents_without_work_item_have_no_issue_linkage_on_any_child():
    parent = FlowContext(token_reduce=False, intent_data={})
    entry = {"index": 1, "slug": "child", "intent_branch": "I-1-parent--1-child/_"}
    payload = _two_child_payload([{"goal": "only"}])

    child = _build_child_intent(parent, payload, entry)

    assert "work_item" not in child and "work_item_close" not in child
    assert "Linked Issue" not in generate_semantic_pr_metadata(child)[1]


def test_a_root_pr_with_work_item_closes_the_issue():
    body = generate_semantic_pr_metadata({"title": "T", "work_item": 815})[1]

    assert "Closes #815" in body
    assert "Refs" not in body


def _max_nesting(node: ast.AST, depth: int = 0) -> int:
    next_depth = depth + int(isinstance(node, (ast.If, ast.For, ast.While, ast.With, ast.Try, ast.Match)))
    return max((_max_nesting(child, next_depth) for child in ast.iter_child_nodes(node)), default=next_depth)


def test_children_module_stays_within_line_and_complexity_budgets():
    source = Path(inspect.getfile(_child_run_error)).read_text()
    # why: child work_item propagation lives in flow/stages/work_item_children.py; children.py may only delegate
    assert len(source.splitlines()) <= 348
    branches = (ast.If, ast.IfExp, ast.For, ast.While, ast.ExceptHandler, ast.comprehension)
    for fn in (n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef)):
        cc = 1 + sum(len(n.values) - 1 if isinstance(n, ast.BoolOp) else isinstance(n, branches) for n in ast.walk(fn))
        assert cc <= 15 and _max_nesting(fn) <= 4


@pytest.mark.parametrize(
    ("deciding_branch", "parent_intent_id", "parent_plan_id", "parent_execution_id"),
    [
        ("I-1-p/_", "I-1-p", None, None),
        ("I-1-p/P-2-a-m/_", "I-1-p", "P-2-a-m", None),
        ("I-1-p/P-2-a-m/E-3-a-m/_", "I-1-p", "P-2-a-m", "E-3-a-m"),
        ("I-1-p/P-2-a-m/P-3-a-m/_", "I-1-p/P-2-a-m/P-3-a-m", "P-3-a-m", None),
        ("I-1-p/P-2-a-m/P-3-a-m/E-4-a-m/_", "I-1-p/P-2-a-m/P-3-a-m", "P-3-a-m", "E-4-a-m"),
        ("I-1-p--1-c/P-2-a-m/_", "I-1-p--1-c", "P-2-a-m", None),
        ("I-1-p/P-2-a-m--1-c/P-5-a-m/_", "I-1-p/P-2-a-m--1-c", "P-5-a-m", None),
        ("I-1-p/P-2-a-m", "I-1-p", "P-2-a-m", None),
    ],
)
def test_a_child_records_the_lineage_of_its_deciding_branch(
    deciding_branch: str, parent_intent_id: str, parent_plan_id: str | None, parent_execution_id: str | None
) -> None:
    deciding_ref = f"{deciding_branch.removesuffix('/_')}/_"
    payload = {"plan_branch": deciding_branch, "sub_intents": [{"slug": "kid", "goal": "Add the kid"}]}
    entry = {"index": 1, "slug": "kid", "intent_branch": f"{deciding_branch.removesuffix('/_')}/P-9-a-m/_"}

    child = _build_child_intent(FlowContext(token_reduce=False, intent_data={"slug": "parent"}), payload, entry)

    assert child["parent_intent_id"] == parent_intent_id and not child["parent_intent_id"].endswith("/_")
    assert child["parent_intent_branch"] == f"{parent_intent_id}/_"
    assert child["deciding_branch"] == deciding_ref
    assert child["target_branch"] == deciding_branch
    assert child.get("parent_plan_id") == parent_plan_id and ("parent_plan_id" in child) == bool(parent_plan_id)
    assert child.get("parent_execution_id") == parent_execution_id
    assert ("parent_execution_id" in child) == bool(parent_execution_id)
    assert "intent_id" not in child and "intent_branch" not in child
