"""Tests for the shared agent runner and model resolver (sandbox_executor.agent_defaults)."""

import dataclasses
import logging
import os

import pytest
from sandbox_executor import agent_defaults
from sandbox_executor.agent_defaults import (
    AGENT_IMAGE_MAPPING,
    DEFAULT_MODELS,
    HARNESS_MARKERS,
    LEGACY_DEFAULT_AGENT,
    LEGACY_DEFAULT_MODEL,
    NON_MARKER_VARS,
    RUNNER_CAPABILITIES,
    MissingAgentRunnerError,
    MissingModelError,
    UnmappedAgentRunnerError,
    canonical_agent_name,
    detect_harness_agent,
    detect_runner_auth_status,
    image_for_agent,
    normalise_agent_id,
    normalise_model_and_effort,
    resolve_agent_runner,
    resolve_model,
)
from sandbox_executor.runners import RUNNER_SPECS

NOT_DETECTED = "Missing / Not detected"


@pytest.mark.parametrize(
    ("explicit", "environ", "expected", "source"),
    [
        ("pi-agent", {"HOLON_AGENT": "codex-agent", "CLAUDECODE": "1"}, "pi-agent", "flag"),
        (None, {"HOLON_AGENT": "codex-agent", "CLAUDECODE": "1"}, "codex-agent", "env"),
        ("", {"HOLON_AGENT": "codex", "CLAUDECODE": "1"}, "codex-agent", "env"),
        (None, {"CLAUDECODE": "1"}, "claude-agent", "harness"),
    ],
)
def test_agent_precedence(explicit, environ, expected, source):
    res = resolve_agent_runner(explicit, environ)
    assert (res.value, res.source) == (expected, source)


def test_missing_agent_raises_error():
    with pytest.raises(MissingAgentRunnerError, match="mandatory"):
        resolve_agent_runner(None, {})


def test_missing_agent_error_mentions_how_to_fix():
    with pytest.raises(MissingAgentRunnerError) as exc_info:
        resolve_agent_runner(None, {})
    msg = str(exc_info.value)
    assert "--agent" in msg or "HOLON_AGENT" in msg


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({"PI_CODING_AGENT": "true"}, "pi-agent"),
        ({"CLAUDECODE": "1"}, "claude-agent"),
        ({"CLAUDE_CODE_ENTRYPOINT": "cli"}, "claude-agent"),
        ({"CODEX_SANDBOX": "seatbelt"}, "codex-agent"),
        ({"OPENCODE": "1"}, "opencode-agent"),
        ({"OPENCODE_SESSION": "abc"}, "opencode-agent"),
        ({"AGY_SESSION_ID": "abc"}, "antigravity-agent"),
        ({"ANTIGRAVITY_AGENT": "1"}, "antigravity-agent"),
    ],
)
def test_each_harness_marker_maps_to_its_runner(environ, expected):
    detected = detect_harness_agent(environ)
    assert detected is not None
    assert detected[0] == expected


def test_multiple_markers_use_documented_order_and_log_ignored(caplog):
    environ = {"CLAUDECODE": "1", "PI_CODING_AGENT": "true", "CODEX_SANDBOX": "x"}
    with caplog.at_level(logging.INFO, logger=agent_defaults.__name__):
        res = resolve_agent_runner(None, environ)
    assert res.value == "pi-agent"
    assert "PI_CODING_AGENT" in res.reason
    ignored = " ".join(r.getMessage() for r in caplog.records)
    assert "CLAUDECODE" in ignored
    assert "CODEX_SANDBOX" in ignored


@pytest.mark.parametrize("guard", [{"HOLON_ROLE": "executor"}, {"HOLON_IN_SANDBOX": "1"}])
def test_sandbox_guard_disables_detection(guard):
    environ = {"CLAUDECODE": "1", **guard}
    assert detect_harness_agent(environ) is None
    with pytest.raises(MissingAgentRunnerError) as exc_info:
        resolve_agent_runner(None, environ)
    assert "sandbox" in str(exc_info.value)


def test_falsy_sandbox_guard_does_not_disable_detection():
    assert detect_harness_agent({"CLAUDECODE": "1", "HOLON_IN_SANDBOX": "0"}) == ("claude-agent", "CLAUDECODE")


@pytest.mark.parametrize(
    "environ",
    [
        {"AGY_USER_TOKEN": "secret"},
        {"GOOGLE_API_KEY": "secret"},
        {"AGY_USER_TOKEN": "secret", "GOOGLE_API_KEY": "secret"},
        {"CODEX_API_KEY": "secret", "CODEX_HOME": "/home/x/.codex"},
        {"OPENCODE_API_KEY": "secret"},
        {"CLAUDECODE": "0"},
        {"CLAUDECODE": ""},
    ],
)
def test_credentials_and_falsy_values_are_not_markers(environ):
    assert detect_harness_agent(environ) is None


