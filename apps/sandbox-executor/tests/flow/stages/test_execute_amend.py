from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.decomposition_rule import DECISION_DECOMPOSED, DecompositionDecision
from sandbox_executor.flow import StageStatus, run_execute_stage, run_plan_stage
from sandbox_executor.flow.host_remote import HostRemoteError
from sandbox_executor.flow.stages.execute import ExecuteStage
from sandbox_executor.flow.stages.execute_amend import CONTINUE_EXECUTION_TOKEN, in_place_execution
from sandbox_executor.flow.stages.plan_amend import AMENDMENT_IN_PLACE_KEY, execution_summary_rows
from sandbox_executor.flow.target_probe import merge_tree_conflicts

from tests.flow.helpers import _append_jsonl, _git
from tests.flow.stage_templates import StageStart
from tests.flow.stages.test_execute import SUB_INTENT
from tests.flow.stages.test_plan_amend import LATER_SECOND, LEDGER_DIR, AmendedFlow, amended_flow_from

EXECUTE_AMEND = "sandbox_executor.flow.stages.execute_amend"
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


def _push_foreign_commit(flow: AmendedFlow, branch: str, ledger: str, row: dict[str, str]) -> str:
    clone = flow.host.parent / "foreign"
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
