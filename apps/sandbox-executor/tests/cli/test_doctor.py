from __future__ import annotations

import argparse
import copy
import functools
import io
import json
import os
import sys

import pytest
from sandbox_executor import cli, doctor_setup, local_llm
from sandbox_executor.cli import doctor as cli_doctor

from tests.leak_assertions import assert_no_fragment, make_gh_probe, make_probe
from tests.test_local_llm import HEALTH_COLD, HEALTH_OFF, HEALTH_SMALL_PROMPT, HEALTH_WARM, _config, _fetcher

_SHARED_SERVER_CONFIG = {
    "providers": {
        "a": {
            "baseUrl": "http://127.0.0.1:8000/v1",
            "models": [{"id": "big", "contextWindow": 65536, "maxTokens": 16384}],
        },
        "b": {
            "baseUrl": "http://127.0.0.1:8000/anthropic",
            "models": [{"id": "small", "contextWindow": 8192, "maxTokens": 2048}],
        },
        "c": {
            "baseUrl": "http://127.0.0.1:9000/v1",
            "models": [{"id": "other", "contextWindow": 65536, "maxTokens": 8192}],
        },
    }
}

_HOST_LOCAL_MODEL = "qwen-local-72b"
_UNRECOGNISED_MODEL = "not-a-model"
_HOST_LOCAL_CONFIG = {"providers": {"local": {"models": [{"id": _HOST_LOCAL_MODEL, "contextWindow": 32768}]}}}

_USERINFO_HOSTS = ("gpu.example.com:8000/v1", "gpu.example.com:abc/v1", "h\u00f4st.example/v1")
_USERINFO_SEPS = ("", "/", "?", "#", "@")
_USERINFO_WITHHELD = ("host withheld", "is not a valid URL")
_strict_utf8_stream = functools.partial(io.TextIOWrapper, encoding="utf-8", errors="strict", write_through=True)


def _set_clean_env(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    for key in list(os.environ):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)


def _assert_userinfo_host_shown(text: str, host: str, sep: str) -> None:
    # why: a "/", "?" or "#" before the last "@" leaves no parseable authority, so the host is withheld
    if host == "gpu.example.com:8000/v1" and sep in ("", "@"):
        assert "(host gpu.example.com:8000)" in text
    else:
        assert any(marker in text for marker in _USERINFO_WITHHELD)
    assert f"***@{host}" not in text


def _build_userinfo_env(sep: str, host: str) -> tuple[dict[str, str], tuple[str, str, str]]:
    # why: #96 shows only a host validated after removing the userinfo; otherwise only the variable is named
    # why: credentials are built at runtime, not literals; the bad hosts cover the "invalid port" warning
    sample = "pw-" + "z" * 8
    head = "hd-" + "q" * 5
    name = "some" + "one"
    secret = f"{head}{sep}{sample}" if sep else sample
    env = {
        "HOLON_LOCAL_LLM": "1",
        "HOLON_LOCAL_BASE_URL": f"http://{name}:{secret}@{host}?key={sample}",
        "HOLON_LOCAL_MODELS": "m",
    }
    return env, (sample, head, name)


