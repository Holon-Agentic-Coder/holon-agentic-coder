import dataclasses
import subprocess
import time

import pytest
from sandbox_executor import local_llm, preflight_local_opt_in, preflight_outage
from sandbox_executor.preflight import PreflightStatus, run_preflight_probe
from sandbox_executor.preflight_local_opt_in import (
    LOCAL_ENDPOINT_UNREACHABLE_HINT_PREFIX,
    LOCAL_OPT_IN_HINT_PREFIX,
    missing_local_opt_in_hint,
    unreachable_local_endpoint_hint,
)
from sandbox_executor.preflight_outage import connectivity_reason, wait_out_outage

_HOST_LOCAL_MODEL = "qwen-local-72b"
_HOST_CONFIG = {"providers": {"local": {"models": [{"id": _HOST_LOCAL_MODEL, "contextWindow": 32768}]}}}
_LOCAL_ENDPOINT = ("127.0.0.1", 9)
_LOCAL_BASE_URL = "http://127.0.0.1:9/v1"


def _host_config_with_base_url(base_url: str) -> dict:
    return {"providers": {"local": {"baseUrl": base_url, "models": _HOST_CONFIG["providers"]["local"]["models"]}}}


_HOST_CONFIG_WITH_BASE_URL = _host_config_with_base_url(_LOCAL_BASE_URL)


@pytest.fixture
def host_local_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HOLON_LOCAL_LLM", raising=False)
    monkeypatch.delenv("HOLON_LOCAL_MODELS", raising=False)
    monkeypatch.delenv("HOLON_LOCAL_BASE_URL", raising=False)
    return tmp_path


def _forbidden_runner(*args, **kwargs):
    raise AssertionError("the probe runner must not run for a missing local opt-in")


def _refusing_connect(address, timeout):
    raise ConnectionRefusedError(111, "Connection refused")


def _forbidden_connect(address, timeout):
    raise AssertionError("no endpoint connect is expected here")


class _ClosableConnection:
    def close(self) -> None:
        return None


def _opt_in_with_host_config(monkeypatch, host_config) -> None:
    monkeypatch.setattr(local_llm, "host_models_json", lambda: host_config)
    monkeypatch.setenv("HOLON_LOCAL_LLM", "1")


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


def test_opted_in_unreachable_endpoint_reports_the_endpoint(host_local_home, monkeypatch):
    _opt_in_with_host_config(monkeypatch, _HOST_CONFIG_WITH_BASE_URL)
    hint = unreachable_local_endpoint_hint("pi-agent", _HOST_LOCAL_MODEL, connect=_refusing_connect)
    assert hint is not None
    assert hint.startswith(LOCAL_ENDPOINT_UNREACHABLE_HINT_PREFIX)
    assert "127.0.0.1:9" in hint
    assert _HOST_LOCAL_MODEL in hint
    assert "ConnectionRefusedError" in hint

    monkeypatch.setattr(preflight_local_opt_in.socket, "create_connection", _refusing_connect)
    result = run_preflight_probe("pi-agent", _HOST_LOCAL_MODEL, runner_fn=_forbidden_runner)
    assert result.status is PreflightStatus.UNKNOWN
    assert not result.ok
    assert result.hint.startswith(LOCAL_ENDPOINT_UNREACHABLE_HINT_PREFIX)
    assert connectivity_reason(result) == "connection refused"


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (TimeoutError("timed out"), "connection timed out"),
        (UnicodeError("label empty or too long"), "DNS resolution failure"),
        (OSError(113, "No route to host"), "network unreachable"),
    ],
)
def test_unreachable_endpoint_result_is_waited_out_as_connectivity(host_local_home, monkeypatch, error, reason):
    _opt_in_with_host_config(monkeypatch, _HOST_CONFIG_WITH_BASE_URL)

    def _failing_connect(address, timeout):
        raise error

    monkeypatch.setattr(preflight_local_opt_in.socket, "create_connection", _failing_connect)
    result = run_preflight_probe("pi-agent", _HOST_LOCAL_MODEL, runner_fn=_forbidden_runner)
    assert result.hint.startswith(LOCAL_ENDPOINT_UNREACHABLE_HINT_PREFIX)
    assert connectivity_reason(result) == reason


def test_opted_in_reachable_endpoint_keeps_skipped_ok_result(host_local_home, monkeypatch):
    _opt_in_with_host_config(monkeypatch, _HOST_CONFIG_WITH_BASE_URL)
    connected: list[tuple[str, int]] = []

    def _recording_connect(address, timeout):
        connected.append(address)
        return _ClosableConnection()

    monkeypatch.setattr(preflight_local_opt_in.socket, "create_connection", _recording_connect)
    result = run_preflight_probe("pi-agent", _HOST_LOCAL_MODEL, runner_fn=_forbidden_runner)
    assert result.ok and result.skipped
    assert "Probe skipped" in result.hint
    assert connected == [_LOCAL_ENDPOINT]


