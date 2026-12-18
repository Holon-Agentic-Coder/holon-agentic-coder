from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.flow import FlowContext, calibrate_rebuild
from sandbox_executor.flow.calibrate_rebuild import CalibrationSyncError, _replace_remote_branch

EXEC = "I-1-root--1-child/P-2-ab12cd34-a-m/E-3-ef56ab78-a-m/_"
CALIBRATED = "I-1-root--1-child/P-2-ab12cd34-a-m/E-3-ef56ab78-a-m/calibrated"
LEASE_SHA = "a" * 40
START_SHA = "b" * 40
REFSPEC = f"{START_SHA}:refs/heads/{CALIBRATED}"


def recorded_run_git(ancestor_code: int, push_code: int = 0, push_stderr: str = "") -> tuple[list[list[str]], object]:
    calls: list[list[str]] = []

    def run(args, **_kwargs):
        calls.append(list(args))
        if args[:1] == ["merge-base"]:
            return SimpleNamespace(returncode=ancestor_code, stdout="", stderr="")
        if args[:1] == ["push"]:
            return SimpleNamespace(returncode=push_code, stdout="", stderr=push_stderr)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return calls, run


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def push_call(calls: list[list[str]]) -> list[str]:
    return next(call for call in calls if call[:1] == ["push"])


def test_descending_head_is_pushed_without_force_or_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, run = recorded_run_git(ancestor_code=0)
    monkeypatch.setattr(calibrate_rebuild, "run_git", run)
    ctx = FlowContext(target_worktree="/repo", execution_branch=EXEC)
    _replace_remote_branch(ctx, CALIBRATED, START_SHA, LEASE_SHA)
    push = push_call(calls)
    assert not any(arg.startswith("--force") for arg in push)
    assert push[-1] == REFSPEC
    assert "origin" in push


def test_non_descending_head_keeps_the_explicit_lease_push(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, run = recorded_run_git(ancestor_code=1)
    monkeypatch.setattr(calibrate_rebuild, "run_git", run)
    ctx = FlowContext(target_worktree="/repo", execution_branch=EXEC)
    _replace_remote_branch(ctx, CALIBRATED, START_SHA, LEASE_SHA)
    push = push_call(calls)
    assert f"--force-with-lease=refs/heads/{CALIBRATED}:{LEASE_SHA}" in push


def test_failed_fast_forward_push_still_raises_calibration_sync_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = recorded_run_git(ancestor_code=0, push_code=1, push_stderr="rejected")
    monkeypatch.setattr(calibrate_rebuild, "run_git", run)
    ctx = FlowContext(target_worktree="/repo", execution_branch=EXEC)
    with pytest.raises(CalibrationSyncError) as excinfo:
        _replace_remote_branch(ctx, CALIBRATED, START_SHA, LEASE_SHA)
    assert LEASE_SHA[:12] in str(excinfo.value)


def test_descending_head_push_succeeds_against_a_real_bare_remote(tmp_path: Path) -> None:
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    host = tmp_path / "host"
    git(tmp_path, "clone", "-q", str(origin), str(host))
    # why: the commits below must not depend on any ambient or suite-level git identity to exist
    git(host, "config", "user.name", "Holon Test")
    git(host, "config", "user.email", "test@holon.invalid")
    git(host, "config", "commit.gpgsign", "false")
    git(host, "checkout", "-qb", EXEC)
    git(host, "commit", "-q", "--allow-empty", "-m", "commit A")
    commit_a = git(host, "rev-parse", "HEAD")
    # why: the module pushes the qualified refs/heads name, so the remote ref must be seeded with the same name
    git(host, "push", "-q", "origin", f"{commit_a}:refs/heads/{CALIBRATED}")
    git(host, "commit", "-q", "--allow-empty", "-m", "commit B")
    commit_b = git(host, "rev-parse", "HEAD")
    ctx = FlowContext(target_worktree=str(host), execution_branch=EXEC)
    _replace_remote_branch(ctx, CALIBRATED, commit_b, commit_a)
    remote_sha = git(host, "ls-remote", "--refs", str(origin), f"refs/heads/{CALIBRATED}").split()[0]
    assert remote_sha == commit_b
