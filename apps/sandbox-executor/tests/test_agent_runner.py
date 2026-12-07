import atexit
import builtins
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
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
    _clear_dir_contents,
    _handle_remove_readonly,
    _rmtree,
    cleanup_repo_dir,
    get_runner,
    get_workspace_dir,
    runners,
)
from sandbox_executor.exit_errors import CliRefusal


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


def test_runner_mappings(capsys: pytest.CaptureFixture[str]):
    supported_agents = ["pi", "pi-agent", "claude-agent", "antigravity-agent"]
    for agent in supported_agents:
        runner = get_runner(agent)
        assert runner is not None

    with pytest.raises(CliRefusal) as exc:
        get_runner("unsupported-agent-name")
    assert exc.value.exit_code == 1
    assert exc.value.code == 1
    assert exc.value.message == ""
    captured = capsys.readouterr()
    expected_supported = ", ".join(sorted(runners.keys()))
    assert captured.out == (
        f"Error: Unsupported agent 'unsupported-agent-name'. Supported agents are: {expected_supported}\n"
    )
    assert captured.err == ""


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
            with pytest.raises(CliRefusal):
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
        with pytest.raises(CliRefusal):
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
    with pytest.raises(CliRefusal):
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


CLAUDE_JSON_OUTPUT = ["--output-format", "json"]
CLAUDE_DEFAULT_SETTINGS = {**ATTRIBUTION_OFF, "env": {"CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": "1"}}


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
    with pytest.raises(CliRefusal) as exc:
        get_runner(agent_id).validate()
    assert exc.value.code == 1
    assert exc.value.exit_code == 1
    assert exc.value.message == ""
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
    assert os.getenv("HOLON_AGENT_PROVIDER") is None
    assert cmd[cmd.index("--provider") + 1] == expected_provider


