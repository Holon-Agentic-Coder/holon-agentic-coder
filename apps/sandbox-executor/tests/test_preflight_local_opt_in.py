import dataclasses
import subprocess
import time

import pytest
from sandbox_executor import local_llm, preflight_outage
from sandbox_executor.preflight import PreflightStatus, run_preflight_probe
from sandbox_executor.preflight_local_opt_in import LOCAL_OPT_IN_HINT_PREFIX, missing_local_opt_in_hint
from sandbox_executor.preflight_outage import connectivity_reason, wait_out_outage

_HOST_LOCAL_MODEL = "qwen-local-72b"
_HOST_CONFIG = {"providers": {"local": {"models": [{"id": _HOST_LOCAL_MODEL, "contextWindow": 32768}]}}}


@pytest.fixture
def host_local_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HOLON_LOCAL_LLM", raising=False)
    monkeypatch.delenv("HOLON_LOCAL_MODELS", raising=False)
    return tmp_path


def _forbidden_runner(*args, **kwargs):
    raise AssertionError("the probe runner must not run for a missing local opt-in")


def _assert_missing_opt_in_hint(result):
    assert result.status is PreflightStatus.UNKNOWN
    assert result.hint.startswith(LOCAL_OPT_IN_HINT_PREFIX)
    assert _HOST_LOCAL_MODEL in result.hint
    assert "HOLON_LOCAL_LLM=1" in result.hint


def test_host_listed_model_without_opt_in_fails_before_probe(host_local_home, monkeypatch):
    monkeypatch.setattr(local_llm, "host_models_json", lambda: _HOST_CONFIG)
    result = run_preflight_probe("pi-agent", _HOST_LOCAL_MODEL, runner_fn=_forbidden_runner)
    _assert_missing_opt_in_hint(result)


def test_env_listed_model_without_opt_in_fails_before_probe(host_local_home, monkeypatch):
    monkeypatch.setattr(local_llm, "host_models_json", lambda: None)
    monkeypatch.setenv("HOLON_LOCAL_MODELS", "alpha, qwen-local-72b")
    result = run_preflight_probe("pi-agent", _HOST_LOCAL_MODEL, runner_fn=_forbidden_runner)
    _assert_missing_opt_in_hint(result)


def test_opted_in_launch_keeps_skipped_ok_result(host_local_home, monkeypatch):
    monkeypatch.setattr(local_llm, "host_models_json", lambda: _HOST_CONFIG)
    monkeypatch.setenv("HOLON_LOCAL_LLM", "1")
    result = run_preflight_probe("pi-agent", _HOST_LOCAL_MODEL, runner_fn=_forbidden_runner)
    assert result.ok and result.skipped
    assert "Probe skipped: host-local model mode" in result.hint


def test_builtin_pi_model_is_not_flagged(host_local_home):
    assert missing_local_opt_in_hint("pi-agent", "claude-opus-5-5") is None


def test_non_pi_agent_is_never_flagged(host_local_home, monkeypatch):
    monkeypatch.setattr(local_llm, "host_models_json", lambda: _HOST_CONFIG)
    assert missing_local_opt_in_hint("claude-agent", _HOST_LOCAL_MODEL) is None


def test_broken_host_config_keeps_legacy_behaviour(host_local_home, monkeypatch):
    def _broken_host_models_json():
        raise local_llm.LocalLLMConfigError("corrupt models.json")

    monkeypatch.setattr(local_llm, "host_models_json", _broken_host_models_json)
    assert missing_local_opt_in_hint("pi-agent", _HOST_LOCAL_MODEL) is None

    probe_calls: list[list[str]] = []

    def _legacy_runner(args, **kwargs):
        probe_calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, "OK", "")

    result = run_preflight_probe("pi-agent", _HOST_LOCAL_MODEL, runner_fn=_legacy_runner)
    assert len(probe_calls) == 1
    assert not result.hint.startswith(LOCAL_OPT_IN_HINT_PREFIX)


def test_outage_wait_never_retries_flagged_result(host_local_home, monkeypatch):
    monkeypatch.setattr(local_llm, "host_models_json", lambda: _HOST_CONFIG)
    flagged = run_preflight_probe("pi-agent", _HOST_LOCAL_MODEL, runner_fn=_forbidden_runner)
    assert connectivity_reason(flagged) is None

    reprobe_calls: list[bool] = []

    def _reprobe():
        reprobe_calls.append(True)
        return flagged

    def _fail_sleep(seconds: float) -> None:
        raise AssertionError("a missing local opt-in must never sleep")

    outcome = wait_out_outage(_reprobe, flagged, time.monotonic(), sleep=_fail_sleep)
    assert outcome.attempts == 1
    assert outcome.waited_seconds == 0.0
    assert not reprobe_calls


def test_never_wait_list_is_what_stops_a_flagged_result_with_connectivity_text(host_local_home, monkeypatch):
    monkeypatch.setattr(local_llm, "host_models_json", lambda: _HOST_CONFIG)
    flagged = run_preflight_probe("pi-agent", _HOST_LOCAL_MODEL, runner_fn=_forbidden_runner)
    with_connectivity_text = dataclasses.replace(flagged, output_excerpt="ECONNREFUSED connection refused")
    assert connectivity_reason(with_connectivity_text) is None

    without_opt_in_prefix = tuple(
        prefix for prefix in preflight_outage._NEVER_WAIT_HINT_PREFIXES if prefix != LOCAL_OPT_IN_HINT_PREFIX
    )
    monkeypatch.setattr(preflight_outage, "_NEVER_WAIT_HINT_PREFIXES", without_opt_in_prefix)
    assert connectivity_reason(with_connectivity_text) == "connection refused"
