from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint import execution_workspace
from sandbox_executor.entrypoint.execution_workspace import (
    start_branch_from_host_fetch,
    unstage_sidecar_scratch,
    validate_mounted_workspace,
)
from sandbox_executor.entrypoint.review_loop_commit import CommitCallbacks, _stage_and_commit_resolution
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.partial_salvage import SalvageResult, _commit_leftovers, _status_paths, salvage_leftovers
from sandbox_executor.git import GitRepository
from sandbox_executor.review_report_dispositions import FindingDisposition

from tests.process_helpers import checked_git

_PLAN_PREFIX = "I-1-x/P-2-claude-agent-claude-opus-5-5"
_PLAN = f"{_PLAN_PREFIX}/_"
_EXEC_ID = "E-100-claude-agent-claude-opus-5-5"
_EXEC_BRANCH = f"{_PLAN_PREFIX}/{_EXEC_ID}/_"
_FAILURE_MODES = "holon-knowledge/kb/failure_modes"
_SEED = f"{_FAILURE_MODES}/KB-failure-seed.json"
_LEFTOVER = f"{_FAILURE_MODES}/KB-failure-0a1b2c3d.json"
_SECOND_LEFTOVER = f"{_FAILURE_MODES}/KB-failure-env-registry-runtime-drift.json"
_LEFTOVER_BYTES = '{"id": "KB-failure-0a1b2c3d"}\n'
_LEDGERS = (
    "holon-knowledge/ledger/intents.jsonl",
    "holon-knowledge/ledger/plans.jsonl",
    "holon-knowledge/ledger/executions.jsonl",
)


def _isolate_git_identity(monkeypatch: pytest.MonkeyPatch, config_dir: Path) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config_dir / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Holon Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@holon.com")


def _write(repo: Path, rel_path: str, text: str = _LEFTOVER_BYTES) -> None:
    path = repo / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _build_template(root: Path, tracked: tuple[str, ...]) -> Path:
    with pytest.MonkeyPatch.context() as mp:
        _isolate_git_identity(mp, root)
        repo = root / "repo"
        for rel_path in ("README.md", "src/app.py", *tracked):
            _write(repo, rel_path, "seed\n")
        checked_git(root, "init", "-q", "-b", "main", str(repo))
        checked_git(repo, "add", "-A")
        checked_git(repo, "commit", "-q", "-m", "seed")
        checked_git(repo, "branch", _PLAN)
        checked_git(repo, "checkout", "-q", "-b", _EXEC_BRANCH)
    return repo


@pytest.fixture(scope="module")
def knowledge_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _build_template(tmp_path_factory.mktemp("failure-modes-tracked"), (_SEED, *_LEDGERS))


@pytest.fixture(scope="module")
def bare_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _build_template(tmp_path_factory.mktemp("failure-modes-untracked-dir"), ())


