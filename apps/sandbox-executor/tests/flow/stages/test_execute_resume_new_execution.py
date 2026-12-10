from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext, StageResult

from tests.flow.stages.test_execute_resume_unrecorded_branch import branch_of, executor, resume
from tests.repo_templates import copy_template, shared_template
from tests.test_partial_salvage import EXEC_BRANCH, EXEC_ID, PLAN, _build_work, context, git

EXECUTE = "sandbox_executor.flow.stages.execute"
NEW_ID = "E-200-CLA-CO5.5"


@pytest.fixture
def work(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    copy_template(shared_template(tmp_path_factory, "partial-salvage", _build_work)[0], tmp_path)
    return tmp_path / "work"


def on_origin(repo: Path, branch: str) -> bool:
    return git(repo, "ls-remote", "--heads", "origin", branch) != ""


def rowless_executor(repo: Path) -> Callable[..., int]:
    def dispatch(_ctx: FlowContext, _role: str, _args: list[str]) -> int:
        git(repo, "checkout", "-q", "-b", branch_of(NEW_ID), f"origin/{PLAN}")
        (repo / "done.py").write_text(f"# {NEW_ID}\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", f"work for {NEW_ID}")
        return 0

    return dispatch


@pytest.mark.parametrize(
    ("checkpoint_branch", "adopted_log"),
    [
        (EXEC_BRANCH, f"Stage 3: verifying execution {NEW_ID} that the executor ran, not the checkpoint's {EXEC_ID}."),
        (None, f"Stage 3: verifying execution {NEW_ID}."),
    ],
    ids=["stale-checkpoint", "no-checkpoint"],
)
def test_resume_verifies_the_new_execution_not_the_stale_branch(
    work: Path, monkeypatch: pytest.MonkeyPatch, checkpoint_branch: str | None, adopted_log: str
) -> None:
    ctx = context(work)
    ctx.execution_branch = checkpoint_branch
    stage = resume(monkeypatch, ctx, executor(work, NEW_ID, []))
    assert stage.check_container_outcome() is None, ctx.logs
    assert (stage.state.exec_branch, stage.state.exec_id) == (branch_of(NEW_ID), NEW_ID)
    assert ctx.execution_branch == branch_of(NEW_ID)
    assert ctx.to_dict()["execution_branch"] == branch_of(NEW_ID)
    assert any(line.endswith(f"] {adopted_log}") for line in ctx.logs)
    assert on_origin(work, branch_of(NEW_ID)) and not on_origin(work, EXEC_BRANCH)
    assert git(work, "rev-parse", "--verify", f"refs/heads/{EXEC_BRANCH}") != ""
    assert not any("carries no executions.jsonl summary row" in line for line in ctx.logs)


def test_rowless_new_execution_still_halts_naming_the_new_id(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = context(work)
    ctx.execution_branch = EXEC_BRANCH
    stage = resume(monkeypatch, ctx, executor(work, NEW_ID, []), until_dispatch=True)
    monkeypatch.setattr(f"{EXECUTE}._dispatch_role", rowless_executor(work))
    result = stage.dispatch_executor()
    assert isinstance(result, StageResult) and result.error is not None
    assert f"carries no executions.jsonl summary row for {NEW_ID}" in result.error
    assert EXEC_ID not in result.error
    assert result.payload["execution_branch"] == branch_of(NEW_ID)
    assert not on_origin(work, branch_of(NEW_ID)) and not on_origin(work, EXEC_BRANCH)


def test_dispatch_logs_the_stale_branch_it_does_not_verify(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = context(work)
    resume(monkeypatch, ctx, executor(work, NEW_ID, []))
    assert any(f"'{EXEC_BRANCH}' predates this dispatch" in line for line in ctx.logs)