@pytest.mark.parametrize(
    ("name", "normalised", "canonical"),
    [
        ("antigravity", "antigravity", "antigravity-agent"),
        ("antigravity-agent", "antigravity", "antigravity-agent"),
        ("agent-pi", "pi", "pi-agent"),
        ("Claude-Agent", "claude", "claude-agent"),
    ],
)
def test_canonical_form(name, normalised, canonical):
    assert normalise_agent_id(name) == normalised
    assert canonical_agent_name(name) == canonical
    assert resolve_agent_runner(name, {}).value == canonical


def test_unmapped_runner_from_env_names_the_variable():
    with pytest.raises(UnmappedAgentRunnerError) as exc_info:
        resolve_agent_runner(None, {"HOLON_AGENT": "foo-agent"})
    message = str(exc_info.value)
    assert "HOLON_AGENT" in message
    assert "foo-agent" in message
    for runner_id in AGENT_IMAGE_MAPPING:
        assert f"{runner_id}-agent" in message


def test_unmapped_runner_from_flag_names_the_flag():
    with pytest.raises(UnmappedAgentRunnerError, match="--agent"):
        resolve_agent_runner("foo", {})
    with pytest.raises(ValueError):
        image_for_agent("foo-agent")


def test_every_mapped_runner_has_a_default_model_and_image():
    assert set(DEFAULT_MODELS) == set(AGENT_IMAGE_MAPPING)
    assert image_for_agent("claude-agent") == "holon/agent-claude"


@pytest.mark.parametrize(
    ("explicit", "environ", "expected", "source"),
    [
        ("m-flag", {"HOLON_MODEL": "m-env"}, "m-flag", "flag"),
        (None, {"HOLON_MODEL": "m-env"}, "m-env", "env"),
    ],
)
def test_model_precedence(explicit, environ, expected, source):
    res = resolve_model("claude-agent", explicit, environ)
    assert (res.value, res.source) == (expected, source)


def test_missing_model_raises_error():
    with pytest.raises(MissingModelError, match="mandatory"):
        resolve_model("claude-agent", None, {})


def test_missing_model_error_mentions_how_to_fix():
    with pytest.raises(MissingModelError) as exc_info:
        resolve_model("antigravity-agent", None, {})
    msg = str(exc_info.value)
    assert "--model" in msg or "HOLON_MODEL" in msg
    assert "gemini-3.8-flash-medium" in msg


def test_antigravity_default_model_table_entry_is_accepted_by_agy():
    assert DEFAULT_MODELS["antigravity"] != "gemini-3.5-flash"
    # The label carried by successful agy runs in the ledger, so calibration series stay continuous.
    assert DEFAULT_MODELS["antigravity"] == "gemini-3.8-flash-medium"


def test_legacy_constants_are_fixed():
    assert (LEGACY_DEFAULT_AGENT, LEGACY_DEFAULT_MODEL) == ("antigravity-agent", "gemini-3.8-flash-medium")


def test_cli_reexports_image_mapping():
    from sandbox_executor import cli

    assert cli.AGENT_IMAGE_MAPPING is AGENT_IMAGE_MAPPING


def test_claude_api_key_detection_uses_the_keychain_not_holon_agent_key(tmp_path, monkeypatch, fake_keychain):
    monkeypatch.setenv("HOME", str(tmp_path))
    bundle = tmp_path / "bundle.json"
    bundle.write_text("{}", encoding="utf-8")
    env = {"HOLON_AGENT_KEY": "fake-generic", "HOLON_SECRET_BUNDLE_PATH": str(bundle)}
    assert agent_defaults._detect_api_key_present("claude", env) is False
    assert agent_defaults._detect_api_key_present("pi", env) is True

    fake_keychain.lookup_override = (0, "  \n", "")
    assert agent_defaults._detect_api_key_present("claude", {}) is False
    fake_keychain.lookup_override = None
    fake_keychain.entry = "fake-claude-value"
    assert agent_defaults._detect_api_key_present("claude", {}) is True


