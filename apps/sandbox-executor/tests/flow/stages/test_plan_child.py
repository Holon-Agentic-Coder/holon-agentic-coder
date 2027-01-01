from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint.partial_resume import plan_lineage_refusal
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus, run_execute_stage, run_plan_stage
from sandbox_executor.flow.checkpoint import load_checkpoint, save_checkpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.child_progress import has_recorded_decomposition
from sandbox_executor.flow.stages import plan_child, plan_fast_path
from sandbox_executor.git import GitRepository
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.plan_paths import is_child_plan_branch, is_row_of_plan, plan_file_for_branch, split_plan_branch

from tests.flow.decomposition_fakes import (
    NestedRoleAgents,
    child_branch,
    commit_child_plan,
    publish_child,
    publish_intent_row,
)
from tests.flow.helpers import _dispatch_context, _git

PARENT = "I-1-root/P-2-CLA-CO5.5/_"
CHILD = child_branch(PARENT, 3)
OLD_CHILD = "I-1-root/P-2-CLA-CO5.5--1-parser/_"
SCOPE = ["src/app.py", "src/P_*.py"]
SCOPED_INTENT = {"slug": "parser", "goal": "The parser reads both forms", "scope": SCOPE, "target_branch": PARENT}
FAST_PATH_INTENT = {"scope": ["src/app.py"], "fast_plan": True}


class _ChildPlanner(NestedRoleAgents):
    exit_code = 0
    commits = True
    after_commit: Callable[[Path], None] | None = None

    def _plan_on_child_branch(self, work: Path, args: list[str]) -> int:
        if self.commits:
            super()._plan_on_child_branch(work, args)
        if self.after_commit is not None:
            self.after_commit(work)
        return self.exit_code


@dataclass
class _ChildFlow:
    host: Path
    origin: Path
    agents: _ChildPlanner
    context: FlowContext
    intent_commit: str

    def plan(self, feedback: str = "") -> StageResult:
        if feedback:
            self.context.intent_data["replan_feedback"] = feedback
        result = run_plan_stage(self.context)
        self.context.stage_results[FlowStage.PLAN.value] = result
        self.context.intent_data.pop("replan_feedback", None)
        return result

    @property
    def origin_tip(self) -> str:
        return _git(self.origin, "rev-parse", f"refs/heads/{CHILD}")

    def descends(self, ancestor: str, tip: str) -> bool:
        return _git(self.origin, "merge-base", ancestor, tip) == ancestor

    def plans_on_origin(self) -> set[str]:
        heads = _git(self.origin, "for-each-ref", "--format=%(refname:short)", "refs/heads/I-1-root").splitlines()
        return {head for head in heads if split_plan_branch(head)[1]}

    def revisions(self) -> list[int]:
        rows = read_merged_rows_at_ref(str(self.origin), f"refs/heads/{CHILD}", "plans.jsonl")
        return [int(row.get("ledger_revision") or 1) for row in rows if is_row_of_plan(row, CHILD)]

    def resumed(self) -> FlowContext:
        context = load_checkpoint(get_default_checkpoint_path(str(self.host), CHILD.removesuffix("/_"))).context
        context.dispatcher = self.agents
        return context


@pytest.fixture
def child_flow(request: pytest.FixtureRequest, flow_repos: tuple[Path, Path], tmp_path: Path) -> _ChildFlow:
    host, origin = flow_repos
    intent = dict(getattr(request, "param", {}))
    branch = intent.pop("branch", CHILD)
    _git(host, "push", "-q", "origin", f"origin/main:refs/heads/{PARENT}")
    acceptance = SCOPED_INTENT["goal"]
    fields = {**SCOPED_INTENT, "sub_intent": {"slug": "parser", "acceptance": acceptance}, **intent}
    intent_commit = publish_intent_row(host, branch, PARENT, **fields)
    agents = _ChildPlanner(tmp_path, origin, plans=[(2.0, "")])
    context = _dispatch_context(host, agents, intent_branch=branch)
    context.intent_data = {**context.intent_data, **fields}
    context.checkpoint_path = get_default_checkpoint_path(str(host), branch.removesuffix("/_"))
    return _ChildFlow(host, origin, agents, context, intent_commit)


