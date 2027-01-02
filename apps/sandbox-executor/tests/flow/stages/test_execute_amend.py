from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.cli import main
from sandbox_executor.decomposition_rule import DECISION_DECOMPOSED, DecompositionDecision
from sandbox_executor.flow import FlowStage, StageResult, StageStatus, run_execute_stage, run_plan_stage
from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.host_remote import HostRemoteError
from sandbox_executor.flow.review.approval_gates import DiffGate, PipelineGate, record_diff_gate, record_pipeline_gate
from sandbox_executor.flow.stages.execute import ExecuteStage
from sandbox_executor.flow.stages.execute_amend import CONTINUE_EXECUTION_TOKEN, in_place_execution
from sandbox_executor.flow.stages.plan_amend import AMENDMENT_IN_PLACE_KEY, execution_summary_rows
from sandbox_executor.flow.target_probe import merge_tree_conflicts
from sandbox_executor.git import run_git
from sandbox_executor.ref_names import execution_id_of

from tests.cli import test_flow_amend_in_place as in_place
from tests.cli.test_flow_amend_in_place import InPlaceRepos, repos
from tests.flow.decomposition_fakes import AGENT, MODEL
from tests.flow.helpers import _append_jsonl, _git, guarded_flow_run
from tests.flow.stage_templates import StageStart
from tests.flow.stages.test_execute import SUB_INTENT
from tests.flow.stages.test_plan_amend import LATER_SECOND, LEDGER_DIR, AmendedFlow, amended_flow_from
from tests.test_resolver_prompt_delivery import RECORDER_SOURCE, stubbed_credentials

__all__ = ["repos", "stubbed_credentials"]

EXECUTE_AMEND = "sandbox_executor.flow.stages.execute_amend"
EXECUTE_AMEND_UNCHANGED = "sandbox_executor.flow.stages.execute_amend_unchanged"
NO_NEW_ROW_ERROR = "recorded no new executions.jsonl summary row"


@pytest.fixture
def executed(stage_start: Callable[..., StageStart], tmp_path: Path) -> AmendedFlow:
    flow = amended_flow_from(stage_start("execute"), tmp_path)
    assert flow.execution_branches(flow.origin) == {flow.context.execution_branch}
    return flow


def _execution_branch(flow: AmendedFlow) -> str:
    recorded = flow.context.intent_data[AMENDMENT_IN_PLACE_KEY]["execution_branch"]
    assert recorded
    return str(recorded)


def _amended_and_replanned(flow: AmendedFlow, *fields: str) -> str:
    flow.amend(*fields)
    replanned = run_plan_stage(flow.context)
    assert replanned.status == StageStatus.SUCCESS, replanned.error
    return _execution_branch(flow)


def _continue_token(branch: str) -> str:
    return f"{CONTINUE_EXECUTION_TOKEN}{branch}"


def _all_heads(flow: AmendedFlow) -> tuple[dict[str, str], dict[str, str]]:
    return flow.heads(flow.origin), flow.heads(flow.host)