def test_claude_api_key_detection_accepts_the_layered_oauth_token(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert agent_defaults._detect_api_key_present("claude", {"HOLON_AGENT_OAUTH_TOKEN": "sk-ant-oat01-fake"}) is True


@pytest.mark.parametrize(
    ("alias", "expected_canonical"),
    [
        ("fable", "claude-fable-5-2"),
        ("claude-fable", "claude-fable-5-2"),
        ("claude-fable-5-2", "claude-fable-5-2"),
        ("opus", "claude-opus-5-5"),
        ("claude-opus", "claude-opus-5-5"),
        ("claude-opus-5-5", "claude-opus-5-5"),
    ],
)
def test_claude_fable_and_opus_normalisation(alias, expected_canonical):
    assert normalise_model_and_effort("claude-agent", alias) == (expected_canonical, None)


def test_resolve_model_canonicalises_alias_and_logs_both_alias_and_canonical_id(caplog):
    with caplog.at_level(logging.INFO, logger=agent_defaults.__name__):
        res_flag = resolve_model("claude-agent", "fable", {})
    assert res_flag.value == "claude-fable-5-2"
    assert res_flag.source == "flag"
    assert "fable" in res_flag.reason
    assert "claude-fable-5-2" in res_flag.describe("Model")
    assert "fable" in res_flag.describe("Model")
    assert any("claude-fable-5-2" in r.getMessage() and "fable" in r.getMessage() for r in caplog.records)

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=agent_defaults.__name__):
        res_env = resolve_model("claude-agent", None, {"HOLON_MODEL": "claude-fable"})
    assert res_env.value == "claude-fable-5-2"
    assert res_env.source == "env"
    assert "claude-fable" in res_env.reason
    assert "claude-fable-5-2" in res_env.describe("Model")
    assert "claude-fable" in res_env.describe("Model")
    assert any("claude-fable-5-2" in r.getMessage() and "claude-fable" in r.getMessage() for r in caplog.records)


def test_default_models_per_runner_unchanged():
    assert DEFAULT_MODELS == {
        "antigravity": "gemini-3.8-flash-medium",
        "claude": "claude-opus-5-5",
        "pi": "claude-opus-5-5",
        "codex": "gpt-5-codex",
        "opencode": "anthropic/claude-opus-5-5",
    }


def test_agent_tables_pinned_and_derived_from_runner_specs():
    from sandbox_executor.agent_defaults import AGENT_TICKERS
    from sandbox_executor.runners import RUNNER_SPECS

    assert AGENT_IMAGE_MAPPING == {
        "antigravity": "holon/agent-antigravity",
        "claude": "holon/agent-claude",
        "pi": "holon/agent-pi",
        "codex": "holon/agent-codex",
        "opencode": "holon/agent-opencode",
    }
    assert AGENT_TICKERS == {"claude": "CLA", "antigravity": "ANA", "pi": "PIA"}
    assert DEFAULT_MODELS == {
        "antigravity": "gemini-3.8-flash-medium",
        "claude": "claude-opus-5-5",
        "pi": "claude-opus-5-5",
        "codex": "gpt-5-codex",
        "opencode": "anthropic/claude-opus-5-5",
    }
    assert {agent_id: spec.image for agent_id, spec in RUNNER_SPECS.items()} == AGENT_IMAGE_MAPPING
    assert {agent_id: spec.default_model for agent_id, spec in RUNNER_SPECS.items()} == DEFAULT_MODELS
    assert {agent_id: spec.ticker for agent_id, spec in RUNNER_SPECS.items() if spec.ticker} == AGENT_TICKERS


def test_runner_capabilities_are_the_spec_discovered_models_plus_local_model():
    discovered = [capability for spec in RUNNER_SPECS.values() for capability in spec.discovered_models()]
    assert [capability for capability in RUNNER_CAPABILITIES if capability.runner != "local-model"] == discovered
    assert agent_defaults.ModelCapability is type(discovered[0])
    assert [capability.runner for capability in RUNNER_CAPABILITIES].count("local-model") == 1
    assert RUNNER_CAPABILITIES[-1].canonical_model == "local-model"
    assert "local-model" not in RUNNER_SPECS


def test_harness_markers_follow_spec_marker_priority():
    by_priority = sorted(RUNNER_SPECS.values(), key=lambda spec: spec.harness_marker_priority)
    assert [spec.agent_id for spec in by_priority] == ["pi", "claude", "codex", "opencode", "antigravity"]
    derived_markers = tuple(
        (spec.agent_id, marker, match_kind) for spec in by_priority for marker, match_kind in spec.harness_markers
    )
    assert derived_markers == HARNESS_MARKERS
    assert HARNESS_MARKERS == (
        ("pi", "PI_CODING_AGENT", "exact"),
        ("claude", "CLAUDECODE", "exact"),
        ("claude", "CLAUDE_CODE_ENTRYPOINT", "exact"),
        ("codex", "CODEX_", "prefix"),
        ("opencode", "OPENCODE", "exact"),
        ("opencode", "OPENCODE_", "prefix"),
        ("antigravity", "AGY_", "prefix"),
        ("antigravity", "ANTIGRAVITY_", "prefix"),
    )


def test_non_marker_vars_are_the_union_of_spec_non_marker_env_vars():
    derived_non_markers = frozenset().union(*(spec.non_marker_env_vars for spec in RUNNER_SPECS.values()))
    assert derived_non_markers == NON_MARKER_VARS
    assert {
        "AGY_USER_TOKEN",
        "GOOGLE_API_KEY",
        "CODEX_API_KEY",
        "CODEX_HOME",
        "OPENCODE_API_KEY",
        "OPENCODE_CONFIG",
        "OPENCODE_CONFIG_DIR",
    } == NON_MARKER_VARS


