from __future__ import annotations

import json
import signal
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint import review_loop_resolver
from sandbox_executor.entrypoint.resolver_turn_failure import (
    RESOLVER_NETWORK_RETRIES,
    exit_description,
    is_network_failure,
    run_turn_retrying_network_failures,
    signal_for_exit_code,
    without_benign_warnings,
)
from sandbox_executor.entrypoint.review_loop_resolver import ResolverTurnError, _run_resolver_agent
from sandbox_executor.turns import TurnResult

WARNING_LINE = "Warning: Claude Code doesn't recognize the model 'opus-5'. It assumes a context window of 200k tokens"


class _FakeRunner:
    def build_command(self, prompt: str, model: str) -> list[str]:
        return ["fake-runner", "--model", model, prompt]


class _CountingRun:
    def __init__(self, results: list[Any]) -> None:
        self.results = results
        self.calls = 0

    def __call__(self) -> Any:
        self.calls += 1
        return self.results[min(self.calls - 1, len(self.results) - 1)]


class _FakeRunTurn:
    def __init__(self, dispositions_path: Path, turns: list[TurnResult]) -> None:
        self.dispositions_path = dispositions_path
        self.turns = turns
        self.calls = 0

    def __call__(self, cmd: list[str], cwd: str | None = None, **kwargs: object) -> TurnResult:
        self.calls += 1
        turn = self.turns[min(self.calls - 1, len(self.turns) - 1)]
        if turn.returncode == 0:
            self.dispositions_path.parent.mkdir(parents=True, exist_ok=True)
            self.dispositions_path.write_text(
                json.dumps([{"id": "FIND-001", "disposition": "applied", "rejection_reason": None}]),
                encoding="utf-8",
            )
        return turn


class _ExitCodeOnlyFailure:
    exit_code = 1
    stdout = "fetch failed: EAI_AGAIN"
    stderr = ""


def _fake_clock(*readings: float) -> Callable[[], float]:
    remaining = iter(readings)
    return lambda: next(remaining)


def test_resolver_network_retries_is_one() -> None:
    assert RESOLVER_NETWORK_RETRIES == 1


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (-6, "exited with code -6 (SIGABRT)"),
        (-9, "exited with code -9 (SIGKILL)"),
        (-15, "exited with code -15 (SIGTERM)"),
        (137, "exited with code 137 (SIGKILL)"),
        (143, "exited with code 143 (SIGTERM)"),
        (0, "exited with code 0"),
        (1, "exited with code 1"),
        (127, "exited with code 127"),
        (128, "exited with code 128"),
        (255, "exited with code 255"),
        (-500, "exited with code -500"),
    ],
)
def test_exit_description(code: int, expected: str) -> None:
    assert exit_description(code) == expected


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (-9, signal.SIGKILL),
        (-15, signal.SIGTERM),
        (137, signal.SIGKILL),
        (143, signal.SIGTERM),
        (0, None),
        (1, None),
        (127, None),
        (128, None),
        (255, None),
        (-500, None),
    ],
)
def test_signal_for_exit_code(code: int, expected: signal.Signals | None) -> None:
    assert signal_for_exit_code(code) is expected


def test_without_benign_warnings_drops_only_the_warning_line() -> None:
    text = f"before\n{WARNING_LINE}\nafter\n"
    assert without_benign_warnings(text) == "before\nafter\n"


def test_without_benign_warnings_keeps_order_of_surviving_lines() -> None:
    text = f"a\n{WARNING_LINE}\nb\nc\n{WARNING_LINE}\nd\n"
    assert without_benign_warnings(text) == "a\nb\nc\nd\n"


def test_without_benign_warnings_returns_unrelated_text_unchanged() -> None:
    assert without_benign_warnings("first line\nsecond line\n") == "first line\nsecond line\n"


def test_without_benign_warnings_keeps_a_single_marker_line() -> None:
    assert without_benign_warnings("doesn't recognize the model 'opus-5'\n") == "doesn't recognize the model 'opus-5'\n"


@pytest.mark.parametrize(
    "output",
    [
        "getaddrinfo ENOTFOUND host.invalid",
        "fetch failed: EAI_AGAIN",
        "Error: Can't reach the API server at api.example.com",
        "enotfound while resolving host",
        "eai_again transient",
        "CAN'T REACH THE API SERVER",
    ],
)
def test_is_network_failure_is_true(output: str) -> None:
    assert is_network_failure(output)


@pytest.mark.parametrize("output", ["exited with code 1", "", "session limit reached"])
def test_is_network_failure_is_false(output: str) -> None:
    assert not is_network_failure(output)


def test_run_turn_retrying_network_failures_retries_once_then_returns_success() -> None:
    run = _CountingRun(
        [
            TurnResult(returncode=1, stdout="getaddrinfo ENOTFOUND host.invalid"),
            TurnResult(returncode=0, stdout="ok"),
        ]
    )
    result = run_turn_retrying_network_failures(run)
    assert run.calls == 2
    assert result.returncode == 0


def test_run_turn_retrying_network_failures_stops_at_the_budget() -> None:
    run = _CountingRun([TurnResult(returncode=1, stderr="Can't reach the API server")])
    result = run_turn_retrying_network_failures(run)
    assert run.calls == 2
    assert result.returncode == 1
    assert "Can't reach the API server" in result.stderr


