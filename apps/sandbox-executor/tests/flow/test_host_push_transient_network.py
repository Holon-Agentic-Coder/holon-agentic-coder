from __future__ import annotations

import subprocess
import time

import pytest
from sandbox_executor.flow.host_remote import HostRemoteError, push_commit

HOST_REMOTE = "sandbox_executor.flow.host_remote"
SOURCE_SHA = "a" * 40
BRANCH = "I-1-x/P-2-ANA-G4N/E-3-ANA-G4N/_"
MACOS_DNS_FAILURE = (
    "ssh: Could not resolve hostname github.com: nodename nor servname provided, or not known"
)
TRANSIENT_NETWORK_STDERRS = (
    MACOS_DNS_FAILURE,
    "COULD NOT RESOLVE HOST: github.com",
    "fatal: unable to access 'https://github.com/org/repo.git/': Temporary failure in name resolution",
    "kex_exchange_identification: read: Connection reset by peer",
    "ssh: connect to host github.com port 22: Connection refused",
    "ssh: connect to host github.com port 22: Connection timed out",
    "ssh: connect to host github.com port 22: Operation timed out",
    "ssh: connect to host github.com port 22: Network is unreachable",
)


class _ScopedTime:
    # why: patching host_remote.time instead of time.sleep avoids leaking into subprocess, threading, and ledger locks.
    def __init__(self, sleep):
        self.sleep = sleep

    def __getattr__(self, name):
        return getattr(time, name)


def _patch_host_remote_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr(f"{HOST_REMOTE}.time", _ScopedTime(sleeps.append))
    return sleeps


