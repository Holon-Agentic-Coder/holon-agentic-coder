from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import execution_notes_format
from sandbox_executor.entrypoint.changed_markdown import markdown_to_format
from sandbox_executor.entrypoint.executor import seams
from sandbox_executor.execution_notes_format import format_execution_notes
from sandbox_executor.git import GitRepository

from tests.shallow_wrapper_helpers import checked_git
from tests.test_execution_notes_format import (
    MISALIGNED_NOTES,
    REPOSITORY_PRETTIER_NOTES,
    RepositoryPrettierStandIn,
    passes_repository_prettier_check,
    unchanged_fences,
)
from tests.test_executor_characterisation import _Run
from tests.test_plan_artifact_format import OVERLONG_STATEMENT, passes_ruff_format_check, python_fence

COMMITTED_DOC = "docs/committed.md"
WORKTREE_DOC = "docs/worktree.md"
DELETED_DOC = "docs/deleted.md"


class _ConvergeRecorder:
    def __init__(self) -> None:
        self.files: list[str] = []

    def __call__(self, md_files: list[str], repo_dir: str) -> None:
        self.files.extend(md_files)


@pytest.fixture
def repository_prettier(monkeypatch: pytest.MonkeyPatch) -> RepositoryPrettierStandIn:
    stand_in = RepositoryPrettierStandIn()
    monkeypatch.setattr(execution_notes_format, "_repository_prettier", stand_in)
    monkeypatch.setattr(execution_notes_format, "resolve_prettier_command", lambda _repo_dir: ("/usr/bin/prettier",))
    return stand_in


@pytest.fixture
def pinned_prettier(monkeypatch: pytest.MonkeyPatch) -> _ConvergeRecorder:
    recorder = _ConvergeRecorder()
    monkeypatch.setattr(seams, "converge_prettier", recorder)
    return recorder


def _write(workspace: str, rel: str, content: str) -> None:
    os.makedirs(os.path.dirname(os.path.join(workspace, rel)), exist_ok=True)
    with open(os.path.join(workspace, rel), "w") as f:
        f.write(content)


def _agent_commits(workspace: str, message: str) -> None:
    checked_git(workspace, "add", "-A")
    checked_git(workspace, "-c", "user.name=agent", "-c", "user.email=agent@example.com", "commit", "-q", "-m", message)


def _code_change(workspace: str) -> None:
    with open(os.path.join(workspace, "src/codebase.py"), "a") as f:
        f.write("def added(): pass\n")


def _notes_rel(notes_path: str, workspace: str) -> str:
    return os.path.relpath(notes_path, workspace)


def _committed_notes_turn(notes: str):
    def turn(workspace: str, notes_path: str) -> None:
        _code_change(workspace)
        _write(workspace, _notes_rel(notes_path, workspace), notes)
        _agent_commits(workspace, "step 1: implement and record notes")

    return turn


def _uncommitted_notes_turn(workspace: str, notes_path: str) -> None:
    _code_change(workspace)
    _write(workspace, _notes_rel(notes_path, workspace), MISALIGNED_NOTES)


def _committed_notes(run: _Run) -> str:
    notes_rel = run.summary_row()["execution_notes"]
    return checked_git(run.workspace, "show", f"{run.exec_branch()}:{notes_rel}", strip=False)


def _run_with_real_notes_formatter(tmp_path: Path, turn: Any) -> _Run:
    run = _Run(tmp_path)
    run.notes_formatter = format_execution_notes
    code, _out, _err = run.main(turn)
    assert code is None
    return run


