from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext, calibrate_sync, host_remote
from sandbox_executor.flow.calibrate_sync import publish_calibration

BRANCH = "I-1-retry/P-2-agent-model/E-3-agent-model/_"
CALIBRATED = f"{BRANCH}calibrated"
MACOS_DNS_FAILURE = "ssh: Could not resolve hostname github.com: nodename nor servname provided, or not known"
NON_FAST_FORWARD = f" ! [rejected]        {BRANCH} -> {BRANCH} (non-fast-forward)"
TRANSIENT_LINE = "failed due to transient infrastructure"
PUSH_CALIBRATED = ["push", "-u", "origin", CALIBRATED]
PUSH_BRANCH = ["push", "origin", BRANCH]
CHECKOUT = ["checkout", BRANCH]
MERGE = ["merge", "--ff-only", f"refs/heads/{CALIBRATED}"]


class _ScopedTime:
    # why: patching host_remote.time instead of time.sleep avoids leaking into subprocess, threading and ledger locks
    def __init__(self, sleep):
        self.sleep = sleep

    def __getattr__(self, name):
        return getattr(time, name)


class _ScriptedGit:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.failures: dict[tuple[str, ...], list[str]] = {}

    def fail(self, argv: list[str], *stderrs: str) -> None:
        self.failures[tuple(argv)] = list(stderrs)

    def __call__(
        self, args: list[str], cwd: str | None = None, check: bool = False
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        pending = self.failures.get(tuple(args), [])
        if pending:
            return subprocess.CompletedProcess(args, 1, "", pending.pop(0))
        return subprocess.CompletedProcess(args, 0, "", "")


@pytest.fixture
def git(monkeypatch: pytest.MonkeyPatch) -> _ScriptedGit:
    scripted = _ScriptedGit()
    monkeypatch.setattr(calibrate_sync, "run_git", scripted)
    return scripted


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(host_remote, "time", _ScopedTime(recorded.append))
    return recorded


def _context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pr_state: str = "OPEN") -> FlowContext:
    monkeypatch.setattr(calibrate_sync, "_read_pr_state", lambda _context: (pr_state, 573))
    context = FlowContext(
        repo_dir=str(tmp_path),
        intent_data={"slug": "retry", "goal": "Stage 5 push retry", "target_branch": "main"},
        execution_branch=BRANCH,
    )
    context.calibrated_branch = CALIBRATED
    return context


def _transient_lines(context: FlowContext) -> list[str]:
    return [line for line in context.logs if TRANSIENT_LINE in line]


def test_a_dns_failure_on_the_execution_branch_push_is_retried_once(tmp_path, monkeypatch, git, sleeps):
    context = _context(tmp_path, monkeypatch)
    git.fail(PUSH_BRANCH, MACOS_DNS_FAILURE)

    assert publish_calibration(context) is True

    assert git.calls == [PUSH_CALIBRATED, CHECKOUT, MERGE, PUSH_BRANCH, PUSH_BRANCH]
    assert sleeps == [5.0]
    expected = (
        f"host git push origin {BRANCH} failed due to transient infrastructure on attempt 1 of 6 "
        f"(next wait 5s): {MACOS_DNS_FAILURE}"
    )
    lines = _transient_lines(context)
    assert len(lines) == 1
    assert lines[0].endswith(expected)


def test_two_dns_failures_on_the_calibrated_push_are_retried_before_the_checkout(tmp_path, monkeypatch, git, sleeps):
    context = _context(tmp_path, monkeypatch)
    git.fail(PUSH_CALIBRATED, MACOS_DNS_FAILURE, MACOS_DNS_FAILURE)

    assert publish_calibration(context) is True

    assert git.calls == [PUSH_CALIBRATED, PUSH_CALIBRATED, PUSH_CALIBRATED, CHECKOUT, MERGE, PUSH_BRANCH]
    assert sleeps == [5.0, 10.0]
    assert len(_transient_lines(context)) == 2


def test_a_merged_pr_retries_its_calibrated_push(tmp_path, monkeypatch, git, sleeps):
    context = _context(tmp_path, monkeypatch, pr_state="MERGED")
    git.fail(PUSH_CALIBRATED, MACOS_DNS_FAILURE)

    assert publish_calibration(context) is True

    assert git.calls == [PUSH_CALIBRATED, PUSH_CALIBRATED]
    assert sleeps == [5.0]
    assert len(_transient_lines(context)) == 1


def test_a_network_that_never_returns_gives_up_after_six_execution_branch_pushes(tmp_path, monkeypatch, git, sleeps):
    context = _context(tmp_path, monkeypatch)
    git.fail(PUSH_BRANCH, *[MACOS_DNS_FAILURE] * 6)

    assert publish_calibration(context) is False

    assert git.calls == [PUSH_CALIBRATED, CHECKOUT, MERGE, *[PUSH_BRANCH] * 6]
    assert sleeps == [5.0, 10.0, 20.0, 40.0, 45.0]
    lines = _transient_lines(context)
    assert len(lines) == 5
    for attempt, line in enumerate(lines, start=1):
        assert f"on attempt {attempt} of 6" in line


def test_a_non_fast_forward_rejection_is_not_retried(tmp_path, monkeypatch, git, sleeps):
    context = _context(tmp_path, monkeypatch)
    git.fail(PUSH_BRANCH, NON_FAST_FORWARD)

    assert publish_calibration(context) is False

    assert git.calls == [PUSH_CALIBRATED, CHECKOUT, MERGE, PUSH_BRANCH]
    assert sleeps == []
    assert _transient_lines(context) == []


def test_skip_push_makes_no_push(tmp_path, monkeypatch, git, sleeps):
    context = _context(tmp_path, monkeypatch)
    context.skip_push = True

    assert publish_calibration(context) is False

    assert [call for call in git.calls if call[0] == "push"] == []
    assert sleeps == []
