from __future__ import annotations

import pytest

from sandbox_executor.flow.execution_recovery import _adopt_completed_execution
from tests.flow.test_execution_recovery import EXEC_ID, PLAN_PREFIX, _commit_execution_with_summary, _flow_context


def _lines_naming(logs: list[str], branch: str) -> list[str]:
    return [line for line in logs if branch in line]


@pytest.mark.parametrize("push", [True, False], ids=["origin", "local-only"])
def test_a_branch_without_a_summary_row_is_handed_to_the_unrecorded_branch_check(flow_repos, push: bool):
    host, _origin = flow_repos
    branch = _commit_execution_with_summary(host, EXEC_ID, None, push=push)
    ctx = _flow_context(host, execution_branch=None)

    result = _adopt_completed_execution(ctx, PLAN_PREFIX, {branch} if push else set())

    assert result == (None, None)
    [line] = _lines_naming(ctx.logs, branch)
    assert "missing execution summary row" in line
    assert "unrecorded-branch check" in line
    assert "not adopting" not in line


@pytest.mark.parametrize("push", [True, False], ids=["origin", "local-only"])
def test_a_branch_whose_run_failed_is_still_not_adopted(flow_repos, push: bool):
    host, _origin = flow_repos
    branch = _commit_execution_with_summary(host, EXEC_ID, "failure", push=push)
    ctx = _flow_context(host, execution_branch=None)

    result = _adopt_completed_execution(ctx, PLAN_PREFIX, {branch} if push else set())

    assert result == (None, None)
    [line] = _lines_naming(ctx.logs, branch)
    assert "not adopting candidate execution branch" in line
    assert "non-completed status 'failure'" in line
    assert "unrecorded-branch check" not in line