def _copy(template: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _isolate_git_identity(monkeypatch, tmp_path)
    copy = tmp_path / "repo"
    shutil.copytree(template, copy, symlinks=True)
    return copy.resolve()


@pytest.fixture
def repo(knowledge_template: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return _copy(knowledge_template, tmp_path, monkeypatch)


@pytest.fixture
def bare_repo(bare_template: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return _copy(bare_template, tmp_path, monkeypatch)


def _plan_tip(repo: Path) -> str:
    return checked_git(repo, "rev-parse", f"refs/heads/{_PLAN}")


def _assert_kept_untracked(repo: Path, *rel_paths: str) -> None:
    committed = checked_git(repo, "log", "--all", "--name-only", "--format=").splitlines()
    status = checked_git(repo, "status", "--porcelain", "--untracked-files=all").splitlines()
    for rel_path in rel_paths:
        assert (repo / rel_path).read_text(encoding="utf-8") == _LEFTOVER_BYTES
        assert rel_path not in committed
        assert f"?? {rel_path}" in status


def test_two_untracked_failure_mode_files_are_accepted_and_kept(repo: Path) -> None:
    _write(repo, _LEFTOVER)
    _write(repo, _SECOND_LEFTOVER)

    assert validate_mounted_workspace(GitRepository(repo), str(repo), _PLAN) == _plan_tip(repo)
    _assert_kept_untracked(repo, _LEFTOVER, _SECOND_LEFTOVER)


def test_leftovers_beside_a_plan_directory_and_dirty_engine_ledgers_are_accepted(repo: Path) -> None:
    _write(repo, _LEFTOVER)
    _write(repo, "plans/I-1-x/P-1.md", "aborted plan\n")
    _write(repo, _LEDGERS[0], "seed\nrow\n")
    _write(repo, "holon-knowledge/ledger/pending/intents/I-1-x.jsonl", "row\n")

    assert validate_mounted_workspace(GitRepository(repo), str(repo), _PLAN) == _plan_tip(repo)
    _assert_kept_untracked(repo, _LEFTOVER)


def test_a_collapsed_untracked_knowledge_directory_of_leftovers_is_accepted(bare_repo: Path) -> None:
    _write(bare_repo, _LEFTOVER)
    _write(bare_repo, _SECOND_LEFTOVER)

    assert checked_git(bare_repo, "status", "--porcelain") == "?? holon-knowledge/"
    assert validate_mounted_workspace(GitRepository(bare_repo), str(bare_repo), _PLAN) == _plan_tip(bare_repo)
    _assert_kept_untracked(bare_repo, _LEFTOVER, _SECOND_LEFTOVER)


def test_the_next_child_branch_keeps_the_leftovers(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(repo, _LEFTOVER)
    monkeypatch.setattr(execution_workspace, "SANDBOX_WORKSPACE_MOUNT", str(repo))
    monkeypatch.setenv("HOLON_TARGET_WORKTREE", str(repo))

    start_branch_from_host_fetch(GitRepository(repo), str(repo), _PLAN, f"{_PLAN_PREFIX}/P-3-next/_")

    assert checked_git(repo, "symbolic-ref", "--short", "HEAD") == f"{_PLAN_PREFIX}/P-3-next/_"
    _assert_kept_untracked(repo, _LEFTOVER)


def test_the_executor_bulk_add_leaves_leftovers_out_of_the_commit(repo: Path) -> None:
    _write(repo, _LEFTOVER)
    _write(repo, "src/new_module.py", "value = 1\n")
    _write(repo, _SEED, "edited seed\n")
    git_repo = GitRepository(repo)

    git_repo.add(all_files=True)
    assert unstage_sidecar_scratch(git_repo) == []
    checked_git(repo, "commit", "-q", "-m", "execute: work")

    committed = checked_git(repo, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert sorted(committed) == sorted(["src/new_module.py", _SEED])
    _assert_kept_untracked(repo, _LEFTOVER)


def _flow_context(repo: Path) -> FlowContext:
    return FlowContext(
        repo_dir=str(repo), plan_branch=_PLAN, intent_data={"slug": "x"}, agent="claude-agent", model="claude-opus-5-5"
    )


def test_a_salvage_of_only_leftovers_commits_nothing_and_does_not_refuse(repo: Path) -> None:
    checked_git(repo, "checkout", "-q", _PLAN)
    _write(repo, _LEFTOVER)
    head = checked_git(repo, "rev-parse", "HEAD")

    assert _status_paths(str(repo)) == ([], [])
    assert salvage_leftovers(_flow_context(repo), _PLAN_PREFIX) == SalvageResult()
    assert checked_git(repo, "rev-parse", "HEAD") == head
    _assert_kept_untracked(repo, _LEFTOVER)


def test_a_mixed_salvage_commits_the_real_work_only(repo: Path) -> None:
    _write(repo, _LEFTOVER)
    _write(repo, "src/new_module.py", "value = 1\n")

    paths = _status_paths(str(repo), _EXEC_ID)
    assert paths == (["src/new_module.py"], [])
    sha = _commit_leftovers(str(repo), _PLAN, _EXEC_ID, paths)

    assert checked_git(repo, "show", "--name-only", "--format=", sha).splitlines() == ["src/new_module.py"]
    _assert_kept_untracked(repo, _LEFTOVER)


def _run_cmd(cmd: list[str], cwd: str, check: bool = False, **kwargs: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, check=check, text=True, capture_output=True, **kwargs)


def _checked(cmd: list[str], cwd: str, _stage: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, check=True, text=True, capture_output=True)


def test_the_resolver_commit_leaves_leftovers_out(repo: Path) -> None:
    _write(repo, _LEFTOVER)
    _write(repo, "src/app.py", "fixed\n")
    callbacks = CommitCallbacks(
        run_cmd=_run_cmd,
        verify_before_push=lambda _r, _i: (True, True, None),
        checked=_checked,
        restore_budget_config=lambda _r, _i: None,
        log_stderr=lambda _m: None,
    )
    applied = FindingDisposition(
        id="F1", severity="important", path="src/app.py", line=1, summary="fix", disposition="applied"
    )

    _, new_head, error = _stage_and_commit_resolution(str(repo), _EXEC_BRANCH, 1, (applied,), callbacks=callbacks)

    assert error is None
    assert checked_git(repo, "show", "--name-only", "--format=", new_head or "HEAD").splitlines() == ["src/app.py"]
    _assert_kept_untracked(repo, _LEFTOVER)


def _modify_tracked(repo: Path) -> None:
    _write(repo, _SEED, "edited\n")


def _stage_tracked(repo: Path) -> None:
    _write(repo, _SEED, "edited\n")
    checked_git(repo, "add", _SEED)


def _delete_tracked(repo: Path) -> None:
    (repo / _SEED).unlink()


def _rename_tracked(repo: Path) -> None:
    checked_git(repo, "mv", _SEED, f"{_FAILURE_MODES}/KB-failure-renamed.json")


def _untracked(rel_path: str) -> Any:
    return lambda repo: _write(repo, rel_path)


def _leftover_beside(rel_path: str) -> Any:
    def write_both(repo: Path) -> None:
        _write(repo, _LEFTOVER)
        _write(repo, rel_path)

    return write_both


@pytest.mark.parametrize(
    "make_dirty",
    [
        _modify_tracked,
        _stage_tracked,
        _delete_tracked,
        _rename_tracked,
        _untracked("KB-failure-x.json"),
        _untracked("holon-knowledge/kb/patterns/KB-failure-x.json"),
        _untracked(f"{_FAILURE_MODES}/notes.txt"),
        _untracked(f"{_FAILURE_MODES}/sub/KB-failure-x.json"),
        _untracked(f"{_FAILURE_MODES}/KB-failure-x.json.bak"),
        _untracked("src.py"),
        _leftover_beside("src.py"),
    ],
    ids=[
        "tracked-modified",
        "tracked-staged",
        "tracked-deleted",
        "tracked-renamed",
        "same-name-at-root",
        "same-name-in-patterns",
        "other-name-in-failure-modes",
        "subdirectory-in-failure-modes",
        "backup-suffix",
        "untracked-source",
        "foreign-file-beside-leftover",
    ],
)
def test_every_other_uncommitted_change_is_refused(repo: Path, make_dirty: Any) -> None:
    make_dirty(repo)

    with pytest.raises(RuntimeError, match="uncommitted changes"):
        validate_mounted_workspace(GitRepository(repo), str(repo), _PLAN)


def test_a_foreign_file_inside_a_collapsed_knowledge_directory_is_refused(bare_repo: Path) -> None:
    _write(bare_repo, _LEFTOVER)
    _write(bare_repo, "holon-knowledge/other.txt")

    with pytest.raises(RuntimeError, match="uncommitted changes"):
        validate_mounted_workspace(GitRepository(bare_repo), str(bare_repo), _PLAN)
