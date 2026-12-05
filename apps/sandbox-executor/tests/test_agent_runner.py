import builtins
import json
import logging
import os
import re
import shutil
import stat
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from sandbox_executor import local_llm
from sandbox_executor.agent_attribution import ATTRIBUTION_OFF
from sandbox_executor.agent_runner import (
    AntigravityAgentRunner,
    ClaudeAgentRunner,
    StandardAgentRunner,
    _rmtree,
    cleanup_repo_dir,
    get_runner,
    get_workspace_dir,
    runners,
)
from sandbox_executor.model_tiers import next_fallback_model
from sandbox_executor.runners import antigravity as antigravity_runner
from sandbox_executor.runners.spec import ModelCapability


def _docker_image_available(image_name: str) -> bool:
    # why: docker run exits 125 for an unresolvable image, so rejecting only 127 would pass without running anything
    probe = subprocess.run(["docker", "image", "inspect", image_name], capture_output=True, text=True)
    return probe.returncode == 0


SETTINGS_FILE = "<private settings file>"
COMMAND_NOT_FOUND_EXIT = 127


def _split_settings(cmd: list[str]) -> tuple[list[str], dict]:
    at = cmd.index("--settings") + 1
    value = cmd[at]
    if value.startswith("{"):
        return cmd, json.loads(value)
    assert Path(value).stat().st_mode & 0o777 == 0o600
    return [*cmd[:at], SETTINGS_FILE, *cmd[at + 1 :]], json.loads(Path(value).read_text(encoding="utf-8"))


@contextmanager
def _patched_env(values: dict[str, str], *, clear: bool = False) -> Iterator[None]:
    # why: resolve_credentials() mutates os.environ directly, so snapshot/restore avoids leaking keys across tests.
    snapshot = os.environ.copy()
    try:
        if clear:
            os.environ.clear()
        os.environ.update(values)
        yield
    finally:
        os.environ.clear()
        os.environ.update(snapshot)


def test_runner_mappings():
    supported_agents = ["pi", "pi-agent", "claude-agent", "antigravity-agent"]
    for agent in supported_agents:
        runner = get_runner(agent)
        assert runner is not None

    with pytest.raises(SystemExit):
        get_runner("unsupported-agent-name")


def test_standard_runner_cmd():
    expected_commands = {
        "pi": ["pi", "-p", "--model", "gemini-3.5-flash"],
        "claude": [
            "claude",
            "--allow-dangerously-skip-permissions",
            "--permission-mode",
            "bypassPermissions",
            "--model",
            "gemini-3.5-flash",
            "--settings",
            SETTINGS_FILE,
            "--output-format",
            "json",
            "-p",
        ],
        "opencode": ["opencode", "run", "--model", "gemini-3.5-flash"],
        "codex": ["codex", "exec", "-m", "gemini-3.5-flash"],
        "antigravity": [
            "agy",
            "--dangerously-skip-permissions",
            "--model",
            "gemini-3.5-flash",
            "--effort",
            "medium",
            "--output-format",
            "stream-json",
            "-p",
            "@/tmp/prompt.md",
        ],
    }
    dummy_env = {
        "HOLON_AGENT_KEY": "dummy",
        "ANTHROPIC_API_KEY": "dummy",
    }
    with _patched_env(dummy_env):
        # why: the ambient sandbox or host env adds --settings/--effort flags to the commands
        for var in (
            "CLAUDE_CODE_OAUTH_TOKEN",
            "HOLON_AGENT_SETTINGS",
            "HOLON_AGENT_EFFORT",
            "HOLON_AGENT_SKIP_PERMISSIONS",
            "HOLON_CLAUDE_CODE_MODE",
        ):
            os.environ.pop(var, None)

        for agent_name, expected_cmd in expected_commands.items():
            runner = get_runner(agent_name)
            cmd = runner.build_cmd(
                model_name="gemini-3.5-flash",
                prompt_file="/tmp/prompt.md",
                intent_file="/tmp/intent.json",
                full_prompt="compiled prompt text",
            )
            if agent_name == "claude":
                cmd, settings = _split_settings(cmd)
                assert settings == CLAUDE_DEFAULT_SETTINGS
            assert cmd == expected_cmd


