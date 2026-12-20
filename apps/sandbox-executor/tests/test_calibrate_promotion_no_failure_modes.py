from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from sandbox_executor.flow.calibrate_promotion import _commit_stage5_promoted_artifacts
from sandbox_executor.flow.context import FlowContext

from scripts.check_no_flow_failure_modes import check_no_added_failure_modes, main

CALIBRATED_BRANCH = "I-1-x/P-2-y/E-3-z/calibrated"
FAILURE_MODE_REL = "holon-knowledge/kb/failure_modes/KB-failure-34da5cc5f2b1c0b9.json"
PREEXISTING_FAILURE_MODE_REL = "holon-knowledge/kb/failure_modes/KB-failure-existing.json"
WISDOM_REL = "holon-knowledge/wisdom/wisdom-entry.json"
PROMOTED_COMMIT_SUBJECT = "chore(calibration): record stage 5 promoted knowledge and wisdom"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _init_repo(repo: Path, *, with_preexisting_failure_mode: bool = False) -> str:
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    if with_preexisting_failure_mode:
        existing = repo / PREEXISTING_FAILURE_MODE_REL
        existing.parent.mkdir(parents=True, exist_ok=True)
        existing.write_text('{"kb_id": "KB-failure-existing"}\n', encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    base_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", CALIBRATED_BRANCH)
    return base_sha


def _write_rel(repo: Path, rel_path: str, content: str) -> None:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _stage5_context(repo: Path) -> FlowContext:
    return FlowContext(
        repo_dir=str(repo),
        calibrated_branch=CALIBRATED_BRANCH,
        dry_run=False,
        skip_push=True,
    )


def test_commit_stage5_excludes_failure_modes_and_commits_wisdom(tmp_path: Path) -> None:
    base_sha = _init_repo(tmp_path)
    _write_rel(tmp_path, FAILURE_MODE_REL, '{"kb_id": "KB-failure-34da5cc5f2b1c0b9"}\n')
    _write_rel(tmp_path, WISDOM_REL, '{"wisdom_id": "W-1"}\n')

    _commit_stage5_promoted_artifacts(_stage5_context(tmp_path), str(tmp_path), promoted_count=2)

    subjects = _git(tmp_path, "log", "--format=%s", f"{base_sha}..HEAD").splitlines()
    assert subjects == [PROMOTED_COMMIT_SUBJECT]
    committed_files = _git(tmp_path, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert committed_files == [WISDOM_REL]
    tree_files = _git(tmp_path, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
    assert FAILURE_MODE_REL not in tree_files
    assert _git(tmp_path, "diff", "--cached", "--name-only") == ""


def test_commit_stage5_creates_no_commit_when_only_failure_modes_exist(tmp_path: Path) -> None:
    base_sha = _init_repo(tmp_path)
    _write_rel(tmp_path, FAILURE_MODE_REL, '{"kb_id": "KB-failure-34da5cc5f2b1c0b9"}\n')

    _commit_stage5_promoted_artifacts(_stage5_context(tmp_path), str(tmp_path), promoted_count=1)

    assert _git(tmp_path, "rev-parse", "HEAD") == base_sha
    assert _git(tmp_path, "diff", "--cached", "--name-only") == ""


def test_check_no_flow_failure_modes_fails_when_pr_adds_failure_mode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base_sha = _init_repo(tmp_path)
    _write_rel(tmp_path, FAILURE_MODE_REL, '{"kb_id": "KB-failure-34da5cc5f2b1c0b9"}\n')
    _git(tmp_path, "add", FAILURE_MODE_REL)
    _git(tmp_path, "commit", "-q", "-m", "add failure mode")
    head_sha = _git(tmp_path, "rev-parse", "HEAD")

    assert check_no_added_failure_modes(base_sha, head_sha, repo=tmp_path) == [FAILURE_MODE_REL]

    exit_code = main(["--repo", str(tmp_path), "--base", base_sha, "--head", head_sha])
    captured = capsys.readouterr()

    assert exit_code == 1
    assert FAILURE_MODE_REL in captured.err


def test_check_no_flow_failure_modes_passes_when_no_failure_modes_added(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base_sha = _init_repo(tmp_path, with_preexisting_failure_mode=True)
    _write_rel(tmp_path, WISDOM_REL, '{"wisdom_id": "W-1"}\n')
    _write_rel(tmp_path, "src/module.py", "VALUE = 1\n")
    _git(tmp_path, "add", WISDOM_REL, "src/module.py")
    _git(tmp_path, "commit", "-q", "-m", "add wisdom and code")
    head_sha = _git(tmp_path, "rev-parse", "HEAD")

    assert check_no_added_failure_modes(base_sha, head_sha, repo=tmp_path) == []

    exit_code = main(["--repo", str(tmp_path), "--base", base_sha, "--head", head_sha])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert captured.err == ""


def test_check_no_flow_failure_modes_ignores_failure_mode_deleted_on_diverged_base(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_repo(tmp_path, with_preexisting_failure_mode=True)
    _write_rel(tmp_path, WISDOM_REL, '{"wisdom_id": "W-1"}\n')
    _git(tmp_path, "add", WISDOM_REL)
    _git(tmp_path, "commit", "-q", "-m", "pr adds wisdom")
    head_sha = _git(tmp_path, "rev-parse", "HEAD")

    _git(tmp_path, "checkout", "-q", "main")
    _git(tmp_path, "rm", "-q", PREEXISTING_FAILURE_MODE_REL)
    _git(tmp_path, "commit", "-q", "-m", "main deletes preexisting failure mode")
    diverged_base_sha = _git(tmp_path, "rev-parse", "HEAD")

    assert check_no_added_failure_modes(diverged_base_sha, head_sha, repo=tmp_path) == []

    exit_code = main(["--repo", str(tmp_path), "--base", diverged_base_sha, "--head", head_sha])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert captured.err == ""


def test_check_no_flow_failure_modes_exits_2_on_invalid_git_ref(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base_sha = _init_repo(tmp_path)

    exit_code = main(["--repo", str(tmp_path), "--base", base_sha, "--head", "nonexistent-ref"])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert captured.err != ""
