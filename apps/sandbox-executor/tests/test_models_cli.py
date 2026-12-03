"""Tests for the holon models command and registry capabilities."""

from __future__ import annotations

import json

import pytest
from sandbox_executor import cli
from sandbox_executor.agent_defaults import (
    RUNNER_CAPABILITIES,
    detect_runner_auth_status,
    get_available_models_for_runner,
    get_model_capabilities,
    normalise_model_and_effort,
)
from sandbox_executor.preflight import PreflightResult, PreflightStatus
from sandbox_executor.runners import antigravity as antigravity_runner


@pytest.fixture
def reset_antigravity_discovery_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(antigravity_runner, "_DISCOVERY_CACHE", [])


def test_models_command_table_display(capsys: pytest.CaptureFixture[str]) -> None:
    """Verify that holon models executes real CLI dispatch and prints a formatted table."""
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["models"])
    assert exc_info.value.code == 0

    captured = capsys.readouterr()
    out = captured.out

    assert "Runner" in out
    assert "Canonical Model" in out
    assert "Aliases" in out
    assert "Supported Effort Levels" in out
    assert "Fallback Tier" in out
    assert "Auth / Session Detection" in out

    assert "antigravity-agent" in out
    assert "gemini-3.8-flash" in out
    assert "claude-agent" in out
    assert "claude-fable-5-2" in out
    assert "claude-opus-5-5" in out
    claude_section = out[out.index("claude-agent") :]
    assert claude_section.index("claude-fable-5-2") < claude_section.index("claude-opus-5-5")
    assert "pi-agent" in out
    assert "codex-agent" in out
    assert "gemini-agent" not in out
    assert "opencode-agent" in out
    assert "local-model" in out


def test_list_models_alias(capsys: pytest.CaptureFixture[str]) -> None:
    """Verify that holon list-models alias works identically to holon models."""
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["list-models"])
    assert exc_info.value.code == 0

    captured = capsys.readouterr()
    out = captured.out

    assert "Runner" in out
    assert "antigravity-agent" in out
    assert "claude-agent" in out


def test_models_agent_filtering_antigravity(capsys: pytest.CaptureFixture[str]) -> None:
    """Verify --agent antigravity filters output strictly to antigravity models."""
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["models", "--agent", "antigravity"])
    assert exc_info.value.code == 0

    captured = capsys.readouterr()
    out = captured.out

    assert "gemini-3.8-flash" in out
    assert "gemini-3.8-flash-medium" in out
    assert "gemini-3.8-flash-high" in out
    assert "low, medium, high" in out

    assert "claude-agent" not in out
    assert "pi-agent" not in out
    assert "codex-agent" not in out


def test_models_agent_filtering_claude(capsys: pytest.CaptureFixture[str]) -> None:
    """Verify --agent claude filters output strictly to claude models and aliases."""
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["models", "--agent", "claude"])
    assert exc_info.value.code == 0

    captured = capsys.readouterr()
    out = captured.out

    assert "claude-fable-5-2" in out
    assert "claude-opus-5-5" in out
    assert "claude-sonnet-4-6" in out
    assert "claude-haiku-4-5" in out
    assert out.index("claude-fable-5-2") < out.index("claude-opus-5-5")
    assert "fable, claude-fable" in out
    assert "opus, claude-opus" in out
    assert "sonnet" in out
    assert "haiku" in out

    assert "antigravity-agent" not in out
    assert "gemini-3.8-flash" not in out


def test_models_agent_filtering_case_insensitivity(capsys: pytest.CaptureFixture[str]) -> None:
    """Verify --agent is case-insensitive and normalises runner names."""
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["models", "--agent", "Claude"])
    assert exc_info.value.code == 0
    captured_claude = capsys.readouterr().out
    assert "claude-opus-5-5" in captured_claude

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["models", "--agent", "ANTIGRAVITY-AGENT"])
    assert exc_info.value.code == 0
    captured_agy = capsys.readouterr().out
    assert "gemini-3.8-flash" in captured_agy


def test_models_agent_filtering_pi(capsys: pytest.CaptureFixture[str]) -> None:
    """Verify --agent pi displays Pi runner models."""
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["models", "--agent", "pi"])
    assert exc_info.value.code == 0

    captured = capsys.readouterr()
    out = captured.out

    assert "pi-agent" in out
    assert "claude-opus-5-5" in out
    assert "gpt-5-codex" in out


def test_models_json_schema(capsys: pytest.CaptureFixture[str]) -> None:
    """Verify that holon models --json outputs valid JSON conforming to expected schema."""
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["models", "--json"])
    assert exc_info.value.code == 0

    captured = capsys.readouterr()
    data = json.loads(captured.out)

    assert isinstance(data, list)
    assert len(data) == len(RUNNER_CAPABILITIES)

    for entry in data:
        assert isinstance(entry["runner"], str)
        assert isinstance(entry["canonical_model"], str)
        assert isinstance(entry["aliases"], list)
        assert isinstance(entry["effort_levels"], list)
        assert isinstance(entry["fallback_tier"], str)
        assert isinstance(entry["auth_status"], str)

    claude_entries = [entry for entry in data if entry["runner"] == "claude-agent"]
    assert [entry["canonical_model"] for entry in claude_entries[:2]] == [
        "claude-fable-5-2",
        "claude-opus-5-5",
    ]
    assert claude_entries[0]["aliases"] == ["fable", "claude-fable"]
    assert claude_entries[1]["aliases"] == ["opus", "claude-opus"]


