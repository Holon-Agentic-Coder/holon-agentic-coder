from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext, StageResult, StageStatus, failed_partial_head
from sandbox_executor.flow.partial_salvage import salvage_for_resume
from sandbox_executor.flow.stages.execute import ExecuteStage
from sandbox_executor.flow.unrecorded_branch_adoption import _find_unrecorded_branch
from sandbox_executor.ledger import read_merged_rows_at_ref

from tests.repo_templates import copy_template, shared_template
from tests.test_partial_salvage import (
    EXEC_BRANCH,
    EXEC_ID,
    LEDGER,
    PLAN,
    PLAN_PREFIX,
    _build_work,
    commit_all,
    context,
    git,
)

EXECUTE = "sandbox_executor.flow.stages.execute"
NOTES = f"executions/{EXEC_ID}.md"


def branch_of(exec_id: str) -> str:
    return f"{PLAN_PREFIX}/{exec_id}/_"


@pytest.fixture
def work(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    copy_template(shared_template(tmp_path_factory, "partial-salvage", _build_work)[0], tmp_path)
    return tmp_path / "work"


def record_row(repo: Path, exec_id: str, status: str, **fields: object) -> None:
    row = {"entry_type": "summary", "execution_id": exec_id, "plan_branch": PLAN, "status": status, **fields}
    with (repo / LEDGER).open("a", encoding="utf-8") as ledger:
        ledger.write(json.dumps(row) + "\n")
    commit_all(repo, f"execute: record {status} row for {exec_id}")


def code_commit(repo: Path, name: str = "src.py", notes: bool = True) -> str:
    (repo / "executions").mkdir(exist_ok=True)
    (repo / name).write_text(f"# work in {name}\n", encoding="utf-8")
    if notes:
        (repo / NOTES).write_text("# notes\n", encoding="utf-8")
    commit_all(repo, f"work on {name}")
    return git(repo, "rev-parse", "HEAD")


def executor(repo: Path, new_id: str, seen: list[list[str]]) -> Callable[..., int]:

    def dispatch(_ctx: FlowContext, _role: str, args: list[str]) -> int:
        seen.append([*args, git(repo, "status", "--porcelain")])
        partial = args[3] if len(args) > 3 else None
        start = partial and failed_partial_head(str(repo), f"refs/remotes/origin/{partial}", partial.split("/")[-2])
        git(repo, "checkout", "-q", "-b", branch_of(new_id), start or f"origin/{PLAN}")
        (repo / "done.py").write_text(f"# {new_id}\n", encoding="utf-8")
        record_row(repo, new_id, "success")
        return 0

    return dispatch


def resume(
    monkeypatch: pytest.MonkeyPatch, ctx: FlowContext, dispatch: Callable[..., int], until_dispatch: bool = False
) -> ExecuteStage:
    stage = ExecuteStage(ctx, resume_partial=True)
    stage.state.target_branch = "main"
    steps = [stage.preflight, stage.resume_point, stage.salvage_partial]
    if not until_dispatch:
        steps += [stage.dispatch_executor, stage.adopt_execution_branch]
    with monkeypatch.context() as patcher:
        patcher.setattr(f"{EXECUTE}._dispatch_role", dispatch)
        for step in steps:
            assert step() is None, ctx.logs
    return stage


def test_unrecorded_branch_on_origin_is_adopted_and_continued(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tip = code_commit(work)
    git(work, "push", "-q", "origin", EXEC_BRANCH)
    ctx, seen = context(work), []
    stage = resume(monkeypatch, ctx, executor(work, "E-200-CLA-CO5.5", seen))
    published_rows = read_merged_rows_at_ref(str(work), f"origin/{EXEC_BRANCH}", "executions.jsonl")
    adopted = [row for row in published_rows if row.get("execution_id") == EXEC_ID][-1]
    assert adopted["status"] == "failure" and adopted["partial_head"] == tip
    assert adopted["adopted_unrecorded"] is True and adopted["failure_reason"] == "interrupted"
    assert seen[0][:4] == [PLAN, "claude-agent", "claude-opus-5-5", EXEC_BRANCH]
    assert any(f"continuing partial work from {EXEC_BRANCH}" in line for line in ctx.logs)
    assert any("adopted unrecorded execution branch" in line for line in ctx.logs)
    assert stage.state.exec_id == "E-200-CLA-CO5.5"
    assert git(work, "merge-base", "--is-ancestor", tip, "HEAD") == ""


def test_dirty_unrecorded_branch_is_committed_as_partial_work_first(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code_commit(work)
    git(work, "push", "-q", "origin", EXEC_BRANCH)
    (work / "tests" / "conftest.py").write_text("# interrupted edit\n", encoding="utf-8")
    (work / NOTES).write_text("# notes, half written\n", encoding="utf-8")
    ctx, seen = context(work), []
    resume(monkeypatch, ctx, executor(work, "E-200-CLA-CO5.5", seen))
    salvage = git(work, "log", "-1", "--format=%H", f"--grep=execute: {EXEC_ID} partial work (interrupted)", "--all")
    assert sorted(git(work, "show", "--name-only", "--format=", salvage).splitlines()) == [NOTES, "tests/conftest.py"]
    assert seen[0][-1] == ""
    assert failed_partial_head(str(work), f"refs/remotes/origin/{EXEC_BRANCH}", EXEC_ID) == salvage
    assert (
        read_merged_rows_at_ref(str(work), f"origin/{EXEC_BRANCH}", "executions.jsonl")[-1]["adopted_unrecorded"]
        is True
    )


def test_second_resume_adopts_the_minted_branch_and_reads_the_executors_id(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code_commit(work)
    git(work, "push", "-q", "origin", EXEC_BRANCH)
    ctx = context(work)
    assert salvage_for_resume(ctx, PLAN_PREFIX, {EXEC_BRANCH})[1] is None
    minted = branch_of("E-200-CLA-CO5.5")
    git(work, "checkout", "-q", "-b", minted)
    tip = code_commit(work, "more.py", notes=False)
    ctx = context(work)
    ctx.execution_branch = EXEC_BRANCH
    seen: list[list[str]] = []
    stage = resume(monkeypatch, ctx, executor(work, "E-300-CLA-CO5.5", seen))
    assert failed_partial_head(str(work), f"refs/remotes/origin/{minted}", "E-200-CLA-CO5.5") == tip
    assert minted in stage.state.existing_executions and seen[0][3] == minted
    assert stage.state.exec_id == "E-300-CLA-CO5.5" and stage.state.summary_row is not None
    assert stage.state.summary_row["execution_id"] == "E-300-CLA-CO5.5"
    assert ctx.execution_branch == branch_of("E-300-CLA-CO5.5")


def _no_execution_branch(work: Path) -> None:
    git(work, "checkout", "-q", PLAN)
    git(work, "branch", "-q", "-D", EXEC_BRANCH)


def _record_success(work: Path) -> None:
    code_commit(work)
    record_row(work, EXEC_ID, "success")


@pytest.mark.parametrize(
    ("setup", "args"),
    [
        (lambda work: record_row(work, EXEC_ID, "failure", partial_head=code_commit(work)), 4),
        (_no_execution_branch, 3),
        (lambda work: code_commit(work, "executions/E-100-claude-agent-claude-opus-5-5.md", notes=False), 3),
    ],
    ids=["failure-row", "no-execution-branch", "only-metadata-commits"],
)
def test_recorded_or_workless_branches_behave_as_before(
    work: Path, setup: Callable[[Path], None], args: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(work)
    if args == 4:
        git(work, "push", "-q", "origin", EXEC_BRANCH)
    published = git(work, "ls-remote", "origin", EXEC_BRANCH) != ""
    before = read_merged_rows_at_ref(str(work), f"origin/{EXEC_BRANCH}", "executions.jsonl") if published else None
    ctx = context(work)
    stage = resume(monkeypatch, ctx, executor(work, "E-200-CLA-CO5.5", []), until_dispatch=True)
    assert len(stage.state.executor_args) == args
    assert not any("adopted unrecorded" in line for line in ctx.logs)
    if before is not None:
        assert read_merged_rows_at_ref(str(work), f"origin/{EXEC_BRANCH}", "executions.jsonl") == before
    if args == 3:
        assert any("no failed execution branch carries partial work" in line for line in ctx.logs)


def test_a_blocked_checkout_names_the_files(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    code_commit(work)
    record_row(work, EXEC_ID, "failure")
    git(work, "push", "-q", "origin", EXEC_BRANCH)
    (work / NOTES).write_text("# notes edited after the run\n", encoding="utf-8")
    ctx = context(work)
    stage = ExecuteStage(ctx, resume_partial=True)
    stage.state.target_branch = "main"
    dispatch_calls: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(f"{EXECUTE}._dispatch_role", lambda *a, **kw: dispatch_calls.append((a, kw)))
    assert stage.preflight() is None and stage.resume_point() is None
    result = stage.salvage_partial()
    assert dispatch_calls == []
    assert result is not None and result.error is not None
    assert NOTES in result.error and "would be overwritten" in result.error and "exit 1" not in result.error


def test_diverged_local_and_origin_are_left_alone(work: Path) -> None:
    code_commit(work)
    git(work, "push", "-q", "origin", EXEC_BRANCH)
    git(work, "reset", "-q", "--hard", "HEAD~1")
    code_commit(work, "other.py")
    ctx = context(work)
    found = _find_unrecorded_branch(str(work), PLAN, PLAN_PREFIX, {EXEC_BRANCH}, ctx.log)
    assert found is None and any("diverged" in line for line in ctx.logs)


def test_local_only_branch_is_found(work: Path) -> None:
    tip = code_commit(work)
    found = _find_unrecorded_branch(str(work), PLAN, PLAN_PREFIX, set())
    assert found is not None and (found.branch, found.tip) == (EXEC_BRANCH, tip)
    assert found.checked_out and found.commits_past_plan == 1


def _resume_completed(monkeypatch: pytest.MonkeyPatch, ctx: FlowContext) -> StageResult:
    def forbidden_dispatch(*_args: object, **_kwargs: object) -> int:
        raise AssertionError("executor must not be dispatched when adopting a completed execution branch")

    stage = ExecuteStage(ctx, resume_partial=True)
    stage.state.target_branch = "main"
    steps = (
        stage.preflight,
        stage.resume_point,
        stage.salvage_partial,
        stage.dispatch_executor,
        stage.adopt_execution_branch,
        stage.check_container_outcome,
        stage.guard_empty_diff,
    )
    with monkeypatch.context() as patcher:
        patcher.setattr(f"{EXECUTE}._dispatch_role", forbidden_dispatch)
        for step in steps:
            assert step() is None, ctx.logs
        return stage.record_execution()


@pytest.mark.parametrize("recorded_branch", [None, EXEC_BRANCH], ids=["unset-context", "recorded-context"])
def test_resume_adopts_origin_completed_branch_without_dispatch(
    work: Path, recorded_branch: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _record_success(work)
    git(work, "push", "-q", "origin", EXEC_BRANCH)
    ctx = context(work)
    ctx.execution_branch = recorded_branch

    result = _resume_completed(monkeypatch, ctx)

    assert result.status == StageStatus.SUCCESS
    assert result.payload["execution_branch"] == EXEC_BRANCH
    assert ctx.execution_branch == EXEC_BRANCH
    assert any(f"adopting completed execution branch {EXEC_BRANCH} from origin" in line for line in ctx.logs)


def test_resume_republishes_and_adopts_local_completed_branch_without_dispatch(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _record_success(work)
    ctx = context(work)
    ctx.execution_branch = None

    result = _resume_completed(monkeypatch, ctx)

    assert result.status == StageStatus.SUCCESS
    assert result.payload["execution_branch"] == EXEC_BRANCH
    assert ctx.execution_branch == EXEC_BRANCH
    assert git(work, "ls-remote", "--heads", "origin", EXEC_BRANCH) != ""


def test_local_only_unrecorded_branch_is_pushed_adopted_and_continued(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tip = code_commit(work)
    ctx, seen = context(work), []
    stage = resume(monkeypatch, ctx, executor(work, "E-200-CLA-CO5.5", seen))
    assert git(work, "ls-remote", "--heads", "origin", EXEC_BRANCH) != ""
    published_rows = read_merged_rows_at_ref(str(work), f"origin/{EXEC_BRANCH}", "executions.jsonl")
    adopted = [row for row in published_rows if row.get("execution_id") == EXEC_ID][-1]
    assert adopted["status"] == "failure" and adopted["partial_head"] == tip
    assert adopted["adopted_unrecorded"] is True and adopted["failure_reason"] == "interrupted"
    assert seen[0][:4] == [PLAN, "claude-agent", "claude-opus-5-5", EXEC_BRANCH]
    assert any("adopted unrecorded execution branch" in line for line in ctx.logs)
    assert any(f"continuing partial work from {EXEC_BRANCH}" in line for line in ctx.logs)
    assert stage.state.exec_id == "E-200-CLA-CO5.5"
    assert git(work, "merge-base", "--is-ancestor", tip, "HEAD") == ""


def test_local_only_unrecorded_branch_after_failed_push_is_adopted_on_next_resume(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tip = code_commit(work)
    origin_url = git(work, "remote", "get-url", "origin")
    ctx = context(work)
    stage = ExecuteStage(ctx, resume_partial=True)
    stage.state.target_branch = "main"
    assert stage.preflight() is None and stage.resume_point() is None
    git(work, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    result = stage.salvage_partial()
    assert result is not None and result.status == StageStatus.FAILED
    assert git(work, "for-each-ref", f"refs/remotes/origin/{EXEC_BRANCH}") == ""
    assert git(work, "rev-parse", f"refs/heads/{EXEC_BRANCH}") == tip
    git(work, "remote", "set-url", "origin", origin_url)
    seen: list[list[str]] = []
    next_stage = resume(monkeypatch, context(work), executor(work, "E-200-CLA-CO5.5", seen))
    assert git(work, "ls-remote", "--heads", "origin", EXEC_BRANCH) != ""
    published_rows = read_merged_rows_at_ref(str(work), f"origin/{EXEC_BRANCH}", "executions.jsonl")
    adopted = [row for row in published_rows if row.get("execution_id") == EXEC_ID][-1]
    assert adopted["partial_head"] == tip and adopted["adopted_unrecorded"] is True
    assert seen[0][:4] == [PLAN, "claude-agent", "claude-opus-5-5", EXEC_BRANCH]
    assert next_stage.state.exec_id == "E-200-CLA-CO5.5"
    assert git(work, "merge-base", "--is-ancestor", tip, "HEAD") == ""