def test_run_turn_retrying_network_failures_never_retries_non_network_failures() -> None:
    run = _CountingRun([TurnResult(returncode=2, stderr="fatal: unexpected crash")])
    result = run_turn_retrying_network_failures(run)
    assert run.calls == 1
    assert result.returncode == 2


def test_run_turn_retrying_network_failures_never_retries_a_zero_return_code() -> None:
    run = _CountingRun([TurnResult(returncode=0, stdout="")])
    result = run_turn_retrying_network_failures(run)
    assert run.calls == 1
    assert result.returncode == 0


def test_run_turn_retrying_network_failures_reads_exit_code_when_returncode_is_absent() -> None:
    run = _CountingRun([_ExitCodeOnlyFailure(), TurnResult(returncode=0)])
    result = run_turn_retrying_network_failures(run)
    assert run.calls == 2
    assert result.returncode == 0


def _patch_fake_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    turns: list[TurnResult],
) -> tuple[_FakeRunTurn, str]:
    dispositions_path = tmp_path / "iter-1" / "d.json"
    fake = _FakeRunTurn(dispositions_path, turns)
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_a, **_kw: _FakeRunner())
    monkeypatch.setattr(review_loop_resolver, "run_turn", fake)
    return fake, str(dispositions_path)


def test_resolver_agent_names_a_signal_killed_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_fake_turn(tmp_path, monkeypatch, [TurnResult(returncode=-6, stderr="core dumped")])
    with pytest.raises(ResolverTurnError, match="SIGABRT"):
        _run_resolver_agent(str(tmp_path), "fake-agent", "test-model", "prompt", str(tmp_path / "iter-1" / "d.json"))


def test_resolver_agent_output_tail_drops_the_benign_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    crash_turn = TurnResult(returncode=1, stdout=f"{WARNING_LINE}\nfatal: unexpected crash")
    _patch_fake_turn(tmp_path, monkeypatch, [crash_turn])
    with pytest.raises(ResolverTurnError) as caught:
        _run_resolver_agent(str(tmp_path), "fake-agent", "test-model", "prompt", str(tmp_path / "iter-1" / "d.json"))
    assert "fatal: unexpected crash" in caught.value.output_tail
    assert "recognize the model" not in caught.value.output_tail


def test_resolver_agent_retries_one_transient_network_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake, dispositions_path = _patch_fake_turn(
        tmp_path,
        monkeypatch,
        [
            TurnResult(returncode=1, stdout="getaddrinfo ENOTFOUND host.invalid"),
            TurnResult(returncode=0),
        ],
    )
    dispositions = _run_resolver_agent(str(tmp_path), "fake-agent", "test-model", "prompt", dispositions_path)
    assert dispositions == [{"id": "FIND-001", "disposition": "applied", "rejection_reason": None}]
    assert fake.calls == 2


def test_resolver_agent_fails_after_the_retry_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    network_failure = [TurnResult(returncode=1, stdout="getaddrinfo ENOTFOUND host.invalid")]
    fake, dispositions_path = _patch_fake_turn(tmp_path, monkeypatch, network_failure)
    with pytest.raises(ResolverTurnError) as caught:
        _run_resolver_agent(str(tmp_path), "fake-agent", "test-model", "prompt", dispositions_path)
    assert "exited with code 1" in str(caught.value)
    assert fake.calls == 2


def test_failed_turn_message_reports_the_turn_duration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_fake_turn(tmp_path, monkeypatch, [TurnResult(returncode=-6, stderr="core dumped")])
    monkeypatch.setattr(review_loop_resolver, "_clock", _fake_clock(100.0, 154.0))
    with pytest.raises(ResolverTurnError) as caught:
        _run_resolver_agent(str(tmp_path), "fake-agent", "test-model", "prompt", str(tmp_path / "iter-1" / "d.json"))
    assert str(caught.value) == "Resolver agent exited with code -6 (SIGABRT) after 54s"


def test_timed_out_turn_message_reports_the_turn_duration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    breach = TurnResult(returncode=-15, breach=RuntimeError("turn budget breached"))
    _patch_fake_turn(tmp_path, monkeypatch, [breach])
    monkeypatch.setattr(review_loop_resolver, "_clock", _fake_clock(100.0, 154.0))
    with pytest.raises(ResolverTurnError) as caught:
        _run_resolver_agent(str(tmp_path), "fake-agent", "test-model", "prompt", str(tmp_path / "iter-1" / "d.json"))
    assert str(caught.value).startswith("Resolver agent timed out:")
    assert str(caught.value).endswith(" after 54s")


def test_clock_running_backwards_reports_zero_seconds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_fake_turn(tmp_path, monkeypatch, [TurnResult(returncode=-6, stderr="core dumped")])
    monkeypatch.setattr(review_loop_resolver, "_clock", _fake_clock(100.0, 90.0))
    with pytest.raises(ResolverTurnError) as caught:
        _run_resolver_agent(str(tmp_path), "fake-agent", "test-model", "prompt", str(tmp_path / "iter-1" / "d.json"))
    assert str(caught.value).endswith(" after 0s")