class TestDoctor:
    @pytest.fixture(autouse=True)
    def _bind_monkeypatch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch

    def run_doctor(self, env, fetch, host_config=None):
        out = io.StringIO()
        with self._monkeypatch.context() as mp:
            _set_clean_env(mp, env)
            mp.setattr(local_llm, "host_models_json", lambda *_args, **_kwargs: host_config)
            code = cli.report_budgets_and_envelope(fetch=fetch, out=out)
        return code, out.getvalue()

    def test_doctor_prints_envelope_and_cache_state(self):
        host_config = _config({"id": "qwen3", "contextWindow": 65536, "maxTokens": 8000})
        code, output = self.run_doctor({"HOLON_LOCAL_LLM": "1"}, _fetcher(HEALTH_WARM), host_config)
        assert code == 0
        assert "model=qwen3 context=65536 max_tokens=8000 source=host" in output
        assert "reasoning=off source=default" in output
        assert "prefill_cache=warm" in output
        assert "WARNING: model=qwen3 max_tokens=8000 exceeds" in output
        assert "budgets turn=3600s stall=90s" in output

    def test_doctor_without_mismatch_has_no_warning(self):
        env = {
            "HOLON_LOCAL_LLM": "1",
            "HOLON_LOCAL_BASE_URL": "http://localhost:11434/v1",
            "HOLON_LOCAL_MODELS": "llama",
            "HOLON_LOCAL_CONTEXT_WINDOW": "16384",
            "HOLON_REASONING_MODE": "high",
        }
        code, output = self.run_doctor(env, _fetcher(HEALTH_COLD))
        assert code == 0
        assert "model=llama context=16384 max_tokens=4096 source=synthesised" in output
        assert "reasoning=high source=env" in output
        assert "prefill_cache=cold" in output
        assert "WARNING" not in output

    def test_doctor_warns_when_context_window_exceeds_max_prompt_tokens(self):
        host_config = _config({"id": "qwen3", "contextWindow": 65536, "maxTokens": 8000})
        code, output = self.run_doctor({"HOLON_LOCAL_LLM": "1"}, _fetcher(HEALTH_SMALL_PROMPT), host_config)
        assert code == 0
        assert "WARNING: model=qwen3 context=65536 exceeds the server's max_prompt_tokens=32768" in output
        assert "max_output_tokens=16384" not in output

    @staticmethod
    def two_server_fetch(urls):
        def fetch(url, timeout):
            urls.append(url)
            limits = (4096, 32768) if ":9000" in url else (16384, 65536)
            return json.dumps(
                {
                    "prefill_cache": {"enabled": True, "entries": 0},
                    "effective_defaults": {"max_output_tokens": limits[0], "max_prompt_tokens": limits[1]},
                }
            ).encode()

        return fetch

    def test_doctor_probes_each_server_once_and_scopes_warnings(self):
        urls = []
        code, output = self.run_doctor(
            {"HOLON_LOCAL_LLM": "1"}, self.two_server_fetch(urls), copy.deepcopy(_SHARED_SERVER_CONFIG)
        )
        assert code == 0
        assert urls == ["http://127.0.0.1:8000/health", "http://127.0.0.1:9000/health"]
        gateway_lines = [line for line in output.splitlines() if line.startswith("gateway=")]
        assert gateway_lines == [
            "gateway=http://127.0.0.1:8000/health prefill_cache=cold",
            "gateway=http://127.0.0.1:9000/health prefill_cache=cold",
        ]
        warnings = [line for line in output.splitlines() if line.startswith("WARNING")]
        assert warnings == [
            "WARNING: model=other max_tokens=8192 exceeds the server's effective_defaults.max_output_tokens=4096",
            "WARNING: model=other context=65536 exceeds the server's max_prompt_tokens=32768",
        ]

    def test_unified_doctor_json_dedupes_servers_and_scopes_warnings(self):
        code, output = self.run_unified_doctor(
            {"HOLON_LOCAL_LLM": "1"},
            self.two_server_fetch([]),
            copy.deepcopy(_SHARED_SERVER_CONFIG),
            as_json=True,
        )
        assert code == 0
        payload = json.loads(output)
        assert set(payload) == {"agent", "model", "credentials", "preflight", "environment", "configuration", "setup"}
        assert set(payload["environment"]) == {"ok", "lines", "warnings"}
        lines = payload["environment"]["lines"]
        assert sum(line.startswith("gateway=http://127.0.0.1:8000/") for line in lines) == 1
        assert sum(line.startswith("gateway=http://127.0.0.1:9000/") for line in lines) == 1
        warnings = [line for line in lines if line.startswith("WARNING")]
        assert len(warnings) == 2
        assert all("model=other " in line for line in warnings)
        assert payload["environment"]["warnings"] == warnings

    def test_doctor_scopes_synthesised_provider_to_its_base_url(self):
        env = {
            "HOLON_LOCAL_LLM": "1",
            "HOLON_LOCAL_BASE_URL": "http://localhost:9000/v1",
            "HOLON_LOCAL_MODELS": "llama",
            "HOLON_LOCAL_CONTEXT_WINDOW": "65536",
        }
        urls = []
        code, output = self.run_doctor(env, self.two_server_fetch(urls))
        assert code == 0
        assert urls == ["http://localhost:9000/health"]
        assert "WARNING: model=llama context=65536 exceeds the server's max_prompt_tokens=32768" in output

    def test_doctor_reports_config_errors(self):
        code, output = self.run_doctor({"HOLON_LOCAL_LLM": "1"}, _fetcher(HEALTH_OFF), _config({"id": "m"}))
        assert code == 1
        assert "HOLON_LOCAL_CONTEXT_WINDOW" in output

    def test_doctor_with_local_mode_disabled(self):
        code, output = self.run_doctor({}, _fetcher(HEALTH_OFF))
        assert code == 0
        assert "local_llm=disabled" in output

    def run_unified_doctor(self, env, fetch, host_config=None, as_json=False, status=None):
        from sandbox_executor.preflight import PreflightResult, PreflightStatus

        status = status or PreflightStatus.OK
        probe = PreflightResult(
            status=status,
            agent="antigravity-agent",
            model="m",
            image="holon/agent-antigravity",
            exit_code=0 if status is PreflightStatus.OK else 1,
            output_excerpt="",
            hint="",
        )
        args = argparse.Namespace(
            agent="antigravity-agent", model="gemini-3.8-flash-medium", json=as_json, timeout=None
        )
        stream = _strict_utf8_stream(io.BytesIO())
        with self._monkeypatch.context() as mp:
            _set_clean_env(mp, env)
            mp.setattr(local_llm, "host_models_json", lambda *_args, **_kwargs: host_config)
            mp.setattr(cli_doctor, "run_preflight_probe", lambda *_args, **_kwargs: probe)
            mp.setattr(
                doctor_setup,
                "collect_setup_report",
                lambda *_args, **_kwargs: doctor_setup.SetupReport(
                    items=(doctor_setup.SetupItem("docker", "ok", True, "ready", ""),)
                ),
            )
            # why: a strict UTF-8 byte stream fails like a terminal on text that a StringIO would accept
            mp.setattr(sys, "stdout", stream)
            code = cli.run_doctor(args, fetch=fetch)
        return code, stream.buffer.getvalue().decode("utf-8")

    def test_unified_doctor_reports_resolution_probe_and_envelope(self):
        host_config = _config({"id": "qwen3", "contextWindow": 65536, "maxTokens": 8000})
        code, output = self.run_unified_doctor({"HOLON_LOCAL_LLM": "1"}, _fetcher(HEALTH_WARM), host_config)
        assert code == 0
        assert "Agent runner" in output
        assert "Model" in output
        assert "budgets turn=3600s stall=90s" in output
        assert "model=qwen3 context=65536 max_tokens=8000 source=host" in output
        assert "prefill_cache=warm" in output

    def test_unified_doctor_json_carries_environment_section(self):
        code, output = self.run_unified_doctor({}, _fetcher(HEALTH_OFF), as_json=True)
        assert code == 0
        payload = json.loads(output)
        assert payload["preflight"]["status"] == "ok"
        assert payload["environment"]["ok"]
        assert any(line.startswith("budgets turn=") for line in payload["environment"]["lines"])
        assert (
            "local_llm=disabled (set HOLON_LOCAL_LLM=1 to inspect the model envelope)"
            in payload["environment"]["lines"]
        )
        assert "github_graphql_remaining=unknown" in payload["environment"]["lines"]
        assert not [line for line in payload["environment"]["warnings"] if "github_graphql_remaining" in line]

    def test_unified_doctor_fails_on_envelope_config_error_even_when_probe_passes(self):
        code, output = self.run_unified_doctor({"HOLON_LOCAL_LLM": "1"}, _fetcher(HEALTH_OFF), _config({"id": "m"}))
        assert code == 1
        assert "HOLON_LOCAL_CONTEXT_WINDOW" in output

    @pytest.mark.parametrize("sep", _USERINFO_SEPS)
    @pytest.mark.parametrize("host", _USERINFO_HOSTS)
    def test_doctor_never_prints_base_url_userinfo(self, sep: str, host: str) -> None:
        env, fragments = _build_userinfo_env(sep, host)
        code, output = self.run_doctor(env, _fetcher(HEALTH_OFF))
        assert code == 1
        _assert_userinfo_host_shown(output, host, sep)
        for fragment in fragments:
            assert fragment not in output

    @pytest.mark.parametrize("sep", _USERINFO_SEPS)
    @pytest.mark.parametrize("host", _USERINFO_HOSTS)
    @pytest.mark.parametrize("as_json", (False, True))
    def test_unified_doctor_never_prints_base_url_userinfo(self, sep: str, host: str, as_json: bool) -> None:
        env, fragments = _build_userinfo_env(sep, host)
        code, output = self.run_unified_doctor(env, _fetcher(HEALTH_OFF), as_json=as_json)
        assert code == 1
        for fragment in fragments:
            assert fragment not in output
        if as_json:
            _assert_userinfo_host_shown("\n".join(json.loads(output)["environment"]["lines"]), host, sep)

    @pytest.mark.parametrize("as_json", (False, True))
    def test_unified_doctor_rejects_non_utf8_model_ids(self, as_json: bool) -> None:
        # why: a non-UTF-8 byte in HOLON_LOCAL_MODELS (surrogateescape) used to crash the text report
        env = {
            "HOLON_LOCAL_LLM": "1",
            "HOLON_LOCAL_BASE_URL": "http://127.0.0.1:1/v1",
            "HOLON_LOCAL_CONTEXT_WINDOW": "32768",
            "HOLON_LOCAL_MODELS": "m" + os.fsdecode(b"\xff"),
        }
        code, output = self.run_unified_doctor(env, _fetcher(HEALTH_OFF), as_json=as_json)
        assert code == 1
        assert "Error: HOLON_LOCAL_MODELS is not valid UTF-8 text" in output

    def test_unified_doctor_text_report_cannot_fail_to_encode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def report(fetch=None, out=None):
            print("model=bad" + chr(0xD800) + "id", file=out)
            return 0

        monkeypatch.setattr(cli_doctor, "report_budgets_and_envelope", report)
        code, output = self.run_unified_doctor({}, _fetcher(HEALTH_OFF))
        assert code == 0
        assert "model=bad\\ud800id" in output

    def test_print_encodable_leaves_encodable_text_unchanged(self):
        stream = _strict_utf8_stream(io.BytesIO())
        cli.print_encodable("h\u00f4st ok", file=stream)
        assert stream.buffer.getvalue().decode("utf-8") == "h\u00f4st ok\n"
        ascii_stream = io.TextIOWrapper(io.BytesIO(), encoding="ascii", errors="strict", write_through=True)
        cli.print_encodable("h\u00f4st", file=ascii_stream)
        assert ascii_stream.buffer.getvalue().decode("ascii") == "h\\xf4st\n"

    def test_unified_doctor_fails_when_probe_fails(self):
        from sandbox_executor.preflight import PreflightStatus

        code, output = self.run_unified_doctor({}, _fetcher(HEALTH_OFF), status=PreflightStatus.EXPIRED_KEY)
        assert code == 1
        assert "budgets turn=" in output

    def run_resolution_error_doctor(self, model: str, as_json: bool) -> tuple[int, str, str]:
        def _forbidden_probe(*_args, **_kwargs):
            raise AssertionError("the pre-flight probe must not run for an unresolved model")

        args = argparse.Namespace(agent="pi-agent", model=model, json=as_json, timeout=None)
        stdout = _strict_utf8_stream(io.BytesIO())
        stderr = _strict_utf8_stream(io.BytesIO())
        with self._monkeypatch.context() as mp:
            _set_clean_env(mp, {})
            mp.setattr(local_llm, "host_models_json", lambda *_args, **_kwargs: _HOST_LOCAL_CONFIG)
            mp.setattr(cli_doctor, "run_preflight_probe", _forbidden_probe)
            mp.setattr(
                doctor_setup,
                "collect_setup_report",
                lambda outcome, **_kwargs: doctor_setup.SetupReport(
                    items=(
                        doctor_setup.SetupItem("docker", "ok", True, "ready", ""),
                        doctor_setup.SetupItem("model", "invalid", False, "unrecognised", "holon models --agent pi"),
                    )
                ),
            )
            mp.setattr(sys, "stdout", stdout)
            mp.setattr(sys, "stderr", stderr)
            code = cli.run_doctor(args, fetch=_fetcher(HEALTH_OFF))
        return code, stdout.buffer.getvalue().decode("utf-8"), stderr.buffer.getvalue().decode("utf-8")

    def test_doctor_names_the_missing_local_opt_in_in_text_mode(self):
        code, _output, errors = self.run_resolution_error_doctor(_HOST_LOCAL_MODEL, as_json=False)
        assert code == 1
        error_lines = errors.splitlines()
        assert len(error_lines) == 2
        assert _HOST_LOCAL_MODEL in error_lines[0]
        assert "HOLON_LOCAL_LLM=1" not in error_lines[0]
        assert error_lines[1].startswith("Error: ")
        assert "HOLON_LOCAL_LLM=1" in error_lines[1]
        assert _HOST_LOCAL_MODEL in error_lines[1]

    def test_doctor_names_the_missing_local_opt_in_in_json_mode(self):
        code, output, _errors = self.run_resolution_error_doctor(_HOST_LOCAL_MODEL, as_json=True)
        assert code == 1
        payload = json.loads(output)
        assert _HOST_LOCAL_MODEL in payload["error"]
        assert "HOLON_LOCAL_LLM=1" in payload["local_opt_in"]
        assert _HOST_LOCAL_MODEL in payload["local_opt_in"]

    def test_doctor_has_no_opt_in_finding_for_a_builtin_model(self):
        code, output, _errors = self.run_resolution_error_doctor(_UNRECOGNISED_MODEL, as_json=True)
        assert code == 1
        payload = json.loads(output)
        assert "error" in payload
        assert "local_opt_in" not in payload


