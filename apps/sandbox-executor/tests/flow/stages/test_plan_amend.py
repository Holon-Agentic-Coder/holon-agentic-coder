from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, StageResult, StageStatus, run_plan_stage
from sandbox_executor.flow.stages.plan_amend import (
    ADOPT_REVISION,
    AMENDMENT_IN_PLACE_KEY,
    REVISE_IN_PLACE,
    REVISE_PLAN_TOKEN,
    InPlaceAmendment,
    in_place_replan,
    recorded_in_place_amendment,
    revise_plan_args,
    snapshot_in_place_amendment,
)
from sandbox_executor.ledger import read_merged_rows, read_merged_rows_at_ref
from sandbox_executor.plan_paths import is_row_of_plan, recorded_plan_file

from tests.flow.helpers import FakeRoleAgents, _append_jsonl, _git, logged_messages
from tests.flow.stage_templates import StageStart

NO_PLAN_ERROR = "no planner agent produced plans/P-*.md"


def _without(args: list[str], token: str) -> list[str]:
    return [arg for arg in args if not arg.startswith(token)]


def _token_values(args: list[str], token: str) -> list[str]:
    return [arg.removeprefix(token) for arg in args if arg.startswith(token)]


def commit_plan_revision(work: Path, branch: str) -> int:
    ledger = work / "holon-knowledge/ledger/plans.jsonl"
    earlier = [row for row in read_merged_rows(str(ledger)) if is_row_of_plan(row, branch)]
    revision = len(earlier) + 1
    plan_file = work / recorded_plan_file(earlier[-1].get("plan_file"), branch)
    plan_file.write_text(f"{plan_file.read_text(encoding='utf-8')}\n<!-- revision {revision} -->\n", encoding="utf-8")
    _append_jsonl(ledger, {**earlier[-1], "ledger_revision": revision})
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", f"plan: revision {revision} of {branch}")
    return revision


@dataclass(eq=False)
class AmendingRoleAgents(FakeRoleAgents):
    planner_exit_code: int = 0
    revised_branches: list[str] = field(default_factory=list, init=False)

    def _plan(self, work: Path, args: list[str], kwargs: dict[str, Any]) -> int:
        revised = _token_values(args, REVISE_PLAN_TOKEN)
        if not revised:
            return super()._plan(work, _without(args, REVISE_PLAN_TOKEN), kwargs)
        self.revised_branches.append(revised[0])
        if self.planner_writes_plan:
            _git(work, "checkout", "-q", revised[0])
            commit_plan_revision(work, revised[0])
        return self.planner_exit_code


