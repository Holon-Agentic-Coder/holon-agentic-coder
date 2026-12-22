from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import host_remote
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.stage5_test_failure import record_stage5_test_failure

from tests.shallow_wrapper_helpers import checked_git

HOST_REMOTE = "sandbox_executor.flow.host_remote"
BRANCH = "I-1-demo/P-2-CLA-CO5.5/E-3-CLA-CO5.5/_"
FINAL = "b" * 40
DNS_FAILURE = "ssh: Could not resolve hostname github.com: Temporary failure in name resolution"
NON_FAST_FORWARD = f"! [rejected] {BRANCH} -> {BRANCH} (non-fast-forward)\nerror: failed to push some refs"
ROW_SUBJECT = "chore(calibration): record stage 5 test failure"
CI_LOG = (
    "unit-tests\tRun tests\t2026-11-27T01:02:03.1234567Z "
    "FAILED tests/test_demo.py::test_alpha - AssertionError: assert 2 == 3\n"
)


@pytest.fixture
def repo_with_origin(tmp_path: Path) -> tuple[Path, Path]:
    remote, repo = tmp_path / "remote.git", tmp_path / "repo"
    checked_git(tmp_path, "init", "--bare", "-q", str(remote))
    checked_git(tmp_path, "init", "-q", "-b", BRANCH, str(repo))
    for key, value in (("user.name", "t"), ("user.email", "t@example.com"), ("commit.gpgsign", "false")):
        checked_git(repo, "config", key, value)
    checked_git(repo, "remote", "add", "origin", str(remote))
    checked_git(repo, "commit", "-q", "--allow-empty", "-m", "init")
    checked_git(repo, "push", "-q", "origin", BRANCH)
    return repo, remote


@pytest.fixture
def context(repo_with_origin: tuple[Path, Path]) -> FlowContext:
    repo, _ = repo_with_origin
    return FlowContext(target_worktree=str(repo), execution_branch=BRANCH, token_reduce=False, agent="a", model="m")


# why: a global time.sleep patch leaks into subprocess, threading and the ledger lock process-wide
class _RecordingTime:
    def __init__(self) -> None:
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


def _record_sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recording_time = _RecordingTime()
    monkeypatch.setattr(f"{HOST_REMOTE}.time", recording_time)
    return recording_time.sleeps


def _fail_first_pushes(monkeypatch: pytest.MonkeyPatch, count: int, stderr: str) -> list[list[str]]:
    real_run_git = host_remote.run_git
    pushes: list[list[str]] = []

    def run_git_failing_first_pushes(argv: list[str], *args: Any, **kwargs: Any) -> Any:
        if argv[0] != "push":
            return real_run_git(argv, *args, **kwargs)
        pushes.append(argv)
        if len(pushes) <= count:
            return subprocess.CompletedProcess(["git", *argv], 128, "", stderr)
        return real_run_git(argv, *args, **kwargs)

    monkeypatch.setattr(f"{HOST_REMOTE}.run_git", run_git_failing_first_pushes)
    return pushes


def _transient_lines(context: FlowContext) -> int:
    return sum("transient infrastructure" in line for line in context.logs)


def test_one_dns_failure_is_retried_after_5s_and_the_row_reaches_origin(
    context: FlowContext, repo_with_origin: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, remote = repo_with_origin
    sleeps = _record_sleeps(monkeypatch)
    pushes = _fail_first_pushes(monkeypatch, 1, DNS_FAILURE)

    record = record_stage5_test_failure(context, FINAL, CI_LOG)

    assert record is not None
    assert len(pushes) == 2
    assert sleeps == [5.0]
    assert record["pushed"] is True
    assert (
        checked_git(repo, "rev-parse", "HEAD") == checked_git(remote, "rev-parse", BRANCH) == record["head_after_push"]
    )
    assert _transient_lines(context) == 1
    assert checked_git(repo, "status", "--porcelain") == ""


def test_six_dns_failures_exhaust_the_schedule_and_keep_the_row_committed_locally(
    context: FlowContext, repo_with_origin: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, remote = repo_with_origin
    origin_before = checked_git(remote, "rev-parse", BRANCH)
    sleeps = _record_sleeps(monkeypatch)
    pushes = _fail_first_pushes(monkeypatch, 6, DNS_FAILURE)

    record = record_stage5_test_failure(context, FINAL, CI_LOG)

    assert record is not None
    assert len(pushes) == 6
    assert sleeps == [5.0, 10.0, 20.0, 40.0, 45.0]
    assert record["pushed"] is False
    assert record["head_after_push"] is None
    assert _transient_lines(context) == 6
    assert checked_git(remote, "rev-parse", BRANCH) == origin_before
    assert checked_git(repo, "rev-parse", "HEAD") != origin_before
    assert checked_git(repo, "log", "-1", "--format=%s") == ROW_SUBJECT
    assert checked_git(repo, "status", "--porcelain") == ""


def test_non_fast_forward_rejection_is_pushed_once_without_waiting(
    context: FlowContext, repo_with_origin: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, remote = repo_with_origin
    origin_before = checked_git(remote, "rev-parse", BRANCH)
    sleeps = _record_sleeps(monkeypatch)
    pushes = _fail_first_pushes(monkeypatch, 1, NON_FAST_FORWARD)

    record = record_stage5_test_failure(context, FINAL, CI_LOG)

    assert record is not None
    assert len(pushes) == 1
    assert sleeps == []
    assert _transient_lines(context) == 0
    assert record["pushed"] is False
    assert record["head_after_push"] is None
    assert checked_git(remote, "rev-parse", BRANCH) == origin_before