def test_a_resume_from_stage_3_after_a_replan_dispatches_a_new_execution(child_flow):
    assert child_flow.plan().status == StageStatus.SUCCESS
    earlier = run_execute_stage(child_flow.context)
    assert earlier.status == StageStatus.SUCCESS, earlier.error

    assert child_flow.plan("Split the parser").status == StageStatus.SUCCESS
    save_checkpoint(child_flow.context, child_flow.context.checkpoint_path)
    resumed = child_flow.resumed()
    later = run_execute_stage(resumed, resume_partial=True)

    assert later.status == StageStatus.SUCCESS, later.error
    assert child_flow.agents.roles() == ["planner", "executor", "planner", "executor"]
    assert later.payload["execution_branch"] != earlier.payload["execution_branch"]
    assert resumed.amendment_superseded_execution == earlier.payload["execution_branch"]
    assert child_flow.descends(
        child_flow.origin_tip, _git(child_flow.origin, "rev-parse", later.payload["execution_branch"])
    )


def test_the_fence_is_in_the_checkpoint_before_the_replan_reaches_origin(child_flow, monkeypatch):
    child_flow.plan()
    earlier = run_execute_stage(child_flow.context).payload["execution_branch"]

    def stop(*_args: Any) -> str:
        raise KeyboardInterrupt

    with monkeypatch.context() as stopped:
        stopped.setattr(plan_child, "push_commit", stop)
        with pytest.raises(KeyboardInterrupt):
            child_flow.plan("Split the parser")

    assert child_flow.revisions() == [1]
    assert child_flow.resumed().amendment_superseded_execution == earlier


def test_a_child_resumed_through_its_parent_keeps_the_fence(child_flow):
    superseded = f"{CHILD.removesuffix('/_')}/E-9-CLA-CO5.5/_"
    child_flow.context.amendment_superseded_execution = superseded
    save_checkpoint(child_flow.context, child_flow.context.checkpoint_path)
    fresh = _dispatch_context(child_flow.host, child_flow.agents, intent_branch=CHILD)

    plan_child._carry_superseded_execution(fresh, CHILD)

    assert fresh.amendment_superseded_execution == superseded


def test_partial_work_on_an_earlier_revision_is_refused(child_flow):
    child_flow.plan()
    partial = _git(child_flow.origin, "rev-parse", run_execute_stage(child_flow.context).payload["execution_branch"])
    repository = GitRepository(str(child_flow.host))
    assert (
        plan_lineage_refusal(repository, child_flow.origin_tip, partial, _git(child_flow.origin, "rev-parse", PARENT))
        is None
    )

    child_flow.plan("Split the parser")

    refusal = plan_lineage_refusal(
        repository, child_flow.origin_tip, partial, _git(child_flow.origin, "rev-parse", PARENT)
    )
    assert refusal is not None and "changed more than its ledgers" in refusal


def test_a_replan_amends_the_child_branch_and_creates_no_sibling(child_flow):
    child_flow.plan()
    first_tip = child_flow.origin_tip

    replanned = child_flow.plan("Split the parser")

    assert replanned.status == StageStatus.SUCCESS, replanned.error
    assert child_flow.context.plan_branch == CHILD
    assert child_flow.plans_on_origin() == {PARENT, CHILD}
    assert child_flow.revisions() == [1, 2]
    assert child_flow.origin_tip != first_tip
    assert child_flow.descends(first_tip, child_flow.origin_tip)
    assert child_flow.descends(child_flow.intent_commit, child_flow.origin_tip)


def test_a_replan_drops_the_decomposition_recorded_for_the_earlier_revision(child_flow):
    child_flow.plan()
    decomposed = {"decomposed": True, "plan_branch": CHILD, "children_progress": [{"index": 1, "status": "pending"}]}
    recorded = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, payload=decomposed)
    assert has_recorded_decomposition(recorded, CHILD)
    child_flow.context.stage_results[FlowStage.EXECUTE.value] = recorded

    child_flow.plan("Split the parser")

    assert FlowStage.EXECUTE.value not in child_flow.context.stage_results
    assert FlowStage.EXECUTE.value not in child_flow.resumed().stage_results


def test_the_first_plan_is_published_on_the_child_branch(child_flow):
    result = child_flow.plan()

    assert result.status == StageStatus.SUCCESS, result.error
    assert result.payload["plan_branch"] == child_flow.context.plan_branch == CHILD
    assert result.payload["plan_file"] == plan_file_for_branch(CHILD)
    assert child_flow.plans_on_origin() == {PARENT, CHILD}
    assert child_flow.descends(child_flow.intent_commit, child_flow.origin_tip)
    rows = read_merged_rows_at_ref(str(child_flow.origin), f"refs/heads/{CHILD}", "plans.jsonl")
    assert [row["intent_branch"] for row in rows] == [PARENT]


