from pathlib import Path

import pytest
from sandbox_executor.cli.commands import _flow_amend_record
from sandbox_executor.flow import FlowContext, PipelineEngine, StageStatus
from sandbox_executor.flow.admission_decision import AdmissionDecision
from sandbox_executor.flow.stage5 import _check_stage5_readiness
from sandbox_executor.flow.stages.recorded_touch_sets import _record_host_widening
from sandbox_executor.git_ref_helpers import _execution_parent_plan_branch

from tests.flow.decomposition_fakes import NestedRoleAgents, decomposed_flow
from tests.flow.helpers import SUB_INTENT_LIST, _budget_context

ADMITTED = "docs/admitted_for_a_child.md"
AMENDED = "docs/added_by_an_amendment.md"
NOBODY = "docs/nobody_admitted.md"


def _split_flow(flow_repos, tmp_path: Path, while_reviewing=None) -> FlowContext:
    host, origin = flow_repos
    agents = NestedRoleAgents(tmp_path, origin, plans=[(9.0, SUB_INTENT_LIST), (2.0, "")])
    context = _budget_context(host, agents, 5.0)
    context.skip_review = False
    with decomposed_flow(origin, tmp_path, review_status=StageStatus.APPROVED) as reviews:
        if while_reviewing is not None:
            reviews.while_reviewing = while_reviewing
        results = PipelineEngine(context).run()
    assert results["execute"].status == StageStatus.SUCCESS
    assert [entry["status"] for entry in results["execute"].payload["children_progress"]] == ["merged", "merged"]
    return context


def _widen_the_child(context: FlowContext, _number: int) -> None:
    child_plan = _execution_parent_plan_branch(str(context.execution_branch))
    assert _record_host_widening(context, str(child_plan), [ADMITTED], "review widening") is None


def test_the_parent_plan_of_a_split_takes_over_a_file_admitted_for_a_child(flow_repos, tmp_path):
    context = _split_flow(flow_repos, tmp_path, _widen_the_child)

    assert _check_stage5_readiness(context, pr_diff_files=["src/app.py", ADMITTED, NOBODY]).out_of_scope_files == (
        NOBODY,
    )
    taken = context.stage_results["execute"].payload["inherited_touch_set"]
    assert {item["path"] for item in taken} == {ADMITTED}
    assert all(item["sub_intent"] and item["plan_id"] for item in taken)


def test_a_split_without_an_admitted_file_widens_nothing(flow_repos, tmp_path):
    context = _split_flow(flow_repos, tmp_path)

    assert _check_stage5_readiness(context, pr_diff_files=["src/app.py", NOBODY]).out_of_scope_files == (NOBODY,)
    assert "inherited_touch_set" not in context.stage_results["execute"].payload


@pytest.mark.parametrize(("admitted", "refused"), [(True, (NOBODY,)), (False, (AMENDED, NOBODY))])
def test_an_amended_scope_reaches_the_parent_plan_only_when_it_is_admitted(
    flow_repos, tmp_path, monkeypatch, admitted, refused
):
    context = _split_flow(flow_repos, tmp_path)
    assert _check_stage5_readiness(context, pr_diff_files=[AMENDED, NOBODY]).out_of_scope_files == (AMENDED, NOBODY)
    monkeypatch.setattr(
        _flow_amend_record, "readmit_widened_touch_set", lambda *_args: AdmissionDecision(admitted, reason="held")
    )
    row = _flow_amend_record.amendment_row(
        str(context.intent_branch),
        {"scope": ["src/app.py"]},
        {"scope": ["src/app.py", AMENDED]},
        "2026-12-26T00:00:00Z",
    )

    _flow_amend_record.take_over_amended_scope(context, row)

    assert _check_stage5_readiness(context, pr_diff_files=[AMENDED, NOBODY]).out_of_scope_files == refused