def _push_foreign_commit(flow: AmendedFlow, branch: str, ledger: str, row: dict[str, Any], tag: str = "foreign") -> str:
    clone = flow.host.parent / tag
    _git(flow.host.parent, "clone", "-q", "--branch", branch, str(flow.origin), str(clone))
    _append_jsonl(clone / LEDGER_DIR / ledger, row)
    _git(clone, "add", "-A")
    _git(clone, "commit", "-q", "-m", f"foreign commit on {branch}")
    _git(clone, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    return _git(clone, "rev-parse", "HEAD")


def test_continued_run_dispatches_with_the_token_and_fast_forwards_the_branch(executed: AmendedFlow) -> None:
    branch = _amended_and_replanned(executed, "acceptance_criteria")
    earlier_tip = _git(executed.origin, "rev-parse", branch)

    result = run_execute_stage(executed.context)

    assert result.status == StageStatus.SUCCESS, result.error
    context = executed.context
    assert executed.executor_dispatches() == [
        [context.plan_branch, context.agent, context.model, _continue_token(branch)]
    ]
    assert executed.execution_branches(executed.origin) == executed.execution_branches(executed.host) == {branch}
    new_tip = _git(executed.origin, "rev-parse", branch)
    assert new_tip != earlier_tip
    assert _git(executed.origin, "merge-base", earlier_tip, new_tip) == earlier_tip
    assert _git(executed.host, "rev-parse", branch) == new_tip
    assert (context.execution_branch, result.payload["execution_branch"]) == (branch, branch)
    assert result.payload["head_sha"] == new_tip
    assert f"execution continues on the existing branch '{branch}'" in executed.stage_3_log
    assert "no execution branch is created" in executed.stage_3_log


def test_second_summary_row_of_the_same_execution_is_taken_as_the_amended_run(executed: AmendedFlow) -> None:
    branch = _amended_and_replanned(executed, "goal")
    stage = ExecuteStage(executed.context)

    result = stage._run_steps()

    assert result.status == StageStatus.SUCCESS, result.error
    summaries = execution_summary_rows(str(executed.origin), branch, "refs/heads/")
    assert [row["ledger_revision"] for row in summaries] == [1, 1]
    assert len({row["execution_id"] for row in summaries}) == 1
    assert stage.state.summary_row == summaries[-1]
    assert result.payload["execution_id"] == summaries[-1]["execution_id"]


def test_amended_run_outranks_a_host_row_of_a_higher_revision_from_the_earlier_run(executed: AmendedFlow) -> None:
    branch = str(executed.context.execution_branch)
    first_run = execution_summary_rows(str(executed.origin), branch, "refs/heads/")[-1]
    _push_foreign_commit(executed, branch, "executions.jsonl", {**first_run, "status": "failure", "ledger_revision": 2})
    assert _amended_and_replanned(executed, "goal") == branch
    stage = ExecuteStage(executed.context)

    result = stage._run_steps()

    assert result.status == StageStatus.SUCCESS, result.error
    summaries = execution_summary_rows(str(executed.origin), branch, "refs/heads/")
    assert [(row["ledger_revision"], row["status"]) for row in summaries] == [
        (1, "success"),
        (2, "failure"),
        (1, "success"),
        (3, "success"),
    ]
    assert stage.state.summary_row == summaries[-1]
    assert _git(executed.host, "rev-parse", branch) == _git(executed.origin, "rev-parse", branch)
    assert "is recorded again as ledger revision 3" in executed.stage_3_log
    heads = _all_heads(executed)

    resumed = run_execute_stage(executed.context)

    assert resumed.status == StageStatus.SUCCESS, resumed.error
    assert len(executed.executor_dispatches()) == 1
    assert _all_heads(executed) == heads


def test_run_that_records_no_new_summary_row_fails_and_is_not_pushed(executed: AmendedFlow) -> None:
    branch = _amended_and_replanned(executed, "acceptance_criteria")
    earlier_tip = _git(executed.origin, "rev-parse", branch)
    executed.agents.executor_records_run = False

    result = run_execute_stage(executed.context)

    assert result.status == StageStatus.FAILED
    assert NO_NEW_ROW_ERROR in str(result.error) and branch in str(result.error)
    assert executed.context.stage_results["execute"].status == StageStatus.FAILED
    assert _git(executed.origin, "rev-parse", branch) == earlier_tip
    assert len(execution_summary_rows(str(executed.origin), branch, "refs/heads/")) == 1
    assert "carry no new ledger row; kept local and not pushed" in executed.stage_3_log


@pytest.mark.parametrize("resume_partial", [False, True])
def test_later_resume_adopts_the_completed_amended_run(executed: AmendedFlow, resume_partial: bool) -> None:
    branch = _amended_and_replanned(executed, "acceptance_criteria")
    assert run_execute_stage(executed.context).status == StageStatus.SUCCESS
    heads = _all_heads(executed)

    result = run_execute_stage(executed.context, resume_partial)

    assert result.status == StageStatus.SUCCESS, result.error
    assert len(executed.executor_dispatches()) == 1
    assert _all_heads(executed) == heads
    assert result.payload["execution_branch"] == branch
    assert f"the completed amended run on '{branch}'" in executed.stage_3_log
    assert "is adopted and no executor is dispatched" in executed.stage_3_log


def test_resume_after_a_failed_amended_run_continues_on_the_same_branch(executed: AmendedFlow) -> None:
    branch = _amended_and_replanned(executed, "goal")
    executed.agents.amended_run_status = "failure"

    failed = run_execute_stage(executed.context)

    assert failed.status == StageStatus.FAILED
    assert [row["status"] for row in execution_summary_rows(str(executed.origin), branch, "refs/heads/")] == [
        "success",
        "failure",
    ]

    executed.agents.amended_run_status = "success"
    resumed = run_execute_stage(executed.context, True)

    assert resumed.status == StageStatus.SUCCESS, resumed.error
    assert [args[-1] for args in executed.executor_dispatches()] == [_continue_token(branch)] * 2
    assert [row["status"] for row in execution_summary_rows(str(executed.origin), branch, "refs/heads/")] == [
        "success",
        "failure",
        "success",
    ]
    assert executed.execution_branches(executed.origin) == {branch}


def test_amended_run_that_changes_nothing_is_an_empty_diff_whatever_the_earlier_run_changed(
    executed: AmendedFlow,
) -> None:
    branch = _amended_and_replanned(executed, "goal")
    kept_head = _git(executed.origin, "rev-parse", branch)
    record_diff_gate(executed.context, DiffGate(approved=True, reviewed_head=kept_head))
    executed.agents.executor_mode = "empty"

    result = run_execute_stage(executed.context)

    assert result.status == StageStatus.FAILED
    assert result.payload["failure_reason"] == "empty_diff"
    assert f"the amended run changed nothing on '{branch}'" in executed.stage_3_log
    statuses = [row["status"] for row in execution_summary_rows(str(executed.origin), branch, "refs/heads/")]
    assert sorted(statuses) == ["failed", "success", "success"]

    executed.agents.executor_mode = "change"
    resumed = run_execute_stage(executed.context, True)

    assert resumed.status == StageStatus.SUCCESS, resumed.error
    assert [args[-1] for args in executed.executor_dispatches()] == [_continue_token(branch)] * 2


def test_unchanged_amended_run_proceeds_when_kept_head_is_unverified_and_unreviewed(
    executed: AmendedFlow,
) -> None:
    branch = _amended_and_replanned(executed, "goal")
    executed.agents.executor_mode = "empty"

    result = run_execute_stage(executed.context)

    assert result.status == StageStatus.SUCCESS, result.error
    assert result.payload["execution_branch"] == branch
    assert result.payload["changed_files"] > 0
    assert "proceeding to verification and review" in executed.stage_3_log
    statuses = [row["status"] for row in execution_summary_rows(str(executed.origin), branch, "refs/heads/")]
    assert statuses == ["success", "success"]


def _refuse_push(_repo_dir: str, _source: str, branch: str, remote: str, _log: object) -> None:
    raise HostRemoteError("push", branch, remote, "remote: permission denied")


@pytest.mark.parametrize("resume_partial", [False, True])
def test_completed_run_whose_push_was_refused_is_pushed_and_adopted_by_a_resume(
    executed: AmendedFlow, monkeypatch: pytest.MonkeyPatch, resume_partial: bool
) -> None:
    branch = _amended_and_replanned(executed, "goal")
    earlier_tip = _git(executed.origin, "rev-parse", branch)

    with monkeypatch.context() as refusing:
        refusing.setattr(f"{EXECUTE_AMEND}.push_commit", _refuse_push)
        refused = run_execute_stage(executed.context)

    assert refused.status == StageStatus.FAILED
    kept_tip = _git(executed.host, "rev-parse", branch)
    error = str(refused.error)
    assert f"host push of '{branch}'" in error
    assert f"were kept on refs/heads/{branch} ({kept_tip[:12]})" in error
    assert f"git push origin refs/heads/{branch}:refs/heads/{branch}" in error
    assert "A resume of the flow pushes that branch again" in error
    assert "No new local execution branch" not in error
    assert refused.payload["recovery_refs"] == [f"refs/heads/{branch}"]
    assert (_git(executed.origin, "rev-parse", branch), kept_tip != earlier_tip) == (earlier_tip, True)
    assert executed.dry_run(run_execute_stage).payload["execution_adoption"] == "publish"
    assert _git(executed.origin, "rev-parse", branch) == earlier_tip

    resumed = run_execute_stage(executed.context, resume_partial)

    assert resumed.status == StageStatus.SUCCESS, resumed.error
    assert len(executed.executor_dispatches()) == 1
    assert _git(executed.origin, "rev-parse", branch) == _git(executed.host, "rev-parse", branch) == kept_tip
    assert (resumed.payload["execution_branch"], resumed.payload["head_sha"]) == (branch, kept_tip)
    assert f"the completed amended run kept on the local branch '{branch}'" in executed.stage_3_log
    assert "is pushed and adopted and no executor is dispatched" in executed.stage_3_log


def test_revised_plan_that_conflicts_fails_before_dispatch_and_changes_no_branch(executed: AmendedFlow) -> None:
    executed.agents.plan_revision_files = {"src/app.py": "print('planned differently')\n"}
    branch = _amended_and_replanned(executed, "goal")
    heads = _all_heads(executed)

    result = run_execute_stage(executed.context)

    assert result.status == StageStatus.FAILED
    error = str(result.error)
    assert f"does not merge into the existing execution branch '{branch}'" in error
    assert "conflicting path(s): src/app.py." in error
    assert result.payload["dispatched"] is False
    assert executed.executor_dispatches() == []
    assert _all_heads(executed) == heads


def test_conflict_only_in_ledger_files_does_not_stop_the_continuation(executed: AmendedFlow) -> None:
    branch = str(executed.context.execution_branch)
    intents = (executed.host / LEDGER_DIR / "intents.jsonl").read_text(encoding="utf-8")
    earlier_intent = json.loads(intents.splitlines()[-1])
    _push_foreign_commit(executed, branch, "intents.jsonl", {**earlier_intent, "status": "in_progress"})
    amended_intent = json.dumps({**earlier_intent, "goal": "Change the application twice"})
    executed.agents.plan_revision_files = {f"{LEDGER_DIR}/intents.jsonl": f"{intents}{amended_intent}\n"}
    assert _amended_and_replanned(executed, "goal") == branch
    conflicted = merge_tree_conflicts(str(executed.host), f"origin/{branch}", f"origin/{executed.plan_branch}")
    assert conflicted == (f"{LEDGER_DIR}/intents.jsonl",)

    result = run_execute_stage(executed.context)

    assert result.status == StageStatus.SUCCESS, result.error
    assert executed.agents.continued_branches == [branch]
    assert len(execution_summary_rows(str(executed.origin), branch, "refs/heads/")) == 2


def test_revised_plan_with_a_sub_intent_list_fails_before_dispatch(executed: AmendedFlow) -> None:
    split = DecompositionDecision(DECISION_DECOMPOSED, sub_intents=[SUB_INTENT])
    executed.agents.plan_revision_fields = split.to_plan_fields()
    branch = _amended_and_replanned(executed, "goal")
    heads = _all_heads(executed)

    result = run_execute_stage(executed.context)

    assert result.status == StageStatus.FAILED
    assert "carries a sub-intent list" in str(result.error) and f"'{branch}'" in str(result.error)
    assert result.payload["dispatched"] is False
    assert executed.executor_dispatches() == []
    assert _all_heads(executed) == heads


def test_branch_advanced_on_origin_during_the_run_is_never_overwritten(executed: AmendedFlow) -> None:
    branch = _amended_and_replanned(executed, "acceptance_criteria")
    foreign_tips: list[str] = []

    def advance_origin(role: str, _args: list[str]) -> None:
        if role == "executor":
            foreign_tips.append(_push_foreign_commit(executed, branch, "intents.jsonl", {"intent_id": "I-9-other"}))

    executed.agents.during_dispatch = advance_origin

    result = run_execute_stage(executed.context)

    assert result.status == StageStatus.FAILED
    assert f"host push of '{branch}'" in str(result.error)
    assert f"first merge refs/remotes/origin/{branch} into it" in str(result.error)
    assert [_git(executed.origin, "rev-parse", branch)] == foreign_tips
    assert len(execution_summary_rows(str(executed.origin), branch, "refs/heads/")) == 1
    executed.agents.during_dispatch = None
    heads = _all_heads(executed)

    diverged = run_execute_stage(executed.context, True)

    assert diverged.status == StageStatus.FAILED
    assert "each hold commits the other lacks" in str(diverged.error)
    assert f"Merge refs/remotes/origin/{branch} into refs/heads/{branch}" in str(diverged.error)
    assert (diverged.payload["dispatched"], len(executed.executor_dispatches())) == (False, 1)
    assert _all_heads(executed) == heads

    _git(executed.host, "checkout", "-q", branch)
    _git(executed.host, "merge", "-q", "--no-edit", f"refs/remotes/origin/{branch}")
    merged = run_execute_stage(executed.context, True)

    assert merged.status == StageStatus.SUCCESS, merged.error
    assert len(executed.executor_dispatches()) == 1
    assert _git(executed.origin, "rev-parse", branch) == _git(executed.host, "rev-parse", branch)
    assert _git(executed.origin, "merge-base", foreign_tips[0], branch) == foreign_tips[0]
    assert len(execution_summary_rows(str(executed.origin), branch, "refs/heads/")) == 2


def test_amendment_without_an_execution_branch_executes_on_a_new_branch(
    stage_start: Callable[..., StageStart], tmp_path: Path
) -> None:
    planned = amended_flow_from(stage_start("plan"), tmp_path)
    snapshot = planned.amend("goal")
    assert snapshot.execution_branch == "" and run_plan_stage(planned.context).status == StageStatus.SUCCESS

    result = run_execute_stage(planned.context)

    assert result.status == StageStatus.SUCCESS, result.error
    context = planned.context
    assert planned.executor_dispatches() == [[context.plan_branch, context.agent, context.model]]
    assert planned.execution_branches(planned.origin) == {context.execution_branch}
    assert "amendment in place" not in planned.stage_3_log


def test_flow_without_recorded_amendment_executes_on_a_new_branch(executed: AmendedFlow) -> None:
    earlier_branch = str(executed.context.execution_branch)
    executed.agents.clock_offset += 60

    result = run_execute_stage(executed.context)

    assert result.status == StageStatus.SUCCESS, result.error
    context = executed.context
    assert executed.executor_dispatches() == [[context.plan_branch, context.agent, context.model]]
    assert context.execution_branch != earlier_branch
    assert executed.execution_branches(executed.origin) == {earlier_branch, context.execution_branch}


def _record_other_plan_branch(flow: AmendedFlow) -> None:
    flow.context.intent_data[AMENDMENT_IN_PLACE_KEY]["plan_branch"] = f"{flow.intent_prefix}/P-1-CLA-CO5.5/_"


def _record_branch_of_another_plan(flow: AmendedFlow) -> None:
    leaf = _execution_branch(flow).removesuffix("/_").rpartition("/")[2]
    flow.context.intent_data[AMENDMENT_IN_PLACE_KEY]["execution_branch"] = (
        f"{flow.intent_prefix}/P-1-CLA-CO5.5/{leaf}/_"
    )


def _record_the_plan_branch_as_execution_branch(flow: AmendedFlow) -> None:
    flow.context.intent_data[AMENDMENT_IN_PLACE_KEY]["execution_branch"] = flow.plan_branch


def _record_a_bare_branch_name(flow: AmendedFlow) -> None:
    flow.context.intent_data[AMENDMENT_IN_PLACE_KEY]["execution_branch"] = _execution_branch(flow).removesuffix("/_")


def _record_a_branch_origin_does_not_hold(flow: AmendedFlow) -> None:
    _git(flow.origin, "update-ref", "-d", f"refs/heads/{_execution_branch(flow)}")
    _git(flow.host, "fetch", "-q", "--prune", "origin")


def _become_sub_intent(flow: AmendedFlow) -> None:
    flow.context.intent_data["parent_intent_id"] = "I-1-parent"


@pytest.mark.parametrize(
    "unsettle",
    [
        _record_other_plan_branch,
        _record_branch_of_another_plan,
        _record_the_plan_branch_as_execution_branch,
        _record_a_bare_branch_name,
        _record_a_branch_origin_does_not_hold,
        _become_sub_intent,
    ],
)
def test_recorded_execution_branch_is_continued_only_when_it_is_this_plan_s_own(
    executed: AmendedFlow, unsettle: Callable[[AmendedFlow], None]
) -> None:
    executed.amend("goal")
    assert in_place_execution(executed.context) is not None

    unsettle(executed)

    assert in_place_execution(executed.context) is None


def test_dry_run_reports_the_decision_the_real_run_then_takes(executed: AmendedFlow) -> None:
    branch = _amended_and_replanned(executed, "acceptance_criteria")
    heads = _all_heads(executed)

    planned_continue = executed.dry_run(run_execute_stage)

    assert planned_continue.status == StageStatus.SUCCESS, planned_continue.error
    assert planned_continue.payload["execution_adoption"] == "continue"
    assert (planned_continue.payload["execution_branch"], executed.context.execution_branch) == (branch, branch)
    assert "Stage 3 (dry run, amendment in place): executor dispatch skipped; execution continues on the existing" in (
        executed.stage_3_log
    )
    assert (_all_heads(executed), executed.executor_dispatches()) == (heads, [])
    assert _git(executed.host, "status", "--porcelain") == ""

    assert run_execute_stage(executed.context).status == StageStatus.SUCCESS
    assert executed.agents.continued_branches == [branch]
    heads = _all_heads(executed)

    planned_adopt = executed.dry_run(run_execute_stage)

    assert planned_adopt.payload["execution_adoption"] == "adopt"
    assert planned_adopt.payload["execution_branch"] == branch
    assert "no execution branch would be created" in executed.stage_3_log
    assert _all_heads(executed) == heads

    assert run_execute_stage(executed.context).status == StageStatus.SUCCESS
    assert len(executed.executor_dispatches()) == 1


def test_dry_run_without_recorded_amendment_names_a_new_execution_branch(
    executed: AmendedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    earlier_branch = str(executed.context.execution_branch)
    # why: the expected branch is named after the clock, which can still show the second the fixture executed in
    monkeypatch.setattr(f"{EXECUTE_AMEND}.time", SimpleNamespace(time=lambda: LATER_SECOND))

    result = executed.dry_run(run_execute_stage)

    assert result.status == StageStatus.SUCCESS, result.error
    assert "execution_adoption" not in result.payload
    assert result.payload["execution_branch"] != earlier_branch
    assert f"/E-{LATER_SECOND}-" in result.payload["execution_branch"]
    assert f"execution branch would be '{result.payload['execution_branch']}'" in executed.stage_3_log


def test_unchanged_amended_run_fails_when_branch_holds_no_code_beyond_plan_branch(executed: AmendedFlow) -> None:
    branch = str(executed.context.execution_branch)
    plan_app = _git(executed.origin, "show", f"{executed.plan_branch}:src/app.py")
    clone = executed.host.parent / "revert-code"
    _git(executed.host.parent, "clone", "-q", "--branch", branch, str(executed.origin), str(clone))
    (clone / "src" / "app.py").write_text(f"{plan_app}\n", encoding="utf-8")
    _git(clone, "add", "-A")
    _git(clone, "commit", "-q", "-m", "revert code back to plan branch")
    _git(clone, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    assert _amended_and_replanned(executed, "goal") == branch
    executed.agents.executor_mode = "empty"

    result = run_execute_stage(executed.context)

    assert result.status == StageStatus.FAILED
    assert result.payload["failure_reason"] == "empty_diff"
    assert f"the amended run changed nothing on '{branch}'" in executed.stage_3_log


@pytest.mark.parametrize("record_mode", ["failed", "missing"])
def test_unchanged_amended_run_fails_when_record_is_failed_or_missing(executed: AmendedFlow, record_mode: str) -> None:
    branch = _amended_and_replanned(executed, "goal")
    executed.agents.executor_mode = "empty"
    if record_mode == "failed":
        executed.agents.amended_run_status = "failure"
    else:
        executed.agents.executor_records_run = False
        # why: an excluded notes file lets the fake executor commit without changing code or writing a summary row
        (executed.host / "plans" / "unchanged_notes.md").write_text("notes\n", encoding="utf-8")

    result = run_execute_stage(executed.context)

    assert result.status == StageStatus.FAILED
    if record_mode == "failed":
        assert result.payload["failure_reason"] == "empty_diff"
        assert f"the amended run changed nothing on '{branch}'" in executed.stage_3_log
    else:
        assert NO_NEW_ROW_ERROR in str(result.error)


def test_unchanged_amended_run_preserves_deliberate_halt_status(executed: AmendedFlow) -> None:
    branch = _amended_and_replanned(executed, "goal")
    exec_id = execution_id_of(branch)
    executed.agents.executor_mode = "empty"
    notes_dir = executed.host / "executions"
    notes_dir.mkdir(exist_ok=True)
    record = (
        f"# Execution Record: {exec_id}\n\n"
        "## Actual Metrics\n\n| metric | value |\n| --- | --- |\n| success_actual | 0.0 |\n\n"
        "## Halt Reason\n\nDiscard criterion triggered.\n"
    )
    clone = executed.host.parent / "halt-notes"
    _git(executed.host.parent, "clone", "-q", "--branch", branch, str(executed.origin), str(clone))
    (clone / "executions").mkdir(exist_ok=True)
    (clone / "executions" / f"{exec_id}.md").write_text(record, encoding="utf-8")
    _git(clone, "add", "-A")
    _git(clone, "commit", "-q", "-m", "record deliberate halt notes")
    _git(clone, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")

    result = run_execute_stage(executed.context)

    assert result.status == StageStatus.HALTED_NEEDS_RECUT
    assert result.payload["failure_reason"] == "discard_halt"


def _record_prior_evidence(flow: AmendedFlow, branch: str, head: str, kind: str) -> None:
    ctx = flow.context
    if kind == "stage3_measured_tests":
        ctx.stage_results[FlowStage.EXECUTE.value] = StageResult(
            FlowStage.EXECUTE, StageStatus.SUCCESS, payload={"head_sha": head, "test_pass_rate": 1.0}
        )
    elif kind == "ledger_measured_tests":
        first = execution_summary_rows(str(flow.origin), branch, "refs/heads/")[-1]
        _push_foreign_commit(flow, branch, "executions.jsonl", {**first, "test_pass_rate": 1.0}, tag="evidence")
    elif kind == "pipeline_gate_green":
        record_pipeline_gate(ctx, PipelineGate(head, "green"))
    elif kind == "pipeline_gate_red":
        record_pipeline_gate(ctx, PipelineGate(head, "red"))
    elif kind == "diff_gate_withdrawn":
        record_diff_gate(ctx, DiffGate(approved=False, reviewed_head=head))
    elif kind == "consensus_target_commit":
        ctx.stage_results[FlowStage.REVIEW.value] = StageResult(
            FlowStage.REVIEW, StageStatus.FAILED, payload={"consensus": {"approved": False, "target_commit": head}}
        )
    elif kind == "delta_last_reviewed_head":
        ctx.review_state["delta"] = {"last_reviewed_head": head}
    elif kind == "pr_review_ledger_row":
        action = {
            "entry_type": "action",
            "action_origin": "pr_review",
            "target": branch,
            "action": "Review Loop iteration 1 evaluation",
            "outcome": "failure",
        }
        _push_foreign_commit(flow, branch, "executions.jsonl", action, tag="evidence")


@pytest.mark.parametrize(
    "evidence_kind",
    [
        "stage3_measured_tests",
        "ledger_measured_tests",
        "pipeline_gate_green",
        "pipeline_gate_red",
        "diff_gate_withdrawn",
        "consensus_target_commit",
        "delta_last_reviewed_head",
        "pr_review_ledger_row",
    ],
)
def test_unchanged_amended_run_fails_when_kept_head_was_already_verified_or_reviewed(
    executed: AmendedFlow, evidence_kind: str
) -> None:
    branch = str(executed.context.execution_branch)
    verified_head = _git(executed.origin, "rev-parse", branch)
    after_replan = evidence_kind in ("stage3_measured_tests", "consensus_target_commit")
    if not after_replan:
        _record_prior_evidence(executed, branch, verified_head, evidence_kind)
    # why: simulates the ledger-only amendment commit advancing origin/<exec_branch> past verified_head
    _push_foreign_commit(executed, branch, "intents.jsonl", {"status": "amended", "goal": "Amended goal"}, tag="amend")
    _git(executed.host, "fetch", "-q", "origin")
    assert _git(executed.origin, "rev-parse", branch) != verified_head
    assert _amended_and_replanned(executed, "goal") == branch
    if after_replan:
        # why: Stage 2 clears downstream stage_results; this covers resuming Stage 3 directly with them populated
        _record_prior_evidence(executed, branch, verified_head, evidence_kind)
    executed.agents.executor_mode = "empty"

    result = run_execute_stage(executed.context)

    assert result.status == StageStatus.FAILED
    assert result.payload["failure_reason"] == "empty_diff"
    assert f"the amended run changed nothing on '{branch}'" in executed.stage_3_log


@pytest.mark.parametrize(
    ("target_module", "exc_cls"),
    [
        (EXECUTE_AMEND, RuntimeError),
        (EXECUTE_AMEND_UNCHANGED, TimeoutError),
    ],
)
def test_unchanged_amended_run_fails_closed_when_diff_cannot_be_read(
    executed: AmendedFlow, monkeypatch: pytest.MonkeyPatch, target_module: str, exc_cls: type[Exception]
) -> None:
    _amended_and_replanned(executed, "goal")
    executed.agents.executor_mode = "empty"

    def raise_unreadable(*_args: Any, **_kwargs: Any) -> list[str]:
        raise exc_cls("git diff unreadable")

    monkeypatch.setattr(f"{target_module}.changed_paths", raise_unreadable)

    result = run_execute_stage(executed.context)

    assert result.status == StageStatus.FAILED
    assert "could not verify" in str(result.error)
    assert "git diff unreadable" in str(result.error)


_CLI_DOCKER_SOURCE = """#!{python}
import json, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
if args[:1] == ["info"]:
    print(32 * 1024**3)
    raise SystemExit(0)
if args[:1] == ["ps"]:
    raise SystemExit(0)
if args[:2] == ["image", "inspect"]:
    raise SystemExit(0)
if args[:1] != ["run"]:
    raise SystemExit(0)
host = Path({host!r})
records = Path({records!r})
with (records / "calls").open("a", encoding="utf-8") as log:
    log.write("docker " + " ".join(args) + "\\n")
image_idx = next((idx for idx, tok in enumerate(args) if tok.startswith("holon/agent-")), len(args))
cargs = args[image_idx + 1:]

def git(*cmd: str) -> str:
    return subprocess.run(["git", *cmd], cwd=host, check=True, capture_output=True, text=True).stdout.strip()

revise = [arg.removeprefix("--revise-plan=") for arg in cargs if arg.startswith("--revise-plan=")]
cont = [arg.removeprefix("--continue-execution=") for arg in cargs if arg.startswith("--continue-execution=")]
if revise:
    branch = revise[0]
    git("checkout", "-q", branch)
    ledger = host / "holon-knowledge/ledger/plans.jsonl"
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    latest = rows[-1]
    rev = int(latest.get("ledger_revision") or 1) + 1
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({{**latest, "ledger_revision": rev, "touch_set": ["src/app.py"]}}) + "\\n")
    plan_file = host / str(latest["plan_file"])
    plan_file.write_text(
        plan_file.read_text(encoding="utf-8") + f"\\n## Touch Set\\n\\n- src/app.py\\n<!-- revision {{rev}} -->\\n",
        encoding="utf-8",
    )
    git("add", "-A")
    git("commit", "-q", "-m", f"plan: revision {{rev}}")
    raise SystemExit(0)
if cont:
    branch = cont[0]
    plan_branch = cargs[0]
    git("checkout", "-q", branch)
    git("merge", "-q", "--ff-only", f"refs/remotes/origin/{{branch}}")
    merge = subprocess.run(
        ["git", "merge", "-q", "--no-edit", f"refs/remotes/origin/{{plan_branch}}"], cwd=host, check=False
    )
    if merge.returncode != 0:
        conflicted = git("diff", "--name-only", "--diff-filter=U").splitlines()
        for rel in conflicted:
            ours = git("show", f":2:{{rel}}").splitlines()
            theirs = git("show", f":3:{{rel}}").splitlines()
            (host / rel).write_text("".join(f"{{row}}\\n" for row in dict.fromkeys([*ours, *theirs])), encoding="utf-8")
        git("add", "-A")
        git("commit", "-q", "--no-edit")
    ledger = host / "holon-knowledge/ledger/executions.jsonl"
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    first = rows[0]
    row = {{**first, "ledger_revision": 1, "created_at": "2100-01-01T00:00:02Z", "status": "success"}}
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\\n")
    git("add", "-A")
    git("commit", "-q", "-m", "execute: amended run unchanged")
    raise SystemExit(0)
raise SystemExit(1)
"""

_CLI_NPX_SOURCE = """#!{python}
import sys
from pathlib import Path
args = sys.argv[1:]
if not any(arg.startswith("prettier") for arg in args):
    raise SystemExit(1)
target = Path(args[-1])
text = target.read_text(encoding="utf-8")
clean = "\\n".join(line.rstrip() for line in text.split("\\n"))
if "--write" in args:
    target.write_text(clean, encoding="utf-8")
    raise SystemExit(0)
raise SystemExit(0 if clean == text else 1)
"""

_CLI_CLAUDE_SOURCE = """#!{python}
import fcntl, json, re, sys
sys.argv[1:1] = [{records!r}, "0", "[]"]
fcntl.flock(lock := open({records!r} + "/lock", "w"), fcntl.LOCK_EX)
{recorder}
report_match = re.search(rb"`(tmp/review/[^`]*report.md)`", prompt)
if report_match is None:
    raise SystemExit(1)
report = Path(report_match.group(1).decode())
with (record_dir / "calls").open("a", encoding="utf-8") as calls:
    calls.write(f"claude {{report}}\\n")
report.parent.mkdir(parents=True, exist_ok=True)
mode = (record_dir / "review_mode").read_text(encoding="utf-8").strip()
if mode == "approve":
    verdict = {{"verdict": "APPROVED", "critical": 0, "important": 0, "nit": 0, "findings": []}}
    body = "All amended requirements are already satisfied."
else:
    verdict = {{
        "verdict": "CHANGES_REQUESTED",
        "critical": 1,
        "important": 0,
        "nit": 0,
        "findings": [
            {{
                "severity": "critical",
                "file": "src/app.py",
                "line": 1,
                "summary": "Required work from the amended intent is missing",
            }}
        ],
    }}
    body = "Critical: required work from the amended intent is missing."
report.write_text(
    f"{{body}}\\n<!-- holon-review-trailer -->\\n{{json.dumps(verdict)}}\\n<!-- /holon-review-trailer -->\\n",
    encoding="utf-8",
)
"""

_CLI_GH_SOURCE = """#!{python}
import json, subprocess, sys
from pathlib import Path

records, args = Path({records!r}), sys.argv[1:]
calls = records / "calls"
with calls.open("a", encoding="utf-8") as log:
    log.write("gh " + " ".join(args) + "\\n")
head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
diff_out = subprocess.run(["git", "diff", "--name-only", "main..HEAD"], capture_output=True, text=True).stdout
pr_files = [{{"path": line}} for line in diff_out.splitlines() if line.strip()]
if args[:1] == ["api"]:
    print("[]")
    raise SystemExit(0)
if args[:2] == ["repo", "view"]:
    print(json.dumps({{"nameWithOwner": "o/r"}}))
    raise SystemExit(0)
if args[:2] == ["pr", "list"]:
    print(json.dumps([{{"number": 7, "headRefOid": head, "state": "OPEN", "url": "https://github.com/o/r/pull/7"}}]))
    raise SystemExit(0)
number = int(args[2]) if len(args) > 2 and args[2].isdigit() else 7
check = {{"bucket": "pass", "name": "test", "state": "SUCCESS", "link": "https://github.com/o/r/actions/runs/1/job/1"}}
rollup = [{{"name": "test", "status": "COMPLETED", "conclusion": "SUCCESS", "detailsUrl": check["link"]}}]
view = {{
    "number": number,
    "state": "OPEN",
    "mergeable": "MERGEABLE",
    "mergeStateStatus": "CLEAN",
    "comments": [],
    "files": pr_files,
    "statusCheckRollup": rollup,
    "headRefOid": head,
    "url": f"https://github.com/o/r/pull/{{number}}",
    "isDraft": f"gh pr ready {{number}}" not in calls.read_text(encoding="utf-8"),
}}
print(json.dumps([check] if len(args) > 1 and args[1] == "checks" else view) if "--json" in args else view["url"])
"""


@pytest.fixture(autouse=True)
def _isolated_flow_reviews(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if request.node.name.startswith("test_cli_"):
        # why: the real-CLI tests run the real review ensemble and real subprocesses with only fake binaries on PATH
        return
    monkeypatch.setattr(subprocess, "run", guarded_flow_run())


@pytest.fixture
def gh_write_guard() -> list[str]:
    # why: the fake gh binary on PATH intercepts every gh call in the real-git CLI tests below
    return []


def _install_cli_fakes(monkeypatch: pytest.MonkeyPatch, repos: InPlaceRepos, tmp_path: Path, review_mode: str) -> Path:
    records = tmp_path / "cli-records"
    records.mkdir()
    (records / "calls").write_text("", encoding="utf-8")
    (records / "review_mode").write_text(review_mode, encoding="utf-8")
    bin_dir = tmp_path / "cli-bin"
    bin_dir.mkdir()
    tools = (
        ("docker", _CLI_DOCKER_SOURCE),
        ("claude", _CLI_CLAUDE_SOURCE),
        ("gh", _CLI_GH_SOURCE),
        ("npx", _CLI_NPX_SOURCE),
    )
    for name, source in tools:
        tool = bin_dir / name
        tool.write_text(
            source.format(
                python=sys.executable,
                host=str(repos.host),
                records=str(records),
                recorder=RECORDER_SOURCE,
            ),
            encoding="utf-8",
        )
        tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir), prepend=os.pathsep)
    monkeypatch.setenv("HOLON_IN_SANDBOX", "1")
    monkeypatch.setattr("sandbox_executor.flow.review.local_tests.run_git", run_git)
    # why: matches tests/cli/conftest.py so the test verifies Stages 2-5 without GitHub terminal-gate API stubs
    monkeypatch.setattr("sandbox_executor.cli.commands.flow.apply_terminal_gate", lambda _c, code, _r: code)
    return records


def _run_amended_cli(
    repos: InPlaceRepos,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    review_mode: str,
) -> tuple[int, Path]:
    records = _install_cli_fakes(monkeypatch, repos, tmp_path, review_mode)
    context = repos.checkpoint_context()
    context.agent, context.model = AGENT, MODEL
    repos.write_checkpoint(context)
    repos.intent_file.write_text(
        json.dumps(in_place._amended(goal=in_place._AMENDED_GOAL, acceptance_criteria=in_place._AMENDED_CRITERIA)),
        encoding="utf-8",
    )
    log_dir = str(tmp_path / "flow-logs")
    argv = [
        "--flow-log-dir",
        log_dir,
        "flow",
        str(repos.intent_file),
        "--checkpoint",
        str(repos.checkpoint),
        "--amend-intent",
        "--target-worktree",
        str(repos.host),
        "--max-review-iterations",
        "1",
    ]
    with pytest.raises(SystemExit) as exited:
        main(argv)
    return int(exited.value.code), records


def test_cli_unchanged_amended_run_proceeds_to_review_and_approves(
    repos: InPlaceRepos,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stubbed_credentials: None,
) -> None:
    code, records = _run_amended_cli(repos, monkeypatch, tmp_path, "approve")

    assert code == 0
    saved = load_checkpoint(str(repos.checkpoint)).context
    assert saved.stage_results[FlowStage.EXECUTE.value].status == StageStatus.SUCCESS
    assert saved.stage_results[FlowStage.REVIEW.value].status == StageStatus.APPROVED
    prompts = [path.read_text(encoding="utf-8") for path in sorted(records.glob("prompt-*"))]
    assert prompts and any(in_place._AMENDED_GOAL in text for text in prompts)
    assert all("the amended run changed nothing" not in line or "proceeding" in line for line in saved.logs)


def test_cli_unchanged_amended_run_fails_when_reviewer_finds_amended_work_missing(
    repos: InPlaceRepos,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stubbed_credentials: None,
) -> None:
    code, records = _run_amended_cli(repos, monkeypatch, tmp_path, "reject")

    assert code != 0
    saved = load_checkpoint(str(repos.checkpoint)).context
    assert saved.stage_results[FlowStage.EXECUTE.value].status == StageStatus.SUCCESS
    assert saved.stage_results[FlowStage.REVIEW.value].status != StageStatus.APPROVED
    prompts = [path.read_text(encoding="utf-8") for path in sorted(records.glob("prompt-*"))]
    assert prompts and any(in_place._AMENDED_GOAL in text for text in prompts)
    calls = (records / "calls").read_text(encoding="utf-8")
    assert "--approve" not in calls