def test_models_json_filtered_agent(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    reset_antigravity_discovery_cache: None,
) -> None:
    """Verify that holon models --agent <name> --json returns filtered JSON."""
    monkeypatch.setattr(antigravity_runner.shutil, "which", lambda _name: None)
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["models", "--agent", "antigravity", "--json"])
    assert exc_info.value.code == 0

    captured = capsys.readouterr()
    data = json.loads(captured.out)

    assert len(data) == 7
    by_model = {entry["canonical_model"]: entry for entry in data}
    assert set(by_model) == {
        "gemini-4-neon",
        "gemini-4-argon",
        "gemini-4-carbon",
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.8-flash-medium",
        "gemini-3.8-flash-high",
    }
    assert by_model["gemini-4-argon"]["effort_levels"] == []
    for entry in data:
        assert entry["runner"] == "antigravity-agent"
        if entry["canonical_model"] != "gemini-4-argon":
            assert {"low", "medium", "high"}.issubset(entry["effort_levels"])


def test_leak_free_auth_status_detection(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify that secret tokens in environment are never leaked in output."""
    secret_key = "super-secret-agent-key-98765"
    anthropic_secret = "sk-ant-secret-key-12345"
    monkeypatch.setenv("HOLON_AGENT_KEY", secret_key)
    monkeypatch.setenv("ANTHROPIC_API_KEY", anthropic_secret)

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["models", "--json"])
    assert exc_info.value.code == 0

    captured = capsys.readouterr()
    raw_output = captured.out

    assert secret_key not in raw_output
    assert anthropic_secret not in raw_output

    data = json.loads(raw_output)
    for entry in data:
        assert entry["auth_status"] == "Detected (API key)"


@pytest.mark.parametrize("extra", [[], ["--json"], ["--agent", "claude"]])
def test_models_asks_the_keychain_once_however_many_claude_models_are_listed(fake_keychain, extra: list[str]) -> None:
    """Each claude auth detection may start a keychain tool, so the listing detects once per runner, not per row."""
    assert len(get_model_capabilities("claude")) > 1

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["models", *extra])
    assert exc_info.value.code == 0

    assert len(fake_keychain.calls) == 1


def test_unknown_agent_error_handling(capsys: pytest.CaptureFixture[str]) -> None:
    """Verify that invalid runner in --agent returns non-zero exit code and error message."""
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["models", "--agent", "unknown-runner"])
    assert exc_info.value.code == 1

    captured = capsys.readouterr()
    assert "Error: Unknown agent runner 'unknown-runner'" in captured.err
    assert "Supported runners:" in captured.err


def test_doctor_missing_model_suggests_holon_models(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify that holon doctor suggests running holon models when model resolution fails."""
    monkeypatch.delenv("HOLON_MODEL", raising=False)

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["doctor", "--agent", "antigravity"])
    assert exc_info.value.code == 1

    captured = capsys.readouterr()
    assert "Model is mandatory: no --model or HOLON_MODEL provided" in captured.err
    assert "Run 'holon models --agent antigravity' to inspect supported models and effort levels." in captured.err


def test_doctor_invalid_model_suggests_holon_models(capsys: pytest.CaptureFixture[str]) -> None:
    """Verify that holon doctor rejects invalid model with available choices and holon models hint."""
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["doctor", "--agent", "claude", "--model", "unsupported-model-xyz"])
    assert exc_info.value.code == 1

    captured = capsys.readouterr()
    assert "Unrecognised model 'unsupported-model-xyz' for claude-agent" in captured.err
    assert (
        "Supported models for claude-agent: claude-fable-5-2, claude-opus-5-5, claude-sonnet-4-6, claude-haiku-4-5."
        in captured.err
    )
    assert "Run 'holon models --agent claude' to inspect supported models and effort levels." in captured.err


def test_doctor_json_error_payload(capsys: pytest.CaptureFixture[str]) -> None:
    """Verify that holon doctor --json includes available models and recommendation in error payload."""
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["doctor", "--agent", "antigravity", "--model", "invalid-model", "--json"])
    assert exc_info.value.code == 1

    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert "error" in payload
    assert "available_models" in payload
    assert "hint" in payload
    assert "Run 'holon models --agent antigravity'" in payload["hint"]
    assert "gemini-3.8-flash-medium" in payload["available_models"]


