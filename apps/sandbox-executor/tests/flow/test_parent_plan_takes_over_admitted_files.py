import json
from pathlib import Path

from sandbox_executor.flow import FlowContext, PipelineEngine, StageStatus
from sandbox_executor.flow.stage5 import _check_stage5_readiness
from sandbox_executor.flow.stages import integration, recorded_touch_sets
from sandbox_executor.flow.trusted_widenings import _record_accepted
from sandbox_executor.git_ref_helpers import _execution_parent_plan_branch
from sandbox_executor.ledger import read_merged_rows_at_ref

from tests.flow.decomposition_fakes import NestedRoleAgents, decomposed_flow
from tests.flow.helpers import SUB_INTENT_LIST, _budget_context, _git

ADMITTED = "docs/admitted_for_a_child.md"
ONLY_PLANNED = "docs/listed_by_a_child_plan.md"
NOBODY = "docs/nobody_admitted.md"


def _run_split(flow_repos, tmp_path: Path, while_reviewing=None) -> FlowContext:
    host, origin = flow_repos
    agents = NestedRoleAgents(tmp_path, origin, plans=[(9.0, SUB_INTENT_LIST), (2.0, "")])
    context = _budget_context(host, agents, 5.0)
    context.skip_review = False
    with decomposed_flow(origin, tmp_path, review_status=StageStatus.APPROVED) as reviews:
        if while_reviewing is not None:
            reviews.while_reviewing = while_reviewing
        PipelineEngine(context).run()
    return context


def _sub_intent_plan_under_review(context: FlowContext) -> str | None:
    # why: the combined review of the parent calls the same hook, and writing its own plan would prove nothing.
    if str(context.execution_branch).count("/P-") < 2:
        return None
    return str(_execution_parent_plan_branch(str(context.execution_branch)))


def _widen_the_child(context: FlowContext, _number: int) -> None:
    child_plan = _sub_intent_plan_under_review(context)
    if child_plan is None:
        return
    assert recorded_touch_sets._record_host_widening(context, child_plan, [ADMITTED], "review widening") is None


def _list_in_the_child_plan(context: FlowContext, _number: int) -> None:
    child_plan = _sub_intent_plan_under_review(context)
    if child_plan is None:
        return
    plan_id = recorded_touch_sets._plan_key(child_plan)
    _record_accepted(context.target_worktree, plan_id, [{"path": "src/app.py"}, {"path": ONLY_PLANNED}], "run")


def _execution_rows(context: FlowContext) -> str:
    _git(Path(context.target_worktree), "fetch", "-q", "origin")
    ref = f"refs/remotes/origin/{context.execution_branch}"
    return json.dumps(list(read_merged_rows_at_ref(context.target_worktree, ref, "executions.jsonl")))


def test_the_parent_plan_of_a_split_takes_over_a_file_admitted_for_a_child(flow_repos, tmp_path):
    context = _run_split(flow_repos, tmp_path, _widen_the_child)

    assert context.stage_results["execute"].status == StageStatus.SUCCESS
    assert _check_stage5_readiness(context, pr_diff_files=["src/app.py", ADMITTED, NOBODY]).out_of_scope_files == (
        NOBODY,
    )
    taken = context.stage_results["execute"].payload["inherited_touch_set"]
    assert {item["path"] for item in taken} == {ADMITTED}
    assert all(item["sub_intent"] and item["plan_id"] for item in taken)
    assert '"inherited_touch_set"' in _execution_rows(context)


def test_a_file_only_listed_by_a_child_plan_stays_refused(flow_repos, tmp_path):
    context = _run_split(flow_repos, tmp_path, _list_in_the_child_plan)

    assert context.stage_results["execute"].status == StageStatus.SUCCESS
    assert _check_stage5_readiness(context, pr_diff_files=["src/app.py", ONLY_PLANNED]).out_of_scope_files == (
        ONLY_PLANNED,
    )
    assert "inherited_touch_set" not in context.stage_results["execute"].payload
    assert "inherited_touch_set" not in _execution_rows(context)


def test_only_a_sub_intent_of_this_plan_is_taken_over_and_never_on_a_dry_run(flow_repos, tmp_path, monkeypatch):
    context = _run_split(flow_repos, tmp_path)
    plan_branch = str(context.plan_branch)
    nested = f"{plan_branch.removesuffix('_')}P-5-A-B/E-6-A-B/_"
    foreign = "I-9-other/P-2-A-B/P-77-A-B/E-6-A-B/_"
    for execution_branch, path in ((nested, ADMITTED), (foreign, NOBODY)):
        child_plan = str(_execution_parent_plan_branch(execution_branch))
        assert recorded_touch_sets._record_host_widening(context, child_plan, [path], "review widening") is None
    children = [{"slug": "other", "execution_branch": foreign}, {"slug": "own", "execution_branch": nested}]

    context.dry_run = True
    assert recorded_touch_sets._take_over_child_widenings(context, plan_branch, children) == (None, [])
    context.dry_run = False
    assert _check_stage5_readiness(context, pr_diff_files=[ADMITTED, NOBODY]).out_of_scope_files == (ADMITTED, NOBODY)
    with monkeypatch.context() as broken:
        broken.setattr(recorded_touch_sets, "_record_host_widening", lambda *_args: "disk full")
        assert recorded_touch_sets._take_over_child_widenings(context, plan_branch, children) == ("disk full", [])
    error, taken = recorded_touch_sets._take_over_child_widenings(context, plan_branch, children)

    assert (error, [item["path"] for item in taken]) == (None, [ADMITTED])
    # why: a run killed before the ledger row takes over again on resume and must still report the evidence.
    assert recorded_touch_sets._take_over_child_widenings(context, plan_branch, children) == (None, taken)
    assert _check_stage5_readiness(context, pr_diff_files=[ADMITTED, NOBODY]).out_of_scope_files == (NOBODY,)


def test_stage_3_fails_when_the_take_over_cannot_be_recorded(flow_repos, tmp_path, monkeypatch):
    monkeypatch.setattr(integration, "_take_over_child_widenings", lambda *_args: ("disk full", []))

    context = _run_split(flow_repos, tmp_path)

    assert context.stage_results["execute"].status == StageStatus.FAILED
    assert "disk full" in str(context.stage_results["execute"].error)