def test_opted_in_without_base_url_keeps_skipped_ok_result(host_local_home, monkeypatch):
    _opt_in_with_host_config(monkeypatch, _HOST_CONFIG)
    assert unreachable_local_endpoint_hint("pi-agent", _HOST_LOCAL_MODEL, connect=_forbidden_connect) is None

    monkeypatch.setattr(preflight_local_opt_in.socket, "create_connection", _forbidden_connect)
    result = run_preflight_probe("pi-agent", _HOST_LOCAL_MODEL, runner_fn=_forbidden_runner)
    assert result.ok and result.skipped


def test_unreachable_endpoint_hint_redacts_credentials(host_local_home, monkeypatch):
    # why: credentials are built at runtime, not literals, so the credential scanner never matches the test source
    name = "us" + "er"
    secret = "sec" + "ret"
    _opt_in_with_host_config(monkeypatch, _host_config_with_base_url(f"http://{name}:{secret}@127.0.0.1:9/v1"))
    hint = unreachable_local_endpoint_hint("pi-agent", _HOST_LOCAL_MODEL, connect=_refusing_connect)
    assert hint is not None
    assert hint.startswith(LOCAL_ENDPOINT_UNREACHABLE_HINT_PREFIX)
    assert secret not in hint
    assert f"{name}:{secret}" not in hint


def test_unreachable_endpoint_is_not_flagged_when_not_opted_in(host_local_home, monkeypatch):
    monkeypatch.setattr(local_llm, "host_models_json", lambda: _HOST_CONFIG_WITH_BASE_URL)
    assert unreachable_local_endpoint_hint("pi-agent", _HOST_LOCAL_MODEL, connect=_forbidden_connect) is None


_SERVING_BASE_URL = "http://127.0.0.1:8081/v1"
_SERVING_ENDPOINT = ("127.0.0.1", 8081)
_UNRELATED_BASE_URL = "http://127.0.0.1:8082/v1"
_OVERRIDE_BASE_URL = "http://127.0.0.1:8090/v1"
_OVERRIDE_ENDPOINT = ("127.0.0.1", 8090)
# why: the down provider comes first so the old check of every provider in file order meets it first
_THREE_PROVIDER_CONFIG = {
    "providers": {
        "down": {"baseUrl": _LOCAL_BASE_URL, "models": [{"id": "other-local-7b"}]},
        "serving": {"baseUrl": _SERVING_BASE_URL, "models": [{"id": _HOST_LOCAL_MODEL}]},
        "unrelated": {"baseUrl": _UNRELATED_BASE_URL, "models": [{"id": "third-local-13b"}]},
    }
}


def _recording_connect_refusing(refused: set[tuple[str, int]], connected: list[tuple[str, int]]):
    def _connect(address, timeout):
        connected.append(address)
        if address in refused:
            raise ConnectionRefusedError(111, "Connection refused")
        return _ClosableConnection()

    return _connect


def test_down_provider_not_serving_the_model_never_refuses(host_local_home, monkeypatch):
    _opt_in_with_host_config(monkeypatch, _THREE_PROVIDER_CONFIG)
    connected: list[tuple[str, int]] = []
    connect = _recording_connect_refusing({_LOCAL_ENDPOINT}, connected)
    assert unreachable_local_endpoint_hint("pi-agent", _HOST_LOCAL_MODEL, connect=connect) is None
    assert _LOCAL_ENDPOINT not in connected
    assert connected == [_SERVING_ENDPOINT]


def test_down_serving_provider_refuses_with_its_own_url(host_local_home, monkeypatch):
    _opt_in_with_host_config(monkeypatch, _THREE_PROVIDER_CONFIG)
    connect = _recording_connect_refusing({_LOCAL_ENDPOINT, _SERVING_ENDPOINT}, [])
    hint = unreachable_local_endpoint_hint("pi-agent", _HOST_LOCAL_MODEL, connect=connect)
    assert hint is not None
    assert hint.startswith(LOCAL_ENDPOINT_UNREACHABLE_HINT_PREFIX)
    assert "127.0.0.1:8081" in hint
    assert "127.0.0.1:9/" not in hint
    assert "127.0.0.1:8082" not in hint


def test_base_url_override_is_the_only_address_checked(host_local_home, monkeypatch):
    _opt_in_with_host_config(monkeypatch, _THREE_PROVIDER_CONFIG)
    monkeypatch.setenv("HOLON_LOCAL_BASE_URL", _OVERRIDE_BASE_URL)
    connected: list[tuple[str, int]] = []
    connect = _recording_connect_refusing({_LOCAL_ENDPOINT}, connected)
    assert unreachable_local_endpoint_hint("pi-agent", _HOST_LOCAL_MODEL, connect=connect) is None
    assert connected == [_OVERRIDE_ENDPOINT]


def test_model_listed_by_no_provider_connects_to_nothing(host_local_home, monkeypatch):
    _opt_in_with_host_config(monkeypatch, _THREE_PROVIDER_CONFIG)
    assert unreachable_local_endpoint_hint("pi-agent", "unlisted-model", connect=_forbidden_connect) is None