@pytest.mark.parametrize("agent_id", list(RUNNER_SPECS))
def test_auth_status_reflects_runner_spec_metadata(agent_id, tmp_path, monkeypatch, fake_keychain):
    spec = RUNNER_SPECS[agent_id]
    runner = canonical_agent_name(agent_id)
    existing_paths: set[str] = set()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(os.path, "exists", lambda p: p in existing_paths)
    env = {"HOLON_SECRET_BUNDLE_PATH": str(tmp_path / "absent-bundle.json")}

    assert detect_runner_auth_status(runner, env) == NOT_DETECTED
    for variable in spec.provider_api_key_env_vars:
        assert detect_runner_auth_status(runner, {**env, variable: "fake"}) == "Detected (API key)"
    generic_key_status = "Detected (API key)" if spec.accepts_generic_agent_key else NOT_DETECTED
    assert detect_runner_auth_status(runner, {**env, "HOLON_AGENT_KEY": "fake"}) == generic_key_status
    local_gateway_status = "Detected (local gateway)" if spec.supports_local_gateway else NOT_DETECTED
    assert detect_runner_auth_status(runner, {**env, "HOLON_LOCAL_LLM": "1"}) == local_gateway_status
    for session_path in spec.session_detection_paths:
        existing_paths.clear()
        existing_paths.add(os.path.expanduser(session_path))
        assert detect_runner_auth_status(runner, env) == "Detected (session directory)"


def test_auth_status_follows_a_replaced_runner_spec(tmp_path, monkeypatch):
    opencode = RUNNER_SPECS["opencode"]
    env = {"HOLON_SECRET_BUNDLE_PATH": str(tmp_path / "absent-bundle.json"), "HOLON_LOCAL_LLM": "1"}
    assert detect_runner_auth_status("opencode-agent", env) == NOT_DETECTED

    monkeypatch.setitem(RUNNER_SPECS, "opencode", dataclasses.replace(opencode, supports_local_gateway=True))
    assert detect_runner_auth_status("opencode-agent", env) == "Detected (local gateway)"

    with_session = dataclasses.replace(opencode, session_detection_paths=(str(tmp_path),))
    monkeypatch.setitem(RUNNER_SPECS, "opencode", with_session)
    assert detect_runner_auth_status("opencode-agent", env) == "Detected (session directory)"

    monkeypatch.setitem(RUNNER_SPECS, "opencode", dataclasses.replace(opencode, api_key_detector=lambda _env: True))
    assert detect_runner_auth_status("opencode-agent", env) == "Detected (API key)"


def test_generic_agent_key_flag_is_authoritative_over_the_api_key_detector(tmp_path, monkeypatch):
    opencode = RUNNER_SPECS["opencode"]
    env = {"HOLON_SECRET_BUNDLE_PATH": str(tmp_path / "absent-bundle.json"), "HOLON_AGENT_KEY": "fake"}
    assert detect_runner_auth_status("opencode-agent", env) == "Detected (API key)"

    monkeypatch.setitem(RUNNER_SPECS, "opencode", dataclasses.replace(opencode, accepts_generic_agent_key=False))
    assert detect_runner_auth_status("opencode-agent", env) == NOT_DETECTED
    assert detect_runner_auth_status("opencode-agent", {**env, "OPENCODE_API_KEY": "fake"}) == "Detected (API key)"

    rejecting_detector = dataclasses.replace(opencode, api_key_detector=lambda _env: False)
    monkeypatch.setitem(RUNNER_SPECS, "opencode", rejecting_detector)
    assert detect_runner_auth_status("opencode-agent", env) == "Detected (API key)"

    monkeypatch.setitem(
        RUNNER_SPECS, "opencode", dataclasses.replace(rejecting_detector, accepts_generic_agent_key=False)
    )
    assert detect_runner_auth_status("opencode-agent", env) == NOT_DETECTED


def test_model_normalisation_delegates_to_the_runner_spec_normalizer(monkeypatch):
    assert normalise_model_and_effort("codex-agent", "codex", "high") == ("gpt-5-codex", None)
    with_normalizer = dataclasses.replace(
        RUNNER_SPECS["codex"], model_normalizer=lambda canonical, effort: (f"{canonical}@{effort}", effort)
    )
    monkeypatch.setitem(RUNNER_SPECS, "codex", with_normalizer)
    assert normalise_model_and_effort("codex-agent", "codex", "high") == ("gpt-5-codex@high", "high")
    assert normalise_model_and_effort("unregistered-agent", "some-model", "high") == ("some-model", None)