def _fake_push_sequence(monkeypatch: pytest.MonkeyPatch, outcomes: list[str | None]) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake_run_git(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        index = len(calls)
        calls.append(list(argv))
        outcome = outcomes[index]
        if outcome is None:
            return subprocess.CompletedProcess(["git", *argv], 0, "", "")
        return subprocess.CompletedProcess(["git", *argv], 1, "", outcome)

    monkeypatch.setattr(f"{HOST_REMOTE}.run_git", fake_run_git)
    return calls


@pytest.mark.parametrize("stderr", TRANSIENT_NETWORK_STDERRS)
def test_each_transient_network_marker_uses_transient_schedule(monkeypatch: pytest.MonkeyPatch, stderr: str) -> None:
    sleeps = _patch_host_remote_sleep(monkeypatch)
    calls = _fake_push_sequence(monkeypatch, [stderr, None])
    logs: list[str] = []

    push_commit("/tmp/repo", SOURCE_SHA, BRANCH, log=logs.append)

    assert len(calls) == 2
    assert sleeps == [5.0]
    assert len(logs) == 1
    assert "transient infrastructure" in logs[0]
    assert "attempt 1 of 6" in logs[0]
    assert "5s" in logs[0]


def test_transient_dns_failure_recovers_on_fifth_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps = _patch_host_remote_sleep(monkeypatch)
    calls = _fake_push_sequence(monkeypatch, [MACOS_DNS_FAILURE] * 4 + [None])
    logs: list[str] = []

    push_commit("/tmp/repo", SOURCE_SHA, BRANCH, log=logs.append)

    assert len(calls) == 5
    assert sleeps == [5.0, 10.0, 20.0, 40.0]
    assert len(logs) == 4
    expected_waits = ("5s", "10s", "20s", "40s")
    for idx, (line, wait_text) in enumerate(zip(logs, expected_waits, strict=True), start=1):
        assert "transient infrastructure" in line
        assert f"attempt {idx} of 6" in line
        assert wait_text in line


def test_transient_network_exhaustion_waits_120s_and_redacts_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "ghs_superSecretTokenValue12345"
    outcomes = [
        f"fatal: unable to access 'https://x-access-token:{secret}@github.com/org/repo.git/': "
        f"Could not resolve host: github.com (try {attempt})"
        for attempt in range(1, 7)
    ]
    sleeps = _patch_host_remote_sleep(monkeypatch)
    calls = _fake_push_sequence(monkeypatch, outcomes)
    logs: list[str] = []

    with pytest.raises(HostRemoteError) as exc_info:
        push_commit("/tmp/repo", SOURCE_SHA, BRANCH, log=logs.append)

    assert len(calls) == 6
    assert sleeps == [5.0, 10.0, 20.0, 40.0, 45.0]
    assert sum(sleeps) == 120.0
    assert "(try 6)" in exc_info.value.detail
    assert secret not in exc_info.value.detail
    assert secret not in str(exc_info.value)
    assert len(logs) == 6
    expected_waits = ("5s", "10s", "20s", "40s", "45s", "0s")
    for idx, (line, wait_text) in enumerate(zip(logs, expected_waits, strict=True), start=1):
        assert "transient infrastructure" in line
        assert f"attempt {idx} of 6" in line
        assert wait_text in line
        assert secret not in line


@pytest.mark.parametrize(
    "stderr",
    (
        "! [rejected] main -> main (non-fast-forward); Connection reset by peer",
        "refusing to allow workflow update without workflow scope: Could not resolve hostname github.com",
    ),
)
def test_permanent_refusal_takes_precedence_over_transient_marker(
    monkeypatch: pytest.MonkeyPatch, stderr: str
) -> None:
    sleeps = _patch_host_remote_sleep(monkeypatch)
    calls = _fake_push_sequence(monkeypatch, [stderr])
    logs: list[str] = []

    with pytest.raises(HostRemoteError):
        push_commit("/tmp/repo", SOURCE_SHA, BRANCH, log=logs.append)

    assert len(calls) == 1
    assert sleeps == []
    assert len(logs) == 1
    assert "attempt 1 of 3" in logs[0]
    assert "transient infrastructure" not in logs[0]


def test_mixed_generic_then_transient_failure_recovers_on_attempt_four(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps = _patch_host_remote_sleep(monkeypatch)
    calls = _fake_push_sequence(
        monkeypatch,
        [
            "remote: internal server error",
            "remote: internal server error",
            MACOS_DNS_FAILURE,
            None,
        ],
    )
    logs: list[str] = []

    push_commit("/tmp/repo", SOURCE_SHA, BRANCH, log=logs.append)

    assert len(calls) == 4
    assert sleeps == [1.0, 2.0, 20.0]
    assert len(logs) == 3
    assert "attempt 1 of 3" in logs[0] and "transient infrastructure" not in logs[0]
    assert "attempt 2 of 3" in logs[1] and "transient infrastructure" not in logs[1]
    assert "transient infrastructure" in logs[2] and "attempt 3 of 6" in logs[2] and "20s" in logs[2]


def test_mixed_transient_then_generic_failure_stops_immediately_past_generic_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps = _patch_host_remote_sleep(monkeypatch)
    calls = _fake_push_sequence(
        monkeypatch,
        [
            MACOS_DNS_FAILURE,
            MACOS_DNS_FAILURE,
            MACOS_DNS_FAILURE,
            "remote: internal server error",
        ],
    )
    logs: list[str] = []

    with pytest.raises(HostRemoteError) as exc_info:
        push_commit("/tmp/repo", SOURCE_SHA, BRANCH, log=logs.append)

    assert len(calls) == 4
    assert sleeps == [5.0, 10.0, 20.0]
    assert "internal server error" in exc_info.value.detail
    assert len(logs) == 4
    assert "attempt 4 of 3" in logs[3]
    assert "transient infrastructure" not in logs[3]


def test_mixed_transient_then_permanent_refusal_stops_immediately(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps = _patch_host_remote_sleep(monkeypatch)
    calls = _fake_push_sequence(
        monkeypatch,
        [
            MACOS_DNS_FAILURE,
            "! [rejected] main -> main (non-fast-forward)",
        ],
    )
    logs: list[str] = []

    with pytest.raises(HostRemoteError):
        push_commit("/tmp/repo", SOURCE_SHA, BRANCH, log=logs.append)

    assert len(calls) == 2
    assert sleeps == [5.0]
    assert len(logs) == 2
    assert "transient infrastructure" in logs[0] and "attempt 1 of 6" in logs[0]
    assert "attempt 2 of 3" in logs[1] and "transient infrastructure" not in logs[1]


def test_generic_non_permanent_failure_keeps_three_attempt_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps = _patch_host_remote_sleep(monkeypatch)
    calls = _fake_push_sequence(
        monkeypatch,
        [
            "remote: temporary hook failure 1",
            "remote: temporary hook failure 2",
            "remote: temporary hook failure 3",
        ],
    )
    logs: list[str] = []

    with pytest.raises(HostRemoteError) as exc_info:
        push_commit("/tmp/repo", SOURCE_SHA, BRANCH, log=logs.append)

    assert len(calls) == 3
    assert sleeps == [1.0, 2.0]
    assert "temporary hook failure 3" in exc_info.value.detail
    assert len(logs) == 3
    for idx, line in enumerate(logs, start=1):
        assert f"attempt {idx} of 3" in line
        assert "transient infrastructure" not in line