def test_the_doctor_command_dispatches_straight_to_the_doctor_report() -> None:
    parsed = cli.build_parser().parse_args(["doctor", "--fix"])
    assert parsed._run is cli_doctor.run_doctor
    assert parsed.fix is True


def test_doctor_exits_nonzero_when_setup_item_fails_even_if_probe_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_executor.preflight import PreflightResult, PreflightStatus

    probe = PreflightResult(
        status=PreflightStatus.OK,
        agent="antigravity-agent",
        model="gemini-3.8-flash-medium",
        image="holon/agent-antigravity",
        exit_code=0,
        output_excerpt="",
        hint="",
    )
    failing_report = doctor_setup.SetupReport(
        items=(
            doctor_setup.SetupItem("docker", "ok", True, "ready", ""),
            doctor_setup.SetupItem("github_auth", "missing", False, "no token found", doctor_setup.GITHUB_AUTH_FIX),
        )
    )
    args = argparse.Namespace(agent="antigravity-agent", model="gemini-3.8-flash-medium", json=True, timeout=None)
    stream = _strict_utf8_stream(io.BytesIO())
    with monkeypatch.context() as mp:
        _set_clean_env(mp, {})
        mp.setattr(cli_doctor, "run_preflight_probe", lambda *_a, **_kw: probe)
        mp.setattr(doctor_setup, "collect_setup_report", lambda *_a, **_kw: failing_report)
        mp.setattr(sys, "stdout", stream)
        code = cli.run_doctor(args, fetch=_fetcher(HEALTH_OFF))
    payload = json.loads(stream.buffer.getvalue().decode("utf-8"))
    assert code == 1
    assert payload["setup"]["ok"] is False
    assert payload["setup"]["items"][1]["fix"] == doctor_setup.GITHUB_AUTH_FIX