def test_normalise_model_and_effort_coordination() -> None:
    """Verify suffix and effort parameter coordination without collisions."""
    model, effort = normalise_model_and_effort("antigravity", "flash", "high")
    assert model == "gemini-3.8-flash-high"
    assert effort == "high"

    model, effort = normalise_model_and_effort("antigravity", "gemini-3.8-flash-medium", None)
    assert model == "gemini-3.8-flash-medium"
    assert effort == "medium"

    model, effort = normalise_model_and_effort("antigravity", "gemini-3.8-flash-medium", "low")
    assert model == "gemini-3.8-flash-low"
    assert effort == "low"

    model, effort = normalise_model_and_effort("claude", "opus", None)
    assert model == "claude-opus-5-5"
    assert effort is None

    model, effort = normalise_model_and_effort("claude", "claude-opus", None)
    assert model == "claude-opus-5-5"
    assert effort is None

    model, effort = normalise_model_and_effort("claude", "fable", None)
    assert model == "claude-fable-5-2"
    assert effort is None

    model, effort = normalise_model_and_effort("claude", "claude-fable", None)
    assert model == "claude-fable-5-2"
    assert effort is None


def test_doctor_shows_canonical_model_and_alias_in_text_and_json(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify holon doctor shows canonical model id and alias when an alias is supplied."""
    ok_probe = PreflightResult(
        status=PreflightStatus.OK,
        agent="claude-agent",
        model="claude-fable-5-2",
        image="holon/agent-claude",
        exit_code=0,
        output_excerpt="OK",
        hint="",
    )
    probe_calls: list[tuple] = []

    def _fake_probe(*args, **_kwargs):
        probe_calls.append(args)
        return ok_probe

    monkeypatch.setattr("sandbox_executor.cli.doctor.run_preflight_probe", _fake_probe)
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["doctor", "--agent", "claude", "--model", "fable"])
    assert exc_info.value.code == 0
    assert probe_calls[-1][:2] == ("claude-agent", "claude-fable-5-2")
    text_out = capsys.readouterr().out
    assert "Model resolved to claude-fable-5-2" in text_out
    assert "fable" in text_out

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["doctor", "--agent", "claude", "--model", "fable", "--json"])
    assert exc_info.value.code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["model"]["value"] == "claude-fable-5-2"
    assert payload["model"]["source"] == "flag"
    assert "fable" in payload["model"]["reason"]


def test_detect_runner_auth_status_safe_and_opaque(
    monkeypatch: pytest.MonkeyPatch,
    reset_antigravity_discovery_cache: None,
) -> None:
    """Verify detect_runner_auth_status produces only known opaque status strings."""
    monkeypatch.setattr(antigravity_runner.shutil, "which", lambda _name: None)
    valid_statuses = {
        "Detected (session directory)",
        "Detected (API key)",
        "Detected (harness marker)",
        "Detected (local gateway)",
        "Missing / Not detected",
    }
    for cap in get_model_capabilities():
        status = detect_runner_auth_status(cap.runner)
        assert status in valid_statuses
    assert len(get_available_models_for_runner("antigravity")) == 7


def test_models_antigravity_exposes_gemini_4_and_legacy_models(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    reset_antigravity_discovery_cache: None,
) -> None:
    monkeypatch.setattr(antigravity_runner.shutil, "which", lambda _name: None)
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["models", "--agent", "antigravity"])
    assert exc_info.value.code == 0
    text_out = capsys.readouterr().out
    for model in (
        "gemini-4-neon",
        "gemini-4-carbon",
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.8-flash-medium",
        "gemini-3.8-flash-high",
    ):
        assert model in text_out

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["models", "--agent", "antigravity", "--json"])
    assert exc_info.value.code == 0
    json_models = {entry["canonical_model"] for entry in json.loads(capsys.readouterr().out)}
    assert {
        "gemini-4-neon",
        "gemini-4-carbon",
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.8-flash-medium",
        "gemini-3.8-flash-high",
    }.issubset(json_models)


def test_doctor_accepts_antigravity_gemini_4_neon(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    reset_antigravity_discovery_cache: None,
) -> None:
    monkeypatch.setattr(antigravity_runner.shutil, "which", lambda _name: None)
    ok_probe = PreflightResult(
        status=PreflightStatus.OK,
        agent="antigravity-agent",
        model="gemini-4-neon",
        image="holon/agent-antigravity",
        exit_code=0,
        output_excerpt="OK",
        hint="",
    )
    probe_calls: list[tuple] = []

    def _fake_probe(*args, **_kwargs):
        probe_calls.append(args)
        return ok_probe

    monkeypatch.setattr("sandbox_executor.cli.doctor.run_preflight_probe", _fake_probe)
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["doctor", "--agent", "antigravity-agent", "--model", "gemini-4-neon"])
    assert exc_info.value.code == 0
    assert probe_calls[-1][:2] == ("antigravity-agent", "gemini-4-neon")
    assert "Model resolved to gemini-4-neon" in capsys.readouterr().out


def test_models_claude_does_not_invoke_antigravity_discovery(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    reset_antigravity_discovery_cache: None,
) -> None:
    def _fail_if_called() -> str | None:
        raise AssertionError("antigravity discovery should not run for --agent claude")

    monkeypatch.setattr(antigravity_runner, "_run_agy_models_output", _fail_if_called)
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["models", "--agent", "claude"])
    assert exc_info.value.code == 0
    assert "claude-opus-5-5" in capsys.readouterr().out
