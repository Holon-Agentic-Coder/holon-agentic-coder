from sandbox_executor.flow import PipelineEngine, StageStatus

from tests.flow.decomposition_fakes import NestedRoleAgents, decomposed_flow
from tests.flow.helpers import SUB_INTENT_LIST, _budget_context


def test_decomposed_flow_completes_when_stage_4_returns_approved(flow_repos, tmp_path):
    host, origin = flow_repos
    agents = NestedRoleAgents(tmp_path, origin, plans=[(9.0, SUB_INTENT_LIST), (2.0, "")])
    ctx = _budget_context(host, agents, 5.0)
    ctx.skip_review = False

    with decomposed_flow(origin, tmp_path, review_status=StageStatus.APPROVED) as reviews:
        results = PipelineEngine(ctx).run()

    assert results["execute"].status == StageStatus.SUCCESS
    assert [e["status"] for e in results["execute"].payload["children_progress"]] == ["merged", "merged"]
    assert results["review"].status == StageStatus.APPROVED
    assert results["review"].payload["halted_for_human"] is False
    assert any(
        "Pipeline finished at the merge boundary: review approved, waits for the independent check" in line
        for line in ctx.logs
    )
    assert any(
        "finished at the merge boundary: review approved, waits for the independent check (stage 'review')" in line
        for line in ctx.logs
    )
    assert [reviews.gh.prs[n]["state"] for n in (101, 102, 103)] == ["MERGED", "MERGED", "OPEN"]
    assert reviews.gh.prs[reviews.reviewed[-1]["number"]]["state"] == "OPEN"