def test_doctor_fix_builds_images_then_rechecks_and_exits_based_on_remaining_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sandbox_executor.preflight import PreflightResult, PreflightStatus

    probe = PreflightResult(
        status=PreflightStatus.OK,
        agent="antigravity-agent",
        model="gemini-3.8-flash-medium",
        image="holon/agent-antigravity",
        exit_code=0,
        output_excerpt="",
        hint="",
    )
    events: list[str] = []

    def _collect_still_missing(*_args, **_kwargs) -> doctor_setup.SetupReport:
        events.append("collect")
        return doctor_setup.SetupReport(
            items=(
                doctor_setup.SetupItem("docker", "ok", True, "ready", ""),
                doctor_setup.SetupItem("github_auth", "missing", False, "no token found", doctor_setup.GITHUB_AUTH_FIX),
            )
        )

    args = argparse.Namespace(
        agent="antigravity-agent", model="gemini-3.8-flash-medium", json=False, timeout=None, fix=True
    )
    stream = _strict_utf8_stream(io.BytesIO())
    with monkeypatch.context() as mp:
        _set_clean_env(mp, {})
        mp.setattr(cli_doctor, "run_preflight_probe", lambda *_a, **_kw: probe)
        mp.setattr(doctor_setup, "run_image_fix", lambda runner: events.append(f"fix:{runner}") or None)
        mp.setattr(doctor_setup, "collect_setup_report", _collect_still_missing)
        mp.setattr(sys, "stdout", stream)
        code = cli.run_doctor(args, fetch=_fetcher(HEALTH_OFF))
    assert code == 1
    assert events == ["fix:antigravity-agent", "collect"]
    output = stream.buffer.getvalue().decode("utf-8")
    assert "Setup:" in output
    assert doctor_setup.GITHUB_AUTH_FIX in output

    events.clear()
    stream2 = _strict_utf8_stream(io.BytesIO())
    with monkeypatch.context() as mp:
        _set_clean_env(mp, {})
        mp.setattr(cli_doctor, "run_preflight_probe", lambda *_a, **_kw: probe)
        mp.setattr(doctor_setup, "run_image_fix", lambda runner: events.append(f"fix:{runner}") or None)
        mp.setattr(
            doctor_setup,
            "collect_setup_report",
            lambda *_a, **_kw: (
                events.append("collect")
                or doctor_setup.SetupReport(items=(doctor_setup.SetupItem("docker", "ok", True, "ready", ""),))
            ),
        )
        mp.setattr(sys, "stdout", stream2)
        code2 = cli.run_doctor(args, fetch=_fetcher(HEALTH_OFF))
    assert code2 == 0
    assert events == ["fix:antigravity-agent", "collect"]


