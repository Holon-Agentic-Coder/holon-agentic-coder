from __future__ import annotations

from pathlib import Path

import pytest
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.execution_recovery import _adopt_completed_execution, _republish_recorded_execution

from tests.flow.helpers import _git
from tests.flow.stages.test_execute_resume_unrecorded_branch import (
    EXEC_BRANCH,
    _record_success,
    context,
    executor,
    git,
    resume,
)
from tests.flow.test_execution_recovery import (
    EXEC_ID,
    PLAN_PREFIX,
    _commit_execution_with_summary,
    _flow_context,
)
from tests.repo_templates import copy_template, shared_template
from tests.test_partial_salvage import _build_work as _build_salvage_work

NEWER_EXEC_ID = "E-4-CLA-CO5.5"
ADOPTED_LOG = "adopting completed execution branch"


def _amended_context(host: Path, superseded: str, execution_branch: str | None = None) -> FlowContext:
    ctx = _flow_context(host, execution_branch=execution_branch)
    ctx.amendment_superseded_execution = superseded
    return ctx


def _fenced_log(branch: str) -> str:
    return (
        f"Stage 3 resume: not adopting candidate execution branch {branch} (the intent was amended after it completed)."
    )


def _origin_lists(origin: Path, branch: str) -> bool:
    return _git(origin, "branch", "--list", branch) != ""


def test_amended_resume_does_not_adopt_the_superseded_completed_branch(flow_repos):
    host, _origin = flow_repos
    branch = _commit_execution_with_summary(host, EXEC_ID, "success", push=True)
    ctx = _amended_context(host, superseded=branch)

    adopted, error = _adopt_completed_execution(ctx, PLAN_PREFIX, {branch})

    assert adopted is None and error is None
    assert any(_fenced_log(branch) in line for line in ctx.logs)
    assert not any(ADOPTED_LOG in line for line in ctx.logs)


def test_non_amended_resume_adopts_the_completed_branch(flow_repos):
    host, _origin = flow_repos
    branch = _commit_execution_with_summary(host, EXEC_ID, "success", push=True)
    ctx = _flow_context(host, execution_branch=branch)

    adopted, error = _adopt_completed_execution(ctx, PLAN_PREFIX, {branch})

    assert adopted == branch and error is None
    assert not any("the intent was amended" in line for line in ctx.logs)


def test_amended_resume_adopts_a_newer_completed_branch(flow_repos):
    host, _origin = flow_repos
    superseded = _commit_execution_with_summary(host, EXEC_ID, "success", push=True)
    newer = _commit_execution_with_summary(host, NEWER_EXEC_ID, "success", push=True)
    ctx = _amended_context(host, superseded=superseded, execution_branch=newer)

    adopted, error = _adopt_completed_execution(ctx, PLAN_PREFIX, {superseded, newer})

    assert adopted == newer and error is None
    assert any(f"{ADOPTED_LOG} {newer} from origin" in line for line in ctx.logs)


def test_amended_resume_does_not_republish_the_superseded_local_branch(flow_repos):
    host, origin = flow_repos
    branch = _commit_execution_with_summary(host, EXEC_ID, "success", push=False)
    ctx = _amended_context(host, superseded=branch, execution_branch=branch)

    assert _republish_recorded_execution(ctx, PLAN_PREFIX, set()) == (None, None)
    assert _adopt_completed_execution(ctx, PLAN_PREFIX, set()) == (None, None)
    assert not _origin_lists(origin, branch)


def test_non_amended_resume_republishes_the_recorded_local_branch(flow_repos):
    host, origin = flow_repos
    branch = _commit_execution_with_summary(host, EXEC_ID, "success", push=False)
    ctx = _flow_context(host, execution_branch=branch)

    assert _republish_recorded_execution(ctx, PLAN_PREFIX, set()) == (branch, None)
    assert _origin_lists(origin, branch)


@pytest.fixture
def salvage_work(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    copy_template(shared_template(tmp_path_factory, "partial-salvage", _build_salvage_work)[0], tmp_path)
    return tmp_path / "work"


def test_amended_stage3_resume_re_executes_from_the_plan_tip(
    salvage_work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _record_success(salvage_work)
    git(salvage_work, "push", "-q", "origin", EXEC_BRANCH)
    ctx = context(salvage_work)
    ctx.execution_branch = ctx.amendment_superseded_execution = EXEC_BRANCH

    stage = resume(monkeypatch, ctx, executor(salvage_work, "E-200-claude-agent-claude-opus-5-5", []), True)

    assert stage.state.republished is False
    assert len(stage.state.executor_args) == 3
    assert any(_fenced_log(EXEC_BRANCH) in line for line in ctx.logs)
    assert any(
        "no failed execution branch carries partial work; starting from the plan tip." in line for line in ctx.logs
    )
    assert not any("continuing partial work" in line for line in ctx.logs)