def test_a_plan_below_the_child_is_neither_adopted_nor_published(child_flow):
    host = child_flow.host
    published = child_branch(CHILD, 4)
    publish_child(host, published, CHILD, "lexer", "The lexer reads tokens")
    _git(host, "checkout", "-q", published)
    commit_child_plan(host, published, entropy=2.0)
    _git(host, "push", "-q", "origin", published)
    grandchild_tip = _git(child_flow.origin, "rev-parse", published)
    _git(host, "checkout", "-q", "-b", child_branch(CHILD, 5), f"origin/{CHILD}")
    commit_child_plan(host, child_branch(CHILD, 5), entropy=2.0)
    _git(host, "checkout", "-q", "main")

    result = child_flow.plan()

    assert result.status == StageStatus.SUCCESS, result.error
    assert child_flow.agents.roles() == ["planner"]
    assert child_flow.context.plan_branch == CHILD
    assert child_flow.plans_on_origin() == {PARENT, CHILD, published}
    assert _git(child_flow.origin, "rev-parse", published) == grandchild_tip


def _commit_locally(child_flow: _ChildFlow, base: str) -> str:
    _git(child_flow.host, "checkout", "-q", "-B", CHILD, base)
    return commit_child_plan(child_flow.host, CHILD, entropy=2.0)


def test_a_published_plan_is_adopted_without_a_planner(child_flow):
    child_flow.plan()
    tip = child_flow.origin_tip

    resumed = run_plan_stage(child_flow.context)

    assert resumed.status == StageStatus.SUCCESS, resumed.error
    assert child_flow.agents.roles() == ["planner"]
    assert child_flow.origin_tip == tip


@pytest.mark.parametrize("published_first", [False, True], ids=["first-plan", "replan"])
def test_an_unpublished_newer_plan_is_published_and_adopted(child_flow, published_first):
    if published_first:
        child_flow.plan()
    dispatched = child_flow.agents.roles()
    unpublished = _commit_locally(child_flow, f"origin/{CHILD}")

    result = child_flow.plan()

    assert result.status == StageStatus.SUCCESS, result.error
    assert child_flow.agents.roles() == dispatched
    assert child_flow.origin_tip == unpublished


def test_a_diverged_unpublished_plan_is_refused(child_flow):
    unpublished = _commit_locally(child_flow, f"origin/{CHILD}")
    _git(child_flow.host, "checkout", "-q", "--detach", f"origin/{CHILD}")
    _git(child_flow.host, "commit", "-q", "--allow-empty", "-m", "ledger: recorded elsewhere")
    _git(child_flow.host, "push", "-q", "origin", f"HEAD:refs/heads/{CHILD}")
    tip = child_flow.origin_tip

    result = child_flow.plan()

    assert result.status == StageStatus.FAILED
    assert "has diverged from origin" in str(result.error)
    assert child_flow.agents.roles() == []
    assert child_flow.origin_tip == tip
    assert _git(child_flow.host, "rev-parse", CHILD) == unpublished


@pytest.mark.parametrize("feedback", ["", "Split the parser"], ids=["first-plan", "replan"])
def test_a_planner_that_adds_nothing_fails_the_stage(child_flow, feedback):
    if feedback:
        child_flow.plan()
    tip = child_flow.origin_tip
    child_flow.agents.commits = False

    result = child_flow.plan(feedback)

    assert result.status == StageStatus.FAILED
    assert "no planner agent produced" in str(result.error)
    assert child_flow.origin_tip == tip


def test_commits_of_a_failed_planner_stay_off_the_child_branch_on_origin(child_flow):
    child_flow.plan()
    tip = child_flow.origin_tip
    child_flow.agents.exit_code = 1

    result = child_flow.plan("Split the parser")

    assert result.status == StageStatus.FAILED
    assert "planner agent exited with code 1" in str(result.error)
    assert child_flow.origin_tip == tip


def test_a_plan_file_removed_by_a_killed_replan_is_restored(child_flow):
    child_flow.plan()
    plan_file = child_flow.host / plan_file_for_branch(CHILD)
    planned = plan_file.read_text(encoding="utf-8")
    plan_file.unlink()

    result = child_flow.plan()

    assert result.status == StageStatus.SUCCESS, result.error
    assert plan_file.read_text(encoding="utf-8") == planned
    assert _git(child_flow.host, "status", "--porcelain") == ""


def test_a_dry_run_reports_the_child_branch(child_flow):
    child_flow.context.dry_run = True

    result = child_flow.plan()

    assert result.payload["plan_branch"] == CHILD
    assert child_flow.agents.roles() == []


