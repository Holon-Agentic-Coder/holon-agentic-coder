from __future__ import annotations

import logging
import subprocess
from pathlib import Path

import pytest

from sandbox_executor import review_ensemble_packing as packing
from sandbox_executor.git import GitCommandError, run_git


def _git(repo: Path, *args: str, input_text: str | None = None) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        input=input_text,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _init_repo(repo: Path, commits: int = 4) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "--initial-branch=main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    for idx in range(commits):
        path = repo / f"file_{idx}.txt"
        path.write_text(f"content {idx}\n", encoding="utf-8")
        _git(repo, "add", f"file_{idx}.txt")
        _git(repo, "commit", "-m", f"commit {idx}")


def _all_objects(repo: Path) -> set[str]:
    output = _git(repo, "cat-file", "--batch-check", "--batch-all-objects")
    return {line for line in output.splitlines() if line}


def test_pack_skips_when_loose_objects_at_or_below_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo, commits=2)
    loose = packing.count_loose_objects(str(repo))
    assert loose > 0

    calls: list[list[str]] = []
    real_run_git = run_git

    def spy_run_git(args: list[str], **kwargs):
        calls.append(args)
        return real_run_git(args, **kwargs)

    monkeypatch.setattr(packing, "run_git", spy_run_git)

    assert packing.pack_loose_objects_if_needed(str(repo), threshold=loose) is False
    assert ["count-objects"] in calls
    assert not any(cmd and cmd[0] == "repack" for cmd in calls)


def test_pack_reduces_loose_objects_and_preserves_every_object_including_unreachable(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo, commits=4)

    unreachable_blob = _git(repo, "hash-object", "-w", "--stdin", input_text="unreachable blob data\n")
    tree_sha = _git(repo, "rev-parse", "HEAD^{tree}")
    unreachable_commit = _git(repo, "commit-tree", tree_sha, "-m", "unreachable commit")

    objects_before = _all_objects(repo)
    assert any(line.startswith(unreachable_blob) for line in objects_before)
    assert any(line.startswith(unreachable_commit) for line in objects_before)

    loose_before = packing.count_loose_objects(str(repo))
    assert loose_before > 5

    copy_dir = tmp_path / "shared_copy"
    _git(tmp_path, "clone", "--shared", str(repo), str(copy_dir))

    with caplog.at_level(logging.INFO, logger=packing.__name__):
        packed = packing.pack_loose_objects_if_needed(str(repo), threshold=2)

    assert packed is True
    loose_after = packing.count_loose_objects(str(repo))
    assert loose_after < loose_before

    objects_after = _all_objects(repo)
    assert objects_after == objects_before
    assert _git(repo, "cat-file", "-p", unreachable_blob) == "unreachable blob data"
    assert "unreachable commit" in _git(repo, "cat-file", "-p", unreachable_commit)

    assert _git(copy_dir, "log", "-n", "1", "--format=%s") == "commit 3"
    assert "content 3" in _git(copy_dir, "show", "HEAD:file_3.txt")
    assert _git(copy_dir, "diff", "HEAD~1", "HEAD", "--name-only") == "file_3.txt"
    assert any("Packed" in record.message and "loose objects" in record.message for record in caplog.records)


def test_pack_logs_and_ignores_git_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo, commits=3)
    real_run_git = run_git

    def failing_run_git(args: list[str], **kwargs):
        if args and args[0] == "repack":
            raise GitCommandError(128, "repack -d -q", "simulated lock failure")
        return real_run_git(args, **kwargs)

    monkeypatch.setattr(packing, "run_git", failing_run_git)

    with caplog.at_level(logging.WARNING, logger=packing.__name__):
        assert packing.pack_loose_objects_if_needed(str(repo), threshold=1) is False

    assert any("GitCommandError" in record.message for record in caplog.records)


def test_pack_logs_and_ignores_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo, commits=3)
    real_run_git = run_git

    def timing_out_run_git(args: list[str], **kwargs):
        if args and args[0] == "repack":
            raise TimeoutError("Git command timed out after 120s: git repack -d -q")
        return real_run_git(args, **kwargs)

    monkeypatch.setattr(packing, "run_git", timing_out_run_git)

    with caplog.at_level(logging.WARNING, logger=packing.__name__):
        assert packing.pack_loose_objects_if_needed(str(repo), threshold=1) is False

    assert any("TimeoutError" in record.message for record in caplog.records)
