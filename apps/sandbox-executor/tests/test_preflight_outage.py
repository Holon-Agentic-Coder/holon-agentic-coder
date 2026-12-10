"""Tests for the pre-flight connectivity outage wait, driven by an injected sleep and clock (never a real sleep)."""

import logging

import pytest
from sandbox_executor.cli.preflight import preflight_gate
from sandbox_executor.preflight import PreflightResult, PreflightStatus
from sandbox_executor.preflight_cooldown import COOLDOWN_HINT_PREFIX, marker_path, read_active_marker
from sandbox_executor.preflight_outage import backoff_schedule, connectivity_reason, wait_out_outage

_PROBE = "sandbox_executor.cli.preflight.run_preflight_probe"
_NO_OUTPUT_TIMEOUT_HINT = (
    "The probe did not finish within 60s; the runner may be waiting on an interactive login. "
    "Initialise the session interactively or raise HOLON_PREFLIGHT_TIMEOUT."
)


def _result(
    status: PreflightStatus = PreflightStatus.UNKNOWN, output: str = "", hint: str = "", exit_code: int | None = 1
) -> PreflightResult:
    return PreflightResult(
        status=status,
        agent="claude-agent",
        model="m",
        image="holon/agent-claude",
        exit_code=exit_code,
        output_excerpt=output,
        hint=hint,
    )


class _FakeTime:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def clock(self) -> float:
        return self.now


@pytest.fixture
def fake_time(monkeypatch: pytest.MonkeyPatch) -> _FakeTime:
    monkeypatch.delenv("HOLON_SKIP_PREFLIGHT", raising=False)
    return _FakeTime()


class _FakeProbe:
    def __init__(self, reply: PreflightResult | list[PreflightResult] | None = None) -> None:
        self.call_count = 0
        self._replies = iter(reply) if isinstance(reply, list) else None
        self._single = None if isinstance(reply, list) else reply

    def __call__(self, *_args, **_kwargs) -> PreflightResult | None:
        self.call_count += 1
        if self._replies is not None:
            return next(self._replies)
        return self._single


@pytest.fixture
def stub_probe(monkeypatch: pytest.MonkeyPatch):
    def _install(reply: PreflightResult | list[PreflightResult] | None = None) -> _FakeProbe:
        probe = _FakeProbe(reply)
        monkeypatch.setattr(_PROBE, probe)
        return probe

    return _install


def _gate(fake: _FakeTime, skip: bool = False) -> PreflightResult | None:
    return preflight_gate("claude-agent", "m", skip, sleep=fake.sleep, clock=fake.clock)


def test_ok_first_probe_returns_unchanged_without_sleep(fake_time, stub_probe):
    ok = _result(PreflightStatus.OK, output="OK", exit_code=0)
    probe = stub_probe(ok)
    assert _gate(fake_time) is ok
    assert probe.call_count == 1
    assert fake_time.sleeps == []


def test_connectivity_then_ok_waits_30_then_60_and_logs_each_wait(fake_time, stub_probe, caplog):
    ok = _result(PreflightStatus.OK, output="OK", exit_code=0)
    results = [_result(output="getaddrinfo ENOTFOUND api.anthropic.com"), _result(output="EAI_AGAIN"), ok]
    probe = stub_probe(results)
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.preflight_outage"):
        assert _gate(fake_time) is ok
    assert fake_time.sleeps == [30, 60]
    assert probe.call_count == 3
    messages = [r.getMessage() for r in caplog.records if r.name == "sandbox_executor.preflight_outage"]
    assert len(messages) == 2
    assert all("DNS resolution failure" in m for m in messages)
    assert "attempt 2" in messages[0]
    assert "attempt 3" in messages[1]


def test_persistent_outage_gives_up_after_60_minutes(fake_time, stub_probe, capsys):
    down = _result(output="Cannot connect to the Docker daemon at unix:///var/run/docker.sock.", exit_code=125)
    probe = stub_probe(down)
    assert _gate(fake_time) is down
    sleeps = fake_time.sleeps
    assert sum(sleeps) == 3600
    assert max(sleeps) <= 300
    assert sleeps[:5] == [30, 60, 120, 240, 300]
    assert probe.call_count == len(sleeps) + 1
    err = capsys.readouterr().err
    assert "UNKNOWN" in err
    assert "Connectivity outage lasted 1h 0m 0s" in err
    assert "Aborting before any branch" in err
    assert err.index("UNKNOWN") < err.index("Connectivity outage lasted") < err.index("Aborting before any branch")