@dataclass
class AmendedFlow:
    host: Path
    origin: Path
    agents: AmendingRoleAgents
    context: FlowContext
    plan_branch: str

    def amend(self, *fields: str) -> InPlaceAmendment:
        snapshot = snapshot_in_place_amendment(self.context, list(fields) or ["goal"])
        assert snapshot is not None
        self.context.intent_data[AMENDMENT_IN_PLACE_KEY] = snapshot.as_metadata()
        return snapshot

    def plan(self) -> StageResult:
        return run_plan_stage(self.context)

    def dry_run_plan(self) -> StageResult:
        self.context.dry_run = True
        try:
            return run_plan_stage(self.context)
        finally:
            self.context.dry_run = False

    @property
    def intent_prefix(self) -> str:
        return str(self.context.intent_branch).removesuffix("/_")

    def tip(self, repo: Path, branch: str = "") -> str:
        return _git(repo, "rev-parse", f"refs/heads/{branch or self.plan_branch}")

    def heads(self, repo: Path) -> dict[str, str]:
        listed = _git(repo, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads/")
        return dict(line.split(" ", 1) for line in listed.splitlines() if line.startswith(self.intent_prefix))

    def plan_branches(self, repo: Path) -> set[str]:
        return {name for name in self.heads(repo) if "/P-" in name and "/E-" not in name}

    def revisions(self) -> list[int]:
        rows = read_merged_rows_at_ref(str(self.origin), f"refs/heads/{self.plan_branch}", "plans.jsonl")
        return [int(row.get("ledger_revision") or 1) for row in rows if is_row_of_plan(row, self.plan_branch)]

    def planner_dispatches(self) -> list[list[str]]:
        return [call["args"] for call in self.agents.calls if call["role"] == "planner"]

    def stage_2_log(self) -> str:
        return "\n".join(line for line in logged_messages(self.context) if line.startswith("Stage 2"))


def amended_flow_from(start: StageStart, root: Path) -> AmendedFlow:
    agents = AmendingRoleAgents(root, start.origin)
    start.ctx.dispatcher = agents
    return AmendedFlow(start.host, start.origin, agents, start.ctx, str(start.ctx.plan_branch))


@pytest.fixture
def planned(stage_start: Callable[..., StageStart], tmp_path: Path) -> AmendedFlow:
    return amended_flow_from(stage_start("plan"), tmp_path)


def test_plan_from_before_the_amendment_is_revised_on_its_own_branch(planned: AmendedFlow) -> None:
    earlier_tip = planned.tip(planned.origin)
    snapshot = planned.amend("goal")

    result = planned.plan()

    assert result.status == StageStatus.SUCCESS, result.error
    context = planned.context
    token = f"{REVISE_PLAN_TOKEN}{planned.plan_branch}"
    assert planned.planner_dispatches() == [[context.intent_branch, context.agent, context.model, token]]
    assert (snapshot.plan_revision, planned.revisions()) == (1, [1, 2])
    assert _git(planned.origin, "merge-base", earlier_tip, planned.tip(planned.origin)) == earlier_tip
    assert planned.tip(planned.host) == planned.tip(planned.origin) != earlier_tip
    assert planned.plan_branches(planned.origin) == planned.plan_branches(planned.host) == {planned.plan_branch}
    assert (context.plan_branch, result.payload["plan_branch"]) == (planned.plan_branch, planned.plan_branch)
    assert "predates the amendment and is revised in place as revision 2; no plan branch is created" in (
        planned.stage_2_log()
    )


def test_later_resume_adopts_the_revision_written_after_the_amendment(planned: AmendedFlow) -> None:
    planned.amend("acceptance_criteria")
    assert planned.plan().status == StageStatus.SUCCESS
    revised_tip = planned.tip(planned.origin)

    result = planned.plan()

    assert result.status == StageStatus.SUCCESS, result.error
    assert len(planned.planner_dispatches()) == 1
    assert (planned.tip(planned.origin), planned.revisions()) == (revised_tip, [1, 2])
    assert "revision 2 of the plan" in planned.stage_2_log()
    assert "(recorded at revision 1) and is adopted" in planned.stage_2_log()


def test_resume_after_a_failed_planner_dispatches_again_and_adopts_nothing(planned: AmendedFlow) -> None:
    earlier_tip = planned.tip(planned.origin)
    planned.amend("goal")
    planned.agents.planner_writes_plan, planned.agents.planner_exit_code = False, 1

    halted = planned.plan()

    assert halted.status == StageStatus.FAILED
    assert "planner agent exited with code 1" in str(halted.error)
    assert (planned.tip(planned.origin), planned.revisions()) == (earlier_tip, [1])

    planned.agents.planner_writes_plan, planned.agents.planner_exit_code = True, 0
    resumed = planned.plan()

    assert resumed.status == StageStatus.SUCCESS, resumed.error
    assert planned.agents.revised_branches == [planned.plan_branch, planned.plan_branch]
    assert planned.revisions() == [1, 2]
    assert planned.plan_branches(planned.origin) == {planned.plan_branch}


def test_unpublished_revision_written_after_the_amendment_is_published_and_adopted(planned: AmendedFlow) -> None:
    planned.amend("goal")
    _git(planned.host, "checkout", "-q", planned.plan_branch)
    commit_plan_revision(planned.host, planned.plan_branch)
    unpublished_tip = planned.tip(planned.host)
    assert planned.tip(planned.origin) != unpublished_tip

    result = planned.plan()

    assert result.status == StageStatus.SUCCESS, result.error
    assert planned.planner_dispatches() == []
    assert (planned.tip(planned.origin), planned.revisions()) == (unpublished_tip, [1, 2])
    assert "the unpublished revision 2 of the plan" in planned.stage_2_log()
    assert "is published and adopted; no plan branch is created" in planned.stage_2_log()


def test_planner_leaving_no_new_revision_fails_with_the_no_plan_error(planned: AmendedFlow) -> None:
    heads = planned.heads(planned.origin)
    planned.amend("goal")
    planned.agents.planner_writes_plan = False

    result = planned.plan()

    assert result.status == StageStatus.FAILED
    assert NO_PLAN_ERROR in str(result.error)
    assert planned.agents.revised_branches == [planned.plan_branch]
    assert planned.heads(planned.origin) == heads
    assert planned.plan_branches(planned.host) == {planned.plan_branch}


def test_plan_branch_gone_from_origin_after_the_decision_fails_the_stage(planned: AmendedFlow) -> None:
    planned.amend("goal")
    _git(planned.origin, "update-ref", "-d", f"refs/heads/{planned.plan_branch}")
    _git(planned.host, "config", "fetch.prune", "true")

    result = planned.plan()

    assert result.status == StageStatus.FAILED
    assert f"origin no longer holds the plan branch '{planned.plan_branch}' of the in-place amendment" in str(
        result.error
    )
    assert planned.planner_dispatches() == []
    assert planned.plan_branches(planned.origin) == set()


def test_without_recorded_amendment_the_existing_plan_is_adopted_as_before(planned: AmendedFlow) -> None:
    heads = planned.heads(planned.origin)

    result = planned.plan()

    assert result.status == StageStatus.SUCCESS, result.error
    assert planned.planner_dispatches() == []
    assert planned.heads(planned.origin) == heads
    assert "amendment in place" not in planned.stage_2_log()


def test_pending_replan_feedback_plans_on_a_new_branch_as_before(planned: AmendedFlow) -> None:
    planned.amend("goal")
    planned.context.intent_data["replan_feedback"] = "Split the first step"
    planned.agents.clock_offset = 60

    result = planned.plan()

    assert result.status == StageStatus.SUCCESS, result.error
    context = planned.context
    assert planned.planner_dispatches() == [[context.intent_branch, context.agent, context.model]]
    assert len(planned.plan_branches(planned.origin)) == 2
    assert context.plan_branch != planned.plan_branch
    assert planned.revisions() == [1]

    context.intent_data.pop("replan_feedback")
    assert in_place_replan(context, planned.intent_prefix) is None
    assert revise_plan_args(context, planned.intent_prefix) == []


def _forget_plan_branch(flow: AmendedFlow) -> None:
    flow.context.plan_branch = None


def _become_sub_intent(flow: AmendedFlow) -> None:
    flow.context.intent_data["parent_intent_id"] = "I-1-parent"


def _record_other_plan_branch(flow: AmendedFlow) -> None:
    other = f"{flow.intent_prefix}/P-1-CLA-X/_"
    flow.context.intent_data[AMENDMENT_IN_PLACE_KEY]["plan_branch"] = other
    flow.context.plan_branch = other


def _record_text_revision(flow: AmendedFlow) -> None:
    flow.context.intent_data[AMENDMENT_IN_PLACE_KEY]["plan_revision"] = "1"


def _drop_recorded_amendment(flow: AmendedFlow) -> None:
    del flow.context.intent_data[AMENDMENT_IN_PLACE_KEY]


@pytest.mark.parametrize(
    "unsettle",
    [
        _forget_plan_branch,
        _become_sub_intent,
        _record_other_plan_branch,
        _record_text_revision,
        _drop_recorded_amendment,
    ],
)
def test_in_place_replan_does_not_apply(planned: AmendedFlow, unsettle: Callable[[AmendedFlow], None]) -> None:
    planned.amend("goal")
    assert revise_plan_args(planned.context, planned.intent_prefix) == [f"{REVISE_PLAN_TOKEN}{planned.plan_branch}"]

    unsettle(planned)

    assert in_place_replan(planned.context, planned.intent_prefix) is None
    assert revise_plan_args(planned.context, planned.intent_prefix) == []


@pytest.mark.parametrize(
    "broken",
    [
        {"amended_fields": "goal"},
        {"plan_branch": ""},
        {"plan_branch": None},
        {"plan_revision": True},
        {"plan_revision": -1},
        {"plan_revision": 1.5},
        {"execution_branch": None},
        {"execution_summaries": "2"},
    ],
)
def test_malformed_recorded_amendment_reads_as_none(broken: dict[str, Any]) -> None:
    recorded = InPlaceAmendment(("goal",), "I-1-x/P-2-CLA-X/_", 2, "I-1-x/P-2-CLA-X/E-3-CLA-X/_", 1)
    metadata = recorded.as_metadata()

    assert recorded_in_place_amendment({AMENDMENT_IN_PLACE_KEY: metadata}) == recorded
    assert recorded_in_place_amendment({AMENDMENT_IN_PLACE_KEY: {**metadata, **broken}}) is None
    assert recorded_in_place_amendment({AMENDMENT_IN_PLACE_KEY: [metadata]}) is None
    assert recorded_in_place_amendment({}) is None


def test_dry_run_reports_the_decision_the_real_run_then_takes(planned: AmendedFlow) -> None:
    planned.amend("goal")
    origin_heads, host_heads = planned.heads(planned.origin), planned.heads(planned.host)

    revise = planned.dry_run_plan()

    assert revise.status == StageStatus.SUCCESS, revise.error
    assert revise.payload["plan_adoption"] == REVISE_IN_PLACE
    assert (revise.payload["plan_branch"], revise.payload["dry_run"]) == (planned.plan_branch, True)
    assert "predates the amendment and is revised in place as revision 2; no plan branch would be created" in (
        planned.stage_2_log()
    )
    assert (planned.heads(planned.origin), planned.heads(planned.host)) == (origin_heads, host_heads)
    assert (planned.planner_dispatches(), planned.revisions()) == ([], [1])

    assert planned.plan().status == StageStatus.SUCCESS
    assert planned.agents.revised_branches == [planned.plan_branch]
    origin_heads, host_heads = planned.heads(planned.origin), planned.heads(planned.host)

    adopt = planned.dry_run_plan()

    assert adopt.status == StageStatus.SUCCESS, adopt.error
    assert adopt.payload["plan_adoption"] == ADOPT_REVISION
    assert adopt.payload["plan_branch"] == planned.context.plan_branch == planned.plan_branch
    assert (planned.heads(planned.origin), planned.heads(planned.host)) == (origin_heads, host_heads)

    assert planned.plan().status == StageStatus.SUCCESS
    assert len(planned.planner_dispatches()) == 1
    assert planned.revisions() == [1, 2]


def test_dry_run_without_recorded_amendment_names_a_new_plan_branch(planned: AmendedFlow) -> None:
    result = planned.dry_run_plan()

    assert result.status == StageStatus.SUCCESS, result.error
    assert "plan_adoption" not in result.payload
    assert result.payload["plan_branch"] != planned.plan_branch
    assert result.payload["plan_branch"].startswith(f"{planned.intent_prefix}/P-")