@pytest.mark.usefixtures("pinned_prettier")
def test_notes_the_agent_already_committed_are_committed_prettier_clean(
    tmp_path: Path, repository_prettier: RepositoryPrettierStandIn, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(execution_notes_format, "format_plan_artifact", unchanged_fences)
    run = _run_with_real_notes_formatter(tmp_path, _committed_notes_turn(MISALIGNED_NOTES))

    committed = _committed_notes(run)
    assert committed == REPOSITORY_PRETTIER_NOTES
    assert passes_repository_prettier_check(committed)
    assert run.summary_row()["status"] == "success"
    assert {argv[3] for argv, _ in repository_prettier.calls} == {"--write", "--check"}


@pytest.mark.usefixtures("pinned_prettier")
def test_uncommitted_notes_are_committed_prettier_clean(
    tmp_path: Path, repository_prettier: RepositoryPrettierStandIn, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(execution_notes_format, "format_plan_artifact", unchanged_fences)
    run = _run_with_real_notes_formatter(tmp_path, _uncommitted_notes_turn)

    assert passes_repository_prettier_check(_committed_notes(run))


def _both_sources_turn(workspace: str, notes_path: str) -> None:
    _code_change(workspace)
    _write(workspace, COMMITTED_DOC, "# Committed\n")
    _write(workspace, DELETED_DOC, "# Deleted\n")
    _agent_commits(workspace, "step 1: add docs")
    os.remove(os.path.join(workspace, DELETED_DOC))
    _agent_commits(workspace, "step 2: drop a doc")
    _write(workspace, WORKTREE_DOC, "# Worktree\n")
    _write(workspace, _notes_rel(notes_path, workspace), MISALIGNED_NOTES)
    _agent_commits(workspace, "step 3: notes")
    _write(workspace, WORKTREE_DOC, "# Worktree only\n")


def test_committed_and_worktree_markdown_go_to_the_pinned_pass_and_notes_to_the_notes_formatter(
    tmp_path: Path, pinned_prettier: _ConvergeRecorder
) -> None:
    run = _Run(tmp_path)
    code, _out, _err = run.main(_both_sources_turn)

    assert code is None
    assert sorted(pinned_prettier.files) == [COMMITTED_DOC, WORKTREE_DOC]
    notes_rel = run.summary_row()["execution_notes"]
    run.notes_formatter.assert_called_once_with(notes_rel, run.workspace)


def test_committed_markdown_skips_files_deleted_since_the_base(tmp_path: Path) -> None:
    checked_git(str(tmp_path), "init", "-q", "-b", "main")
    _write(str(tmp_path), "kept.md", "# Kept\n")
    _write(str(tmp_path), "gone.md", "# Gone\n")
    _agent_commits(str(tmp_path), "base")
    base = checked_git(str(tmp_path), "rev-parse", "HEAD")
    os.remove(tmp_path / "gone.md")
    _write(str(tmp_path), "kept.md", "# Kept, edited\n")
    _write(str(tmp_path), "added.md", "# Added\n")
    _write(str(tmp_path), "code.py", "X = 1\n")
    _agent_commits(str(tmp_path), "agent")
    repo = GitRepository(tmp_path)

    assert sorted(markdown_to_format(repo, base)) == ["added.md", "kept.md"]
    assert markdown_to_format(repo, None) == []

    _write(str(tmp_path), "kept.md", "# Kept, edited again\n")

    assert sorted(markdown_to_format(repo, base)) == ["added.md", "kept.md"]
    assert markdown_to_format(repo, None) == ["kept.md"]


def _ruff_available() -> bool:
    return bool(shutil.which("ruff") or shutil.which("uv"))


def _passes_committed_ruff_check(run: _Run, committed: str, notes_rel: str) -> bool:
    check_dir = os.path.join(run.root, "committed")
    _write(check_dir, notes_rel, committed)
    if shutil.which("ruff"):
        return passes_ruff_format_check(notes_rel, Path(check_dir))
    check = subprocess.run(
        ["uv", "run", "--frozen", "ruff", "format", "--preview", "--check", notes_rel],
        cwd=check_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    return check.returncode == 0


def _prettier_leaves_notes_alone(mode: str, notes_rel: str, _repo_dir: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["npx", "--yes", "prettier", mode, notes_rel], 0, stdout="", stderr="")


@pytest.mark.skipif(not _ruff_available(), reason="neither ruff nor uv is on PATH")
@pytest.mark.usefixtures("pinned_prettier")
def test_notes_with_an_overlong_python_fence_are_committed_with_the_fence_formatted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(execution_notes_format, "_repository_prettier", _prettier_leaves_notes_alone)
    notes = "# Execution Record: E-test\n\n## Sketch\n\n" + python_fence(OVERLONG_STATEMENT)
    run = _run_with_real_notes_formatter(tmp_path, _committed_notes_turn(notes))

    committed = _committed_notes(run)
    assert committed != notes
    assert _passes_committed_ruff_check(run, committed, run.summary_row()["execution_notes"])


@pytest.mark.usefixtures("pinned_prettier")
@pytest.mark.parametrize("failure", ["npx_missing", "write_fails"])
def test_a_failing_notes_formatter_warns_once_and_the_execution_still_commits(
    tmp_path: Path,
    repository_prettier: RepositoryPrettierStandIn,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    monkeypatch.setattr(execution_notes_format, "format_plan_artifact", unchanged_fences)
    if failure == "npx_missing":
        monkeypatch.setattr(execution_notes_format, "resolve_prettier_command", lambda _repo_dir: None)
    else:
        repository_prettier.write_returncode = 2
    with caplog.at_level(logging.WARNING, logger=execution_notes_format.logger.name):
        run = _run_with_real_notes_formatter(tmp_path, _committed_notes_turn(MISALIGNED_NOTES))

    notes_rel = run.summary_row()["execution_notes"]
    warnings = [r.message for r in caplog.records if r.name == execution_notes_format.logger.name]
    assert len(warnings) == 1
    assert notes_rel in warnings[0]
    assert run.summary_row()["status"] == "success"
    assert run.subjects()[0].startswith("execute: E-<id> completed")