@pytest.mark.parametrize(
    "result",
    [
        _result(PreflightStatus.QUOTA_EXHAUSTED, output="429 Too Many Requests"),
        _result(PreflightStatus.EXPIRED_KEY, output="401 Unauthorized"),
        _result(PreflightStatus.NOT_LOGGED_IN, output="Not logged in"),
        _result(output="Error: invalid model 'm'"),
        _result(hint="'docker' CLI command not found. Please install Docker.", exit_code=None),
        _result(hint="Unsupported agent runner 'x'.", exit_code=None),
    ],
    ids=["quota", "expired-key", "not-logged-in", "model-name", "missing-docker-cli", "unsupported-runner"],
)
def test_non_connectivity_failure_returns_on_first_probe(fake_time, stub_probe, capsys, result):
    probe = stub_probe(result)
    assert _gate(fake_time) is result
    assert probe.call_count == 1
    assert fake_time.sleeps == []
    assert "Connectivity outage lasted" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "result",
    [
        _result(output="getaddrinfo ENOTFOUND api.anthropic.com"),
        _result(output="getaddrinfo EAI_AGAIN api.openai.com"),
        _result(output="curl: (6) Could not resolve host: api.anthropic.com"),
        _result(output="connect ECONNREFUSED 127.0.0.1:443"),
        _result(output="read ECONNRESET"),
        _result(output="connect ETIMEDOUT 104.18.0.1:443"),
        _result(output="dial tcp: Network is unreachable"),
        _result(output="Cannot connect to the Docker daemon. Is the docker daemon running?"),
        _result(exit_code=None, hint=_NO_OUTPUT_TIMEOUT_HINT),
        _result(exit_code=1),
    ],
)
def test_connectivity_failures_are_classified(result):
    assert connectivity_reason(result) is not None


@pytest.mark.parametrize(
    "result",
    [
        _result(output="429 Too Many Requests"),
        _result(output="401 Unauthorized"),
        _result(output="invalid x-api-key"),
        _result(output="not logged in"),
        _result(output="read ECONNRESET\n401 Unauthorized"),
        _result(output="partial output", exit_code=None, hint="The probe timed out after 60s after capturing output."),
        _result(PreflightStatus.EXPIRED_KEY, output="ECONNRESET"),
        _result(PreflightStatus.OK, output="OK", exit_code=0),
    ],
)
def test_quota_auth_and_other_results_are_not_connectivity(result):
    assert connectivity_reason(result) is None


def test_backoff_schedule_doubles_to_cap_and_sums_to_one_hour():
    schedule = list(backoff_schedule())
    assert schedule[:5] == [30, 60, 120, 240, 300]
    assert max(schedule) <= 300
    assert sum(schedule) == 3600


@pytest.mark.parametrize("bypass", ["flag", "env"])
def test_skip_bypasses_probe_and_wait(fake_time, stub_probe, monkeypatch, bypass):
    if bypass == "env":
        monkeypatch.setenv("HOLON_SKIP_PREFLIGHT", "1")
    probe = stub_probe()
    assert _gate(fake_time, skip=bypass == "flag") is None
    assert probe.call_count == 0
    assert fake_time.sleeps == []


def test_preflight_gate_records_cooldown_and_short_circuits_next_call(
    fake_time, stub_probe, monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("HOME", str(tmp_path))
    exhausted = _result(PreflightStatus.QUOTA_EXHAUSTED, output="Organization spend limit reached")
    first_probe = stub_probe(exhausted)
    first = _gate(fake_time)
    assert first is exhausted
    assert first_probe.call_count == 1
    assert fake_time.sleeps == []
    assert read_active_marker(marker_path("claude-agent")) is not None
    capsys.readouterr()

    second_probe = stub_probe()
    second = _gate(fake_time)
    assert second is not None
    assert second.status is PreflightStatus.QUOTA_EXHAUSTED
    assert second.hint.startswith(COOLDOWN_HINT_PREFIX)
    assert second_probe.call_count == 0
    assert fake_time.sleeps == []
    err = capsys.readouterr().err
    assert COOLDOWN_HINT_PREFIX in err
    assert "Aborting before any branch" in err


def test_connectivity_reason_returns_none_for_cooldown_short_circuit():
    result = _result(
        PreflightStatus.UNKNOWN,
        output="",
        hint=f"{COOLDOWN_HINT_PREFIX} for 'claude' (120s remaining).",
        exit_code=None,
    )
    assert connectivity_reason(result) is None


def test_wait_out_outage_stops_and_records_cooldown_when_retry_hits_quota(fake_time, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    first = _result(output="getaddrinfo ENOTFOUND api.anthropic.com")
    quota = _result(PreflightStatus.QUOTA_EXHAUSTED, output="org spend limit reached")
    outcome = wait_out_outage(lambda: quota, first, fake_time.clock(), sleep=fake_time.sleep, clock=fake_time.clock)
    assert outcome.result is quota
    assert outcome.gave_up is False
    assert fake_time.sleeps == [30]
    assert read_active_marker(marker_path("claude-agent")) is not None
