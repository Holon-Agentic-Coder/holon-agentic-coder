import json

import pytest
from sandbox_executor.agent_attribution import ATTRIBUTION_OFF
from sandbox_executor.agent_runner import AntigravityAgentRunner, ClaudeAgentRunner, get_runner, runners
from sandbox_executor.model_tiers import next_fallback_model
from sandbox_executor.runners import antigravity as antigravity_runner
from sandbox_executor.runners.spec import ModelCapability

from tests.test_agent_runner import CLAUDE_DEFAULT_SETTINGS, CLAUDE_JSON_OUTPUT, SETTINGS_FILE, _split_settings

CLAUDE_BYPASS = ["--allow-dangerously-skip-permissions", "--permission-mode", "bypassPermissions"]


@pytest.fixture
def claude_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.setenv("HOLON_AGENT_KEY", "dummy")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy")
    for var in ("HOLON_AGENT_SKIP_PERMISSIONS", "HOLON_AGENT_SETTINGS", "HOLON_CLAUDE_CODE_MODE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOLON_SECRET_BUNDLE_PATH", "/nonexistent/holon_auth.json")
    return monkeypatch


def test_claude_bypass_on_by_default(claude_env: pytest.MonkeyPatch) -> None:
    cmd, settings = _split_settings(get_runner("claude").build_cmd("m", "/tmp/p", "/tmp/i", "p"))
    assert cmd == ["claude", *CLAUDE_BYPASS, "--model", "m", "--settings", SETTINGS_FILE, *CLAUDE_JSON_OUTPUT, "-p"]
    assert settings == CLAUDE_DEFAULT_SETTINGS


@pytest.mark.parametrize("value", ["false", "0", "no", "off", "FALSE"])
def test_claude_bypass_opt_out(claude_env: pytest.MonkeyPatch, value: str) -> None:
    claude_env.setenv("HOLON_AGENT_SKIP_PERMISSIONS", value)
    cmd, settings = _split_settings(get_runner("claude").build_cmd("m", "/tmp/p", "/tmp/i", "p"))
    assert cmd == ["claude", "--model", "m", "--settings", SETTINGS_FILE, *CLAUDE_JSON_OUTPUT, "-p"]
    assert settings == CLAUDE_DEFAULT_SETTINGS
    assert not set(CLAUDE_BYPASS) & set(cmd)


def test_claude_bypass_ordering_is_valid(claude_env: pytest.MonkeyPatch) -> None:
    cmd = get_runner("claude").compose_cmd("m", "the prompt")
    assert cmd[0] == "claude"
    assert cmd[cmd.index("--permission-mode") + 1] == "bypassPermissions"
    assert cmd.index("--allow-dangerously-skip-permissions") < cmd.index("-p")
    assert cmd.index("--permission-mode") < cmd.index("-p")
    assert cmd[-1] == "the prompt"


def test_claude_bypass_coexists_with_settings(claude_env: pytest.MonkeyPatch) -> None:
    settings = '{"env": {"ANTHROPIC_API_KEY": "x"}}'
    claude_env.setenv("HOLON_AGENT_SETTINGS", settings)
    cmd = get_runner("claude").compose_cmd("m", "p")
    assert cmd == ["claude", *CLAUDE_BYPASS, "--model", "m", "-p", "--settings", settings, "p"]
    value = cmd[cmd.index("--settings") + 1]
    assert value == settings
    _, merged = _split_settings(get_runner("claude").build_cmd("m", None, None, "p"))
    assert merged["env"] == {"ANTHROPIC_API_KEY": "x", "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": "1"}
    assert "bypassPermissions" not in value and "skip-permissions" not in value


@pytest.mark.parametrize("builder", ["build_cmd", "build_command"])
def test_claude_inline_settings_token_stays_off_argv(claude_env: pytest.MonkeyPatch, builder: str) -> None:
    token = f"sk-ant-oat01-FAKE-test-token-{builder}"
    claude_env.setenv("HOLON_AGENT_SETTINGS", json.dumps({"env": {"CLAUDE_CODE_OAUTH_TOKEN": token}}))
    runner = get_runner("claude")
    raw = runner.build_cmd("m", None, None, "p") if builder == "build_cmd" else runner.build_command("p", "m")
    assert not any(token in part for part in raw)
    cmd, settings = _split_settings(raw)
    assert cmd.count(SETTINGS_FILE) == 1
    assert settings == {
        **ATTRIBUTION_OFF,
        "env": {"CLAUDE_CODE_OAUTH_TOKEN": token, "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": "1"},
    }


def test_claude_build_command_without_settings_equals_compose_cmd(claude_env: pytest.MonkeyPatch) -> None:
    runner = get_runner("claude")
    probe = runner.compose_cmd("m", "p")
    print_flag = probe.index("-p")
    assert runner.build_command("p", "m") == [*probe[:print_flag], *CLAUDE_JSON_OUTPUT, *probe[print_flag:]]


