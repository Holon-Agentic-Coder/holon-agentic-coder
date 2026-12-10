from __future__ import annotations

import logging
import time
from typing import Any

import pytest
from sandbox_executor.flow.host_remote import HostRemoteError, push_commit
from sandbox_executor.flow.target_sync import sync_with_target
from sandbox_executor.flow.target_sync_result import SyncBoundary, SyncRequest, SyncResult
from sandbox_executor.ref_names import named_push_rejection

HOST_REMOTE = "sandbox_executor.flow.host_remote"
TARGET_SYNC = "sandbox_executor.flow.target_sync"
SOURCE_SHA = "a" * 40
BRANCH = "I-1-x/P-2-ANA-G4N/E-3-ANA-G4N/_"
DNS_FAILURE = "fatal: unable to access 'https://github.com/org/repo.git/': Could not resolve host: github.com"
STALE_TIP_REFUSAL = f"! [rejected] {SOURCE_SHA} -> {BRANCH} (non-fast-forward)"
PUSH_SUBJECT = f"host push of aaaaaaaaaaaa to '{BRANCH}' through 'origin'"


# why: patching <module>.time instead of time.sleep keeps the fake out of subprocess, threading and the ledger lock.
class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.tick = 0.5
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        reading = self.now
        self.now += self.tick
        return reading

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _FakeClock:
    fake = _FakeClock()
    monkeypatch.setattr(f"{HOST_REMOTE}.time", fake)
    monkeypatch.setattr(f"{TARGET_SYNC}.time", fake)
    return fake


@pytest.fixture
def captured(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.INFO, logger=HOST_REMOTE)
    caplog.set_level(logging.INFO, logger=TARGET_SYNC)
    return caplog


def _lines_of(caplog: pytest.LogCaptureFixture, logger_name: str) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == logger_name]


def _stub_push_outcomes(monkeypatch: pytest.MonkeyPatch, outcomes: list[str | None]) -> None:
    pending = list(outcomes)

    def push_once(_repo_dir: str, _source: str, branch: str, remote: str = "origin") -> None:
        stderr = pending.pop(0)
        if stderr is not None:
            raise HostRemoteError("push", branch, remote, named_push_rejection(branch, stderr))

    monkeypatch.setattr(f"{HOST_REMOTE}._push_commit_once", push_once)


def _sync_request(boundary: SyncBoundary = SyncBoundary.STAGE_START) -> SyncRequest:
    return SyncRequest(
        worktree="/nonexistent",
        branch=BRANCH,
        target_branch="main",
        stage="review",
        boundary=boundary,
        ledger_path="",
        execution_id="E-1",
    )


def _stub_merge_result(monkeypatch: pytest.MonkeyPatch, status: str) -> SyncResult:
    result = SyncResult(status, "h1", "h2", "t1")
    monkeypatch.setattr(f"{TARGET_SYNC}.merge_target", lambda _request, _probe: result)
    return result


def test_first_attempt_push_logs_done_line(
    monkeypatch: pytest.MonkeyPatch, clock: _FakeClock, captured: pytest.LogCaptureFixture
) -> None:
    _stub_push_outcomes(monkeypatch, [None])

    assert push_commit("/repo", SOURCE_SHA, BRANCH) is None

    assert _lines_of(captured, HOST_REMOTE) == [f"{PUSH_SUBJECT} done in 0.5 s (1 attempt(s))"]
    assert clock.sleeps == []


def test_push_retried_after_dns_failure_includes_the_wait(
    monkeypatch: pytest.MonkeyPatch, clock: _FakeClock, captured: pytest.LogCaptureFixture
) -> None:
    _stub_push_outcomes(monkeypatch, [DNS_FAILURE, None])

    push_commit("/repo", SOURCE_SHA, BRANCH)

    assert clock.sleeps == [5.0]
    assert _lines_of(captured, HOST_REMOTE) == [f"{PUSH_SUBJECT} done in 5.5 s (2 attempt(s))"]


def test_stale_tip_refusal_logs_failed_line_and_still_raises(
    monkeypatch: pytest.MonkeyPatch, clock: _FakeClock, captured: pytest.LogCaptureFixture
) -> None:
    _stub_push_outcomes(monkeypatch, [STALE_TIP_REFUSAL])

    with pytest.raises(HostRemoteError):
        push_commit("/repo", SOURCE_SHA, BRANCH)

    assert _lines_of(captured, HOST_REMOTE) == [f"{PUSH_SUBJECT} failed in 0.5 s (1 attempt(s))"]
    assert clock.sleeps == []


def test_log_callback_lines_are_unchanged(
    monkeypatch: pytest.MonkeyPatch, clock: _FakeClock, captured: pytest.LogCaptureFixture
) -> None:
    _stub_push_outcomes(monkeypatch, [DNS_FAILURE, None])
    collected: list[str] = []

    push_commit("/repo", SOURCE_SHA, BRANCH, log=collected.append)

    assert collected == [
        f"host push of '{BRANCH}' through 'origin' failed due to transient infrastructure on attempt 1 of 6 "
        f"(next wait 5s): {DNS_FAILURE}"
    ]
    assert _lines_of(captured, HOST_REMOTE) == [f"{PUSH_SUBJECT} done in 5.5 s (2 attempt(s))"]
    assert clock.sleeps == [5.0]


@pytest.mark.parametrize("status", ["merged", "blocked"])
def test_target_merge_logs_its_outcome_and_wall_time(
    monkeypatch: pytest.MonkeyPatch, clock: _FakeClock, captured: pytest.LogCaptureFixture, status: str
) -> None:
    expected = _stub_merge_result(monkeypatch, status)

    result = sync_with_target(_sync_request(), probe=object())  # type: ignore[arg-type]

    assert result is expected
    expected_line = f"target sync of '{BRANCH}' with 'main' at stage_start: {status} in 0.5 s"
    assert _lines_of(captured, TARGET_SYNC) == [expected_line]
    assert clock.now == 1.0


def test_unchanged_target_logs_no_line(
    monkeypatch: pytest.MonkeyPatch, clock: _FakeClock, captured: pytest.LogCaptureFixture
) -> None:
    unchanged = SyncResult("unchanged", "h1", "h1", "t1")
    merges: list[object] = []
    monkeypatch.setattr(f"{TARGET_SYNC}._preflight_sync", lambda *_args, **_kwargs: (object(), unchanged))
    monkeypatch.setattr(f"{TARGET_SYNC}.merge_target", lambda *args: merges.append(args))

    assert sync_with_target(_sync_request()) is unchanged

    assert merges == []
    assert _lines_of(captured, TARGET_SYNC) == []
    assert clock.now == 0.0