def test_pi_local_provider_with_prompt_file_uses_scoped_override(
    pi_local_models_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    prompt_file = tmp_path / "prompt.md"
    pi_local_models_path.write_text(json.dumps({"providers": {"ollama": {}}}), encoding="utf-8")

    cmd_from_models = get_runner("pi").build_cmd("local-model", str(prompt_file), None, "prompt")
    assert cmd_from_models[cmd_from_models.index("--provider") + 1] == "ollama"
    assert os.getenv("HOLON_AGENT_PROVIDER") is None

    monkeypatch.setenv(local_llm.ENV_LOCAL_PROVIDER, "lmstudio")
    cmd_from_local_env = get_runner("pi").build_cmd("local-model", str(prompt_file), None, "prompt")
    assert cmd_from_local_env[cmd_from_local_env.index("--provider") + 1] == "lmstudio"
    assert os.getenv("HOLON_AGENT_PROVIDER") is None


def test_pi_explicit_agent_provider_takes_precedence(
    pi_local_models_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    prompt_file = tmp_path / "prompt.md"
    pi_local_models_path.write_text(json.dumps({"providers": {"ollama": {}}}), encoding="utf-8")
    monkeypatch.setenv(local_llm.ENV_LOCAL_PROVIDER, "lmstudio")
    monkeypatch.setenv("HOLON_AGENT_PROVIDER", "anthropic")

    cmd = get_runner("pi").build_cmd("local-model", str(prompt_file), None, "prompt")
    assert cmd[cmd.index("--provider") + 1] == "anthropic"
    assert os.environ["HOLON_AGENT_PROVIDER"] == "anthropic"


def test_pi_local_provider_does_not_leak_to_child_process(pi_local_models_path: Path) -> None:
    pi_local_models_path.write_text(json.dumps({"providers": {"ollama": {}}}), encoding="utf-8")
    cmd = get_runner("pi").build_cmd("local-model", None, None, "prompt")
    assert cmd[cmd.index("--provider") + 1] == "ollama"

    child = subprocess.run(
        [sys.executable, "-c", "import os; print(os.getenv('HOLON_AGENT_PROVIDER', ''))"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert child.stdout.strip() == ""


def test_rmtree_calls_shutil_rmtree_with_onexc(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured: list[tuple[str, dict[str, object]]] = []

    def fake_rmtree(path: str, **kwargs: object) -> None:
        captured.append((path, kwargs))

    monkeypatch.setattr(shutil, "rmtree", fake_rmtree)
    target = str(tmp_path / "to-remove")
    _rmtree(target)
    assert captured == [(target, {"onexc": _handle_remove_readonly})]
    assert "onerror" not in captured[0][1]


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


def test_clear_dir_contents_removes_readonly_symlink_and_nested_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target_dir = tmp_path / "work"
    nested_dir = target_dir / "sub" / "deep"
    nested_dir.mkdir(parents=True)
    readonly_file = target_dir / "readonly.txt"
    readonly_file.write_text("locked", encoding="utf-8")
    outside_target = tmp_path / "outside.txt"
    outside_target.write_text("keep", encoding="utf-8")
    symlink_entry = target_dir / "link.txt"
    symlink_entry.symlink_to(outside_target)
    (nested_dir / "file.txt").write_text("nested", encoding="utf-8")

    real_unlink, real_chmod = os.unlink, os.chmod
    retried: set[str] = set()
    chmod_calls: list[str] = []

    def flaky_unlink(path: str, *args: object, **kwargs: object) -> None:
        if path == str(readonly_file) and path not in retried:
            retried.add(path)
            raise PermissionError("read-only")
        real_unlink(path, *args, **kwargs)

    def tracking_chmod(path: str, mode: int, *args: object, **kwargs: object) -> None:
        chmod_calls.append(path)
        real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", flaky_unlink)
    monkeypatch.setattr(os, "chmod", tracking_chmod)
    _clear_dir_contents(str(target_dir))
    assert list(target_dir.iterdir()) == []
    assert outside_target.exists()
    assert str(readonly_file) in chmod_calls
    assert str(symlink_entry) not in chmod_calls

    symlink_entry.symlink_to(outside_target)
    chmod_calls.clear()
    monkeypatch.setattr(os, "unlink", lambda _p: (_ for _ in ()).throw(PermissionError("denied")))
    _clear_dir_contents(str(target_dir))
    assert chmod_calls == []
    assert "Warning: Failed to remove" in capsys.readouterr().err


def test_clear_dir_contents_error_modes_warn_or_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clear_dir_contents("/")
    assert "Warning: Refusing to perform operation on system root-level directory: /" in capsys.readouterr().err
    with pytest.raises(RuntimeError, match="Refusing to perform operation on system root-level directory"):
        _clear_dir_contents("/", raise_on_error=True)

    blocked = tmp_path / "blocked"
    blocked.mkdir()
    monkeypatch.setattr(os, "listdir", lambda _p: (_ for _ in ()).throw(PermissionError("denied")))
    _clear_dir_contents(str(blocked))
    assert f"Warning: Failed to list directory {blocked}" in capsys.readouterr().err
    with pytest.raises(PermissionError, match="denied"):
        _clear_dir_contents(str(blocked), raise_on_error=True)


def test_resolve_credentials_noop_and_claude_skips_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HOLON_AGENT_KEY", raising=False)
    monkeypatch.setenv("HOLON_SECRET_BUNDLE_PATH", str(tmp_path / "missing.json"))
    pi_runner = StandardAgentRunner("pi", "pi", "--model")
    pi_runner.resolve_credentials()
    assert os.getenv("HOLON_AGENT_KEY") is None

    bundle_path = tmp_path / "bundle.json"
    monkeypatch.setenv("HOLON_SECRET_BUNDLE_PATH", str(bundle_path))
    bundle_path.write_text(json.dumps({"agent_id": "codex", "api_key": "secret-123"}), encoding="utf-8")
    pi_runner.resolve_credentials()
    assert os.getenv("HOLON_AGENT_KEY") is None

    bundle_path.write_text(json.dumps({"agent_id": "claude", "api_key": "secret-claude"}), encoding="utf-8")
    StandardAgentRunner("claude", "claude", "--model").resolve_credentials()
    assert os.getenv("HOLON_AGENT_KEY") is None


def test_resolve_credentials_non_claude_writes_files_and_rejects_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    bundle_path = tmp_path / "bundle.json"
    bundle_path.write_text(
        json.dumps(
            {"agent_id": "pi", "api_key": "pi-api-key", "config_files": {"~/.config/pi/auth.json": '{"ok": true}'}}
        ),
        encoding="utf-8",
    )
    registered: list[object] = []
    monkeypatch.delenv("HOLON_AGENT_KEY", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("HOLON_SECRET_BUNDLE_PATH", str(bundle_path))
    monkeypatch.setattr(atexit, "register", lambda fn: registered.append(fn))

    runner = StandardAgentRunner("pi", "pi", "--model")
    runner.resolve_credentials()
    written = fake_home / ".config" / "pi" / "auth.json"
    assert os.getenv("HOLON_AGENT_KEY") == "pi-api-key"
    assert written.read_text(encoding="utf-8") == '{"ok": true}'
    assert written.stat().st_mode & 0o777 == 0o600
    assert registered == [runner.cleanup_ephemeral_credentials]
    runner.cleanup_ephemeral_credentials()
    assert not written.exists()

    secret = "ghp_" + "C" * 36
    bundle_path.write_text(
        json.dumps({"agent_id": "pi", "config_files": {f"/tmp/escape-{secret}.txt": "bad"}}),
        encoding="utf-8",
    )
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.agent_runner"):
        runner.resolve_credentials()
    assert any("Path traversal detected" in r.getMessage() for r in caplog.records)
    assert secret not in caplog.text