def test_doctor_setup_never_leaks_secrets_in_cli_text_or_json(monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_executor.preflight import PreflightResult, PreflightStatus

    gh_secret = make_gh_probe()
    agent_secret = make_probe("k")
    probe = PreflightResult(
        status=PreflightStatus.OK,
        agent="antigravity-agent",
        model="gemini-3.8-flash-medium",
        image="holon/agent-antigravity",
        exit_code=0,
        output_excerpt="",
        hint="",
    )
    report = doctor_setup.SetupReport(
        items=(
            doctor_setup.SetupItem("docker", "ok", True, "ready", ""),
            doctor_setup.SetupItem("github_auth", "ok", True, "source=GITHUB_TOKEN", ""),
            doctor_setup.SetupItem("credential_source", "ok", True, "source=HOLON_AGENT_KEY", ""),
        )
    )
    for as_json in (False, True):
        args = argparse.Namespace(
            agent="antigravity-agent", model="gemini-3.8-flash-medium", json=as_json, timeout=None
        )
        stdout = _strict_utf8_stream(io.BytesIO())
        stderr = _strict_utf8_stream(io.BytesIO())
        with monkeypatch.context() as mp:
            _set_clean_env(mp, {"GITHUB_TOKEN": gh_secret, "HOLON_AGENT_KEY": agent_secret})
            mp.setattr(cli_doctor, "run_preflight_probe", lambda *_a, **_kw: probe)
            mp.setattr(doctor_setup, "collect_setup_report", lambda *_a, **_kw: report)
            mp.setattr(sys, "stdout", stdout)
            mp.setattr(sys, "stderr", stderr)
            code = cli.run_doctor(args, fetch=_fetcher(HEALTH_OFF))
        combined = stdout.buffer.getvalue().decode("utf-8") + stderr.buffer.getvalue().decode("utf-8")
        assert code == 0
        assert_no_fragment(combined, gh_secret)
        assert_no_fragment(combined, agent_secret)


def test_doctor_resolution_error_includes_setup_in_json_and_text(monkeypatch: pytest.MonkeyPatch) -> None:
    report = doctor_setup.SetupReport(
        items=(
            doctor_setup.SetupItem("docker", "ok", True, "ready", ""),
            doctor_setup.SetupItem("model", "invalid", False, "unrecognised", "holon models --agent pi"),
        )
    )
    for as_json in (False, True):
        args = argparse.Namespace(agent="pi-agent", model=_UNRECOGNISED_MODEL, json=as_json, timeout=None)
        stdout = _strict_utf8_stream(io.BytesIO())
        stderr = _strict_utf8_stream(io.BytesIO())
        with monkeypatch.context() as mp:
            _set_clean_env(mp, {})
            mp.setattr(local_llm, "host_models_json", lambda *_a, **_kw: _HOST_LOCAL_CONFIG)
            mp.setattr(doctor_setup, "collect_setup_report", lambda *_a, **_kw: report)
            mp.setattr(sys, "stdout", stdout)
            mp.setattr(sys, "stderr", stderr)
            code = cli.run_doctor(args, fetch=_fetcher(HEALTH_OFF))
        out = stdout.buffer.getvalue().decode("utf-8")
        assert code == 1
        if as_json:
            payload = json.loads(out)
            assert payload["setup"] == report.to_dict()
        else:
            assert "Setup:" in out
            assert "holon models --agent pi" in out