def test_runner_validation_failures(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(os.path, "exists", lambda _p: False)
    with _patched_env({}, clear=True):
        for agent_name in runners:
            runner = get_runner(agent_name)
            with pytest.raises(SystemExit):
                runner.build_cmd("model", "/tmp/p", "/tmp/i", "prompt")


def test_runner_env_vars():
    claude_env = {
        "HOLON_AGENT_SETTINGS": "/path/to/settings.json",
        "HOLON_AGENT_KEY": "dummy",
        "ANTHROPIC_API_KEY": "dummy",
    }
    with _patched_env(claude_env):
        runner = get_runner("claude")
        cmd = runner.build_cmd("claude-3", "/tmp/p", "/tmp/i", "prompt")
        assert "--settings" in cmd
        _, settings = _split_settings(cmd)
        assert settings["includeCoAuthoredBy"] is False

    codex_env = {
        "HOLON_AGENT_OSS_MODE": "true",
        "HOLON_AGENT_LOCAL_PROVIDER": "ollama",
        "HOLON_AGENT_CONFIG": "temperature=0.2",
    }
    with _patched_env(codex_env):
        runner = get_runner("codex")
        cmd = runner.build_cmd("codex-m", "/tmp/p", "/tmp/i", "prompt")
        assert "--oss" in cmd
        assert "--local-provider" in cmd
        assert "ollama" in cmd
        assert "-c" in cmd
        assert "temperature=0.2" in cmd

    # why: the pi CLI reads PI_API_KEY, which _apply_generic_token maps from HOLON_AGENT_KEY
    pi_env = {
        "HOLON_AGENT_PROVIDER": "anthropic",
        "HOLON_AGENT_KEY": "sk-ant-123",
    }
    with _patched_env(pi_env, clear=True):
        runner = get_runner("pi-agent")
        cmd = runner.build_cmd("claude-3", "/tmp/p", "/tmp/i", "prompt")
        assert "--provider" in cmd
        assert "anthropic" in cmd

    with _patched_env({"HOLON_AGENT_SKIP_PERMISSIONS": "true", "HOLON_AGENT_KEY": "dummy"}):
        runner = get_runner("antigravity")
        cmd = runner.build_cmd("gemini-3.5-flash", "/tmp/p", "/tmp/i", "prompt")
        assert "--dangerously-skip-permissions" in cmd
        assert "--effort" in cmd


def test_three_tier_fallback_contract():
    tier_env = {"HOLON_AGENT_KEY": "universal-token-123", "ANTHROPIC_API_KEY": "universal-token-123"}
    with _patched_env(tier_env, clear=True):
        for agent_name in runners:
            runner = get_runner(agent_name)
            runner.validate()


def test_secret_bundle_parsing_and_filtering(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    bundle_path = tmp_path / "holon_auth.json"
    bundle_data = {
        "agent_id": "claude",
        "api_key": "bundle-claude-key",
        "config_files": {
            "~/.config/claude/config.json": '{"setting": true}',
        },
    }
    bundle_path.write_text(json.dumps(bundle_data), encoding="utf-8")

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    env = {"HOLON_SECRET_BUNDLE_PATH": str(bundle_path), "HOME": str(fake_home)}

    with _patched_env(env, clear=True):
        runner = get_runner("claude")
        runner.validate()
        # why: the claude runner never consults HOLON_AGENT_KEY, so the bundle key is not promoted to it
        assert os.getenv("HOLON_AGENT_KEY") is None
        assert (fake_home / ".config" / "claude" / "config.json").exists()

    with _patched_env(env, clear=True):
        monkeypatch.setattr(os.path, "exists", lambda p: p == str(bundle_path))
        runner = get_runner("opencode")
        with pytest.raises(SystemExit):
            runner.validate()
        assert os.getenv("HOLON_AGENT_KEY") is None


def test_secret_bundle_path_traversal(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    bundle_path = tmp_path / "holon_auth.json"

    traversal_paths = [
        "../../etc/malicious",
        "~/../home_sibling/malicious",
    ]

    for rel_path in traversal_paths:
        bundle_data = {
            "agent_id": "claude",
            "api_key": "key",
            "config_files": {rel_path: "data"},
        }
        bundle_path.write_text(json.dumps(bundle_data), encoding="utf-8")

        env = {"HOLON_SECRET_BUNDLE_PATH": str(bundle_path), "HOME": str(fake_home)}
        caplog.clear()
        with _patched_env(env, clear=True), caplog.at_level(logging.WARNING):
            runner = get_runner("claude")
            runner.resolve_credentials()
        assert any("Path traversal detected" in rec.getMessage() for rec in caplog.records)


def test_secret_bundle_api_key_only(tmp_path: Path):
    bundle_path = tmp_path / "holon_auth.json"
    bundle_data = {
        "agent_id": "pi",
        "api_key": "bundle-pi-key",
    }
    bundle_path.write_text(json.dumps(bundle_data), encoding="utf-8")

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    env = {"HOLON_SECRET_BUNDLE_PATH": str(bundle_path), "HOME": str(fake_home)}
    with _patched_env(env, clear=True):
        runner = get_runner("pi")
        runner.validate()
        assert os.getenv("HOLON_AGENT_KEY") == "bundle-pi-key"


_AGENT_IMAGE_MAPPING = {
    "pi": "holon/agent-pi",
    "claude": "holon/agent-claude",
    "opencode": "holon/agent-opencode",
    "codex": "holon/agent-codex",
    "antigravity": "holon/agent-antigravity",
}


@pytest.mark.integration_test
@pytest.mark.parametrize("agent_id", list(runners))
def test_real_images_have_binaries(agent_id: str) -> None:
    if not shutil.which("docker"):
        pytest.skip("Docker is not available in test environment.")

    runner = runners[agent_id]
    image_name = _AGENT_IMAGE_MAPPING.get(agent_id)
    assert image_name is not None, f"Missing image mapping for agent: {agent_id}"

    if not _docker_image_available(image_name):
        pytest.skip(f"Docker image '{image_name}' is not built in this environment.")

    cmd = ["docker", "run", "--rm", image_name, runner.binary_name, "--help"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        assert result.returncode != COMMAND_NOT_FOUND_EXIT, (
            f"Binary '{runner.binary_name}' not found (exited 127) inside image '{image_name}'.\n"
            f"Stderr:\n{result.stderr}"
        )
    except subprocess.TimeoutExpired:
        # why: a timeout means the binary started and blocked waiting
        pass
    except Exception as e:
        pytest.fail(f"Failed to run container for agent {agent_id}: {e}")


@pytest.mark.integration_test
@pytest.mark.parametrize("agent_id", list(runners))
def test_real_images_get_version(agent_id: str) -> None:
    if not shutil.which("docker"):
        pytest.skip("Docker is not available in test environment.")

    image_name = _AGENT_IMAGE_MAPPING.get(agent_id)
    assert image_name is not None, f"Missing image mapping for agent: {agent_id}"

    if not _docker_image_available(image_name):
        pytest.skip(f"Docker image '{image_name}' is not built in this environment.")

    code = (
        f"from sandbox_executor.agent_runner import get_runner; "
        f"version = get_runner('{agent_id}').get_version(); "
        f"print(version)"
    )
    cmd = ["docker", "run", "--rm", image_name, "python3", "-c", code]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        assert result.returncode == 0, (
            f"Failed to run get_version() inside image '{image_name}'.\n"
            f"Stdout: {result.stdout}\nStderr: {result.stderr}"
        )
        version_str = result.stdout.strip()
        assert bool(re.search(r"\d+\.\d+\.\d+", version_str)), (
            f"Resolved version '{version_str}' inside image '{image_name}' does not match semver format."
        )
    except Exception as e:
        pytest.fail(f"Failed get_version integration test for container agent {agent_id}: {e}")


def test_get_version_success(monkeypatch: pytest.MonkeyPatch):
    runner = get_runner("pi")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="pi version 0.84.3\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    try:
        runner._resolved_version = None
        version = runner.get_version()
        assert version == "0.84.3"
        assert calls == [(["pi", "--version"], {"capture_output": True, "text": True, "timeout": 2.0})]
        assert runner.get_version() == "0.84.3"
        assert len(calls) == 1
    finally:
        runner._resolved_version = None


def test_get_version_fallback(monkeypatch: pytest.MonkeyPatch):
    runner = get_runner("claude")
    original_agent_id = runner.agent_id

    def raise_missing(*_args, **_kwargs):
        raise Exception("binary not found")

    monkeypatch.setattr(subprocess, "run", raise_missing)
    try:
        runner._resolved_version = None
        assert runner.get_version() == "unknown"

        runner._resolved_version = None
        runner.agent_id = "unknown-agent"
        assert runner.get_version() == "unknown"
    finally:
        runner._resolved_version = None
        runner.agent_id = original_agent_id


def test_get_version_nonzero_returncode(monkeypatch: pytest.MonkeyPatch):
    runner = get_runner("pi")

    def fake_run(cmd, **_kwargs):
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="pi 0.84.3", stderr="Error: execution failed")

    monkeypatch.setattr(subprocess, "run", fake_run)
    try:
        runner._resolved_version = None
        assert runner.get_version() == "unknown"
    finally:
        runner._resolved_version = None


def test_get_version_timeout(monkeypatch: pytest.MonkeyPatch):
    runner = get_runner("pi")

    def raise_timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd="pi", timeout=2.0)

    monkeypatch.setattr(subprocess, "run", raise_timeout)
    try:
        runner._resolved_version = None
        assert runner.get_version() == "unknown"
    finally:
        runner._resolved_version = None


def test_open_codex_removed():
    with pytest.raises(KeyError):
        _ = runners["open-codex"]
    with pytest.raises(SystemExit):
        get_runner("open-codex")


def test_guard_no_hardcoded_holon_agentic_coder_repo_in_src():
    src_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
    for root, _, files in os.walk(src_dir):
        for file in files:
            if file.endswith((".py", ".sh", ".json", ".md")):
                file_path = os.path.join(root, file)
                with open(file_path, encoding="utf-8", errors="ignore") as f:
                    content = f.read()
                assert "holon-agentic-coder.git" not in content, (
                    f"Found hardcoded repository 'holon-agentic-coder.git' in {file_path}"
                )


def test_guard_no_retired_reference_repo():
    src_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
    for root, _, files in os.walk(src_dir):
        for file in files:
            if file.endswith((".py", ".sh", ".json", ".md")):
                file_path = os.path.join(root, file)
                with open(file_path, encoding="utf-8", errors="ignore") as f:
                    content = f.read()
                assert "holon-agentic-coder-ref" not in content, (
                    f"Found retired reference repo 'holon-agentic-coder-ref' in {file_path}"
                )


def test_get_workspace_dir_override():
    with _patched_env({"HOLON_TARGET_WORKTREE": "/custom/workspace/path"}):
        assert get_workspace_dir() == "/custom/workspace/path"


def test_get_workspace_dir_sandbox(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(os.path, "expanduser", lambda p: p.replace("~", "/fake/home"))
    with _patched_env({"HOLON_IN_SANDBOX": "1"}, clear=True):
        assert get_workspace_dir() == "/fake/home/.holon-sandbox/workspace"


def test_get_workspace_dir_default(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(os.path, "exists", lambda _p: False)
    monkeypatch.setattr(os.path, "expanduser", lambda p: p.replace("~", "/fake/home"))
    with _patched_env({}, clear=True):
        assert get_workspace_dir() == "/fake/home/.holon/repo"


def test_cleanup_repo_dir_nonexistent(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(os.path, "lexists", lambda _p: False)
    cleanup_repo_dir("/path/does/not/exist")


def test_cleanup_repo_dir_forbidden_root():
    with pytest.raises(RuntimeError):
        cleanup_repo_dir("/etc", raise_on_error=True)


def test_cleanup_invariant_descendant_of_fixture(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    test_subdir = tmp_path / "test_repo"
    test_subdir.mkdir()
    (test_subdir / "file.txt").write_text("test", encoding="utf-8")

    cleaned_paths = []

    def spy_rmtree(path, *args, **kwargs):
        cleaned_paths.append(os.path.abspath(path))
        return _rmtree(path, *args, **kwargs)

    monkeypatch.setattr("sandbox_executor.agent_runner._rmtree", spy_rmtree)
    cleanup_repo_dir(str(test_subdir), raise_on_error=True)
    assert cleaned_paths
    for cleaned in cleaned_paths:
        assert cleaned.startswith(os.path.abspath(tmp_path)), (
            f"Invariant violated: cleanup called on {cleaned} outside {tmp_path}"
        )


def test_cleanup_ephemeral_credentials(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    runner = StandardAgentRunner("test-agent", "binary", "-m")
    real_tmp_dir = os.path.realpath(tmp_path)
    secret_file = os.path.join(real_tmp_dir, "secret.json")
    target_config = os.path.join(real_tmp_dir, "config", "test.json")
    bundle_data = {
        "agent_id": "test-agent",
        "api_key": "test-key-123",
        "config_files": {
            target_config: '{"token": "xyz"}',
        },
    }
    Path(secret_file).write_text(json.dumps(bundle_data), encoding="utf-8")

    monkeypatch.setattr(os.path, "expanduser", lambda p: p.replace("~", real_tmp_dir))
    with _patched_env({"HOLON_SECRET_BUNDLE_PATH": secret_file}):
        runner.resolve_credentials()
        assert os.path.exists(target_config)
        assert target_config in runner._ephemeral_files

        runner.cleanup_ephemeral_credentials()
        assert not os.path.exists(target_config)
        assert runner._ephemeral_files == []


CLAUDE_BYPASS = ["--allow-dangerously-skip-permissions", "--permission-mode", "bypassPermissions"]
CLAUDE_JSON_OUTPUT = ["--output-format", "json"]
CLAUDE_DEFAULT_SETTINGS = {**ATTRIBUTION_OFF, "env": {"CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": "1"}}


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
    from sandbox_executor.preflight import build_probe_docker_cmd

    cmd, _ = build_probe_docker_cmd("antigravity-agent", "m", "image", "probe", [])
    assert "agy" in cmd
    assert "stream-json" not in cmd


def _turn_compose_kwargs(runner: object) -> dict[str, bool]:
    return {"stream_json": True} if isinstance(runner, AntigravityAgentRunner) else {}


def _expected_turn_cmd(runner: StandardAgentRunner, prompt: str, model: str) -> list[str]:
    cmd = runner.compose_cmd(model, prompt, **_turn_compose_kwargs(runner))
    if not isinstance(runner, ClaudeAgentRunner):
        return cmd
    print_flag = cmd.index("-p")
    return [*cmd[:print_flag], *CLAUDE_JSON_OUTPUT, *cmd[print_flag:]]


def test_real_registered_runners_build_command_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HOLON_AGENT_SETTINGS", raising=False)
    for runner in runners.values():
        cmd_build = runner.build_command("test-prompt", "test-model")
        cmd_compose = _expected_turn_cmd(runner, "test-prompt", "test-model")

        assert cmd_build == cmd_compose

        assert isinstance(cmd_build, list)
        assert all(isinstance(arg, str) for arg in cmd_build)
        assert cmd_build[0] == runner.binary_name
        assert runner.model_flag in cmd_build
        assert "test-model" in cmd_build
        assert cmd_build[-1] == "test-prompt"

    agent_aliases = ["pi", "claude", "opencode", "codex", "antigravity-agent"]
    for alias in agent_aliases:
        runner = get_runner(alias)
        assert isinstance(runner, (StandardAgentRunner, AntigravityAgentRunner))
        cmd_build = runner.build_command("test-prompt", "test-model")
        cmd_compose = _expected_turn_cmd(runner, "test-prompt", "test-model")
        assert cmd_build == cmd_compose

    antigravity_runner = get_runner("antigravity-agent")
    assert isinstance(antigravity_runner, AntigravityAgentRunner)
    assert isinstance(antigravity_runner, StandardAgentRunner)

    monkeypatch.setenv("HOLON_AGENT_EFFORT", "high")
    monkeypatch.setenv("HOLON_AGENT_SKIP_PERMISSIONS", "true")
    cmd_build = antigravity_runner.build_command("eval-prompt", "eval-model")
    cmd_compose = antigravity_runner.compose_cmd("eval-model", "eval-prompt", stream_json=True)
    assert cmd_build == cmd_compose
    assert "--effort" in cmd_build
    assert cmd_build[cmd_build.index("--effort") + 1] == "high"
    assert "--dangerously-skip-permissions" in cmd_build

    monkeypatch.setenv("HOLON_AGENT_EFFORT", "low")
    monkeypatch.setenv("HOLON_AGENT_SKIP_PERMISSIONS", "false")
    cmd_build = antigravity_runner.build_command("eval-prompt", "eval-model")
    cmd_compose = antigravity_runner.compose_cmd("eval-model", "eval-prompt", stream_json=True)
    assert cmd_build == cmd_compose
    assert "--effort" in cmd_build
    assert cmd_build[cmd_build.index("--effort") + 1] == "low"
    assert "--dangerously-skip-permissions" not in cmd_build


def test_validate_has_no_per_agent_branch():
    import inspect

    source = inspect.getsource(StandardAgentRunner.validate)
    assert "custom_validator" not in source
    assert "agent_id ==" not in source
    assert "agent_id in" not in source
    assert "norm_id" not in source


@pytest.mark.parametrize("agent_id", sorted(runners))
def test_validate_prints_spec_message_and_exits_1(agent_id, monkeypatch, tmp_path, capsys):
    from sandbox_executor.runners import RUNNER_SPECS

    for name in list(os.environ):
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(os.path, "exists", lambda _p: False)
    with pytest.raises(SystemExit) as exc:
        get_runner(agent_id).validate()
    assert exc.value.code == 1
    assert capsys.readouterr().err == RUNNER_SPECS[agent_id].check_credentials() + "\n"


@pytest.fixture
def permissive_umask():
    previous = os.umask(0o000)
    try:
        yield
    finally:
        os.umask(previous)


def _unpack_bundle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config_files: dict[str, str]
) -> StandardAgentRunner:
    home = Path(os.path.realpath(tmp_path)) / "home"
    home.mkdir(exist_ok=True)
    bundle = tmp_path / "bundle.json"
    bundle.write_text(json.dumps({"agent_id": "test-agent", "config_files": config_files}))
    monkeypatch.setenv("HOLON_SECRET_BUNDLE_PATH", str(bundle))
    monkeypatch.setenv("HOME", str(home))
    runner = StandardAgentRunner("test-agent", "binary", "-m")
    runner.resolve_credentials()
    return runner


def test_secret_bundle_files_are_owner_only(monkeypatch, tmp_path, permissive_umask):
    home = Path(os.path.realpath(tmp_path)) / "home"
    home.mkdir()
    home_mode = stat.S_IMODE(home.stat().st_mode)
    runner = _unpack_bundle(monkeypatch, tmp_path, {"~/.config/holon/nested/a.json": '{"k": 1}'})
    target = home / ".config" / "holon" / "nested" / "a.json"
    assert target.read_text() == '{"k": 1}'
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    for directory in (home / ".config", home / ".config" / "holon", home / ".config" / "holon" / "nested"):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700, directory
    assert stat.S_IMODE(home.stat().st_mode) == home_mode
    runner.cleanup_ephemeral_credentials()
    assert not target.exists()


def test_secret_bundle_overwrites_existing_file_owner_only(monkeypatch, tmp_path, permissive_umask):
    existing = Path(os.path.realpath(tmp_path)) / "home" / ".config" / "claude" / "config.json"
    existing.parent.mkdir(parents=True)
    existing.write_text("old")
    os.chmod(existing, 0o644)
    runner = _unpack_bundle(monkeypatch, tmp_path, {"~/.config/claude/config.json": "new"})
    assert existing.read_text() == "new"
    assert stat.S_IMODE(existing.stat().st_mode) == 0o600
    runner.cleanup_ephemeral_credentials()


def test_secret_bundle_failure_warning_is_redacted(monkeypatch, tmp_path, caplog):
    secret = "ghp_" + "A" * 36

    def failing_write(_path: str, _content: str) -> None:
        raise ValueError(f"bad token {secret}")

    monkeypatch.setattr("sandbox_executor.agent_runner._write_private_file", failing_write)
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.agent_runner"):
        _unpack_bundle(monkeypatch, tmp_path, {"~/.config/claude/config.json": "x"})
    assert any("Failed to process secret bundle" in r.getMessage() for r in caplog.records)
    assert secret not in caplog.text


@pytest.fixture
def pi_local_models_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.delenv("HOLON_AGENT_PROVIDER", raising=False)
    monkeypatch.delenv(local_llm.ENV_LOCAL_PROVIDER, raising=False)
    monkeypatch.setenv("HOLON_AGENT_KEY", "dummy")
    monkeypatch.setenv("HOLON_SECRET_BUNDLE_PATH", str(tmp_path / "nonexistent_auth.json"))
    monkeypatch.setenv(local_llm.ENV_PI_AGENT_DIR, str(tmp_path))
    monkeypatch.setattr(local_llm, "local_llm_requested", lambda: True)
    return tmp_path / "models.json"


@pytest.mark.parametrize(
    ("payload", "expected_provider"),
    [
        ({"providers": {"ollama": {}}}, "ollama"),
        ({"providers": {"ollama": {}, "local": {}}}, "local"),
    ],
)
def test_pi_local_models_json_discovers_provider(
    pi_local_models_path: Path, payload: dict[str, object], expected_provider: str
) -> None:
    pi_local_models_path.write_text(json.dumps(payload), encoding="utf-8")
    cmd = get_runner("pi").build_cmd("local-model", None, None, "prompt")
    assert os.getenv("HOLON_AGENT_PROVIDER") == expected_provider
    assert cmd[cmd.index("--provider") + 1] == expected_provider


@pytest.mark.parametrize(
    "raw_content",
    [
        "{not valid json",
        "[]",
        '{"providers": null}',
        '{"providers": ["only"]}',
    ],
)
def test_pi_local_models_json_typed_parse_error_logs_warning(
    pi_local_models_path: Path, raw_content: str, caplog: pytest.LogCaptureFixture
) -> None:
    pi_local_models_path.write_text(raw_content, encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.agent_runner"):
        cmd = get_runner("pi").build_cmd("local-model", None, None, "prompt")
    assert os.getenv("HOLON_AGENT_PROVIDER") is None
    assert "--provider" not in cmd
    assert any("Failed to discover local provider from" in r.getMessage() for r in caplog.records)


def test_pi_local_models_json_oserror_warning_is_redacted(
    pi_local_models_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    pi_local_models_path.write_text('{"providers": {"ollama": {}}}', encoding="utf-8")
    secret = "ghp_" + "B" * 36
    real_open = builtins.open

    def failing_open(file, *args, **kwargs):
        if os.fspath(file) == str(pi_local_models_path):
            raise OSError(f"cannot read with token {secret}")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", failing_open)
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.agent_runner"):
        cmd = get_runner("pi").build_cmd("local-model", None, None, "prompt")
    assert os.getenv("HOLON_AGENT_PROVIDER") is None
    assert "--provider" not in cmd
    assert any("Failed to discover local provider from" in r.getMessage() for r in caplog.records)
    assert secret not in caplog.text


def test_pi_local_models_json_unexpected_exception_propagates(
    pi_local_models_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pi_local_models_path.write_text('{"providers": {"ollama": {}}}', encoding="utf-8")

    def raise_unexpected(_fp):
        raise RuntimeError("unexpected bug")

    monkeypatch.setattr(json, "load", raise_unexpected)
    with pytest.raises(RuntimeError, match="unexpected bug"):
        get_runner("pi").build_cmd("local-model", None, None, "prompt")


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