@pytest.mark.parametrize("child_flow", [FAST_PATH_INTENT], ids=["fast-path"], indirect=True)
def test_the_fast_path_commits_on_top_of_the_intent_commit(child_flow):
    result = child_flow.plan()

    assert result.status == StageStatus.SUCCESS, result.error
    assert child_flow.agents.roles() == []
    assert child_flow.context.plan_branch == CHILD
    assert _git(child_flow.origin, "rev-parse", f"refs/heads/{CHILD}^") == child_flow.intent_commit
    rows = read_merged_rows_at_ref(str(child_flow.origin), f"refs/heads/{CHILD}", "plans.jsonl")
    assert [(row["intent_branch"], row["plan_file"]) for row in rows] == [(PARENT, plan_file_for_branch(CHILD))]


@pytest.mark.parametrize("child_flow", [FAST_PATH_INTENT], ids=["fast-path"], indirect=True)
def test_a_failed_fast_path_leaves_the_child_branch_at_its_intent_commit(child_flow, monkeypatch):
    child_flow.agents.commits = False
    monkeypatch.setattr(plan_fast_path, "remote_error", lambda *_args: "the push was refused")

    result = child_flow.plan()

    assert result.status == StageStatus.FAILED
    assert any("fast path declined" in line and "the push was refused" in line for line in child_flow.context.logs)
    assert _git(child_flow.host, "rev-parse", CHILD) == child_flow.origin_tip == child_flow.intent_commit
    assert _git(child_flow.host, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _git(child_flow.host, "status", "--porcelain") == ""


@pytest.mark.parametrize("child_flow", [{"branch": OLD_CHILD}], ids=["old-form"], indirect=True)
def test_an_old_form_child_still_gets_a_plan_branch_below_it(child_flow):
    result = child_flow.plan()

    assert result.status == StageStatus.SUCCESS, result.error
    plan_branch = str(child_flow.context.plan_branch)
    assert split_plan_branch(plan_branch)[0] == OLD_CHILD.removesuffix("/_")
    assert not is_child_plan_branch(plan_branch)
    assert _git(child_flow.origin, "rev-parse", OLD_CHILD) == child_flow.intent_commit


def _commit_code_on_child(host: Path, path: str, content: str) -> None:
    target = host / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(host, "add", "--", path)
    _git(host, "commit", "-q", "-m", f"code: {path}")


def test_adopting_an_unpublished_plan_with_forged_code_is_refused(child_flow):
    child_flow.plan()
    origin_before = child_flow.origin_tip
    _git(child_flow.host, "checkout", "-q", "-B", CHILD, f"origin/{CHILD}")
    _commit_code_on_child(child_flow.host, "src/forged.py", "forged\n")
    commit_child_plan(child_flow.host, CHILD, entropy=2.0)

    result = child_flow.plan()

    assert result.status == StageStatus.FAILED
    assert "src/forged.py" in str(result.error)
    assert child_flow.origin_tip == origin_before
    assert any("src/forged.py" in line for line in child_flow.context.logs)


def test_publishing_after_planning_refuses_unpublished_code(child_flow):
    origin_before = child_flow.origin_tip
    child_flow.agents.after_commit = lambda work: _commit_code_on_child(work, "src/sneaked.py", "sneaked\n")

    result = child_flow.plan()

    assert result.status == StageStatus.FAILED
    assert "src/sneaked.py" in str(result.error)
    assert child_flow.origin_tip == origin_before
    assert any("src/sneaked.py" in line for line in child_flow.context.logs)


def test_publishing_after_amendment_refuses_unpublished_code(child_flow):
    child_flow.plan()
    origin_before = child_flow.origin_tip
    _git(child_flow.host, "checkout", "-q", "-B", CHILD, f"origin/{CHILD}")
    _commit_code_on_child(child_flow.host, "src/amended_code.py", "amended\n")
    commit_child_plan(child_flow.host, CHILD, entropy=2.0)

    continued = f"{CHILD.removesuffix('/_')}/E-9-CLA-CO5.5/_"
    error = plan_child._publish_child_plan(child_flow.context, CHILD, continued=continued)

    assert error is not None and "src/amended_code.py" in error
    assert child_flow.origin_tip == origin_before
    assert any("src/amended_code.py" in line for line in child_flow.context.logs)


def test_unpublished_plan_notes_and_ledger_rows_publish_normally(child_flow):
    child_flow.plan()
    _git(child_flow.host, "checkout", "-q", "-B", CHILD, f"origin/{CHILD}")
    _commit_code_on_child(child_flow.host, "executions/E-9-CLA-CO5.5.md", "# Notes\n")
    _commit_code_on_child(child_flow.host, "holon-knowledge/ledger/executions.jsonl", "{}\n")
    tip = commit_child_plan(child_flow.host, CHILD, entropy=2.0)

    result = child_flow.plan()

    assert result.status == StageStatus.SUCCESS, result.error
    assert child_flow.origin_tip == tip