@pytest.mark.parametrize("settings", [None, '{"env": {"ANTHROPIC_API_KEY": "x"}}'])
def test_claude_turn_argv_requests_json_output_before_print_flag(
    claude_env: pytest.MonkeyPatch, settings: str | None
) -> None:
    if settings is not None:
        claude_env.setenv("HOLON_AGENT_SETTINGS", settings)
    runner = get_runner("claude")
    for cmd in (runner.build_cmd("m", None, None, "p"), runner.build_command("p", "m")):
        assert cmd.count("--output-format") == 1
        assert cmd[cmd.index("--output-format") + 1] == "json"
        assert cmd.index("--output-format") + 2 == cmd.index("-p")
        assert cmd.index("--permission-mode") < cmd.index("--output-format")


def test_claude_probe_argv_has_no_output_format(claude_env: pytest.MonkeyPatch) -> None:
    assert "--output-format" not in ClaudeAgentRunner().compose_cmd("m", "probe")


def test_claude_bypass_evaluated_at_build_time(claude_env: pytest.MonkeyPatch) -> None:
    runner = get_runner("claude")
    assert "bypassPermissions" in runner.compose_cmd("m", "p")
    claude_env.setenv("HOLON_AGENT_SKIP_PERMISSIONS", "false")
    assert "bypassPermissions" not in runner.compose_cmd("m", "p")
    claude_env.setenv("HOLON_AGENT_SKIP_PERMISSIONS", "yes")
    assert "bypassPermissions" in runner.compose_cmd("m", "p")


@pytest.mark.parametrize("agent", ["pi", "opencode", "codex"])
def test_other_runners_never_emit_claude_bypass(claude_env: pytest.MonkeyPatch, agent: str) -> None:
    cmd = runners[agent].compose_cmd("m", "p")
    assert not set(CLAUDE_BYPASS) & set(cmd)


def test_antigravity_probe_cmd_is_plain_text_and_turn_cmds_stream_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOLON_AGENT_EFFORT", "medium")
    runner = AntigravityAgentRunner()
    monkeypatch.setattr(runner, "validate", lambda: None)
    assert "--output-format" not in runner.compose_cmd("m", "probe")
    assert runner.build_cmd("m", None, None, "turn")[-4:] == ["--output-format", "stream-json", "-p", "turn"]
    assert runner.build_command("turn", "m")[-4:] == ["--output-format", "stream-json", "-p", "turn"]


def test_antigravity_preflight_probe_argv_requests_plain_text_reply() -> None:
    from sandbox_executor.preflight_probe_cmd import build_probe_docker_cmd

    cmd, _ = build_probe_docker_cmd("antigravity-agent", "m", "image", "probe", [])
    assert "agy" in cmd
    assert "stream-json" not in cmd


@pytest.mark.parametrize(
    ("model_name", "effort", "expect_effort"),
    [
        ("gemini-4-argon", "medium", False),
        ("argon", "medium", False),
        ("gemini-pro-orchestrator", "medium", False),
        ("gemini-4-carbon", "xhigh", False),
        ("gemini-4-neon", "xhigh", True),
        ("gemini-4-hydrogen", "medium", True),
        ("gemini-3.8-flash", "medium", True),
        ("eval-model", "medium", True),
        ("test-model", "high", True),
    ],
)
def test_antigravity_compose_cmd_gates_effort_by_capability(
    monkeypatch: pytest.MonkeyPatch,
    model_name: str,
    effort: str,
    expect_effort: bool,
) -> None:
    discovered = (
        ModelCapability(
            runner="antigravity-agent",
            canonical_model="gemini-pro-orchestrator",
            aliases=[],
            effort_levels=[],
            fallback_tier="Primary (Cloud/CLI)",
        ),
    )
    monkeypatch.setattr(antigravity_runner, "_DISCOVERY_CACHE", [discovered])
    monkeypatch.setenv("HOLON_AGENT_EFFORT", effort)
    cmd = AntigravityAgentRunner().compose_cmd(model_name, "hello", stream_json=True)
    assert cmd[-4:] == ["--output-format", "stream-json", "-p", "hello"]
    if expect_effort:
        idx = cmd.index("--effort")
        assert cmd[idx : idx + 5] == ["--effort", effort, "--output-format", "stream-json", "-p"]
    else:
        assert "--effort" not in cmd


def test_antigravity_quota_ladder_step_down_keeps_effort_on_every_rung(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(antigravity_runner, "_DISCOVERY_CACHE", [])
    monkeypatch.setattr(antigravity_runner.shutil, "which", lambda _name: None)
    monkeypatch.setenv("HOLON_AGENT_EFFORT", "medium")
    runner = AntigravityAgentRunner()

    first = "gemini-4-neon"
    second = next_fallback_model("antigravity-agent", first)
    assert second == "gemini-4-carbon"
    third = next_fallback_model("antigravity-agent", second)
    assert third == "gemini-4-hydrogen"

    for rung in (first, second, third):
        assert "--effort" in runner.compose_cmd(rung, "prompt")


AGY_1_5_23_MODEL_LINES = "\n".join(
    f"gemini-4-{family}-{effort}    Gemini 4 {family.title()} ({effort.title()})"
    for family in ("neon", "carbon", "hydrogen")
    for effort in ("low", "medium", "high")
)


def test_antigravity_quota_ladder_lists_only_models_agy_reports() -> None:
    reported = {
        capability.canonical_model for capability in antigravity_runner._parse_agy_models_output(AGY_1_5_23_MODEL_LINES)
    }
    assert set(antigravity_runner.SPEC.quota_fallback_ladder) <= reported
