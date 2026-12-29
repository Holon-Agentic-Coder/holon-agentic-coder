import json
import logging
import os
import stat
from pathlib import Path

import pytest
from sandbox_executor import local_llm, local_llm_container
from sandbox_executor.agent_runner import get_runner


def _config(*models, base_url="http://localhost:8081/v1"):
    return {"providers": {"vmlx": {"baseUrl": base_url, "apiKey": "holon-local", "models": list(models)}}}


def _replace_env(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    for key in list(os.environ):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)


def test_every_provider_base_url_is_rewritten_and_other_fields_survive() -> None:
    host_config = {
        "providers": {
            "vmlx": {
                "baseUrl": "http://192.168.2.13:8081/v1",
                "api": "openai-completions",
                "apiKey": "placeholder",
                "models": [{"id": "Qwen/Test", "contextWindow": 999424}],
            },
            "cloud": {
                "baseUrl": "https://api.example.com/v1",
                "apiKey": "$MY_KEY",
                "models": [{"id": "gpt-x"}],
            },
        },
    }
    config = local_llm_container.build_container_config(host_config, {"192.168.2.13"})
    providers = config["providers"]
    assert providers["vmlx"]["baseUrl"] == "http://host.docker.internal:8081/v1"
    assert providers["vmlx"]["api"] == "openai-completions"
    assert providers["vmlx"]["models"][0]["contextWindow"] == 999424
    # why: host credentials must never cross the sandbox boundary
    assert "cloud" not in providers


def test_cloud_providers_with_api_keys_are_pruned() -> None:
    host_config = {
        "providers": {
            "openai": {
                "baseUrl": "https://api.openai.com/v1",
                "apiKey": "sk-secret-token",
                "models": [{"id": "gpt-4o"}],
            },
            "anthropic": {
                "baseUrl": "https://api.anthropic.com/v1",
                "apiKey": "sk-ant-secret",
                "models": [{"id": "claude-3-5-sonnet"}],
            },
            "local_ollama": {
                "baseUrl": "http://127.0.0.1:11434/v1",
                "models": [{"id": "llama3.2"}],
            },
        },
    }
    config = local_llm_container.build_container_config(host_config)
    assert "local_ollama" in config["providers"]
    assert "openai" not in config["providers"]
    assert "anthropic" not in config["providers"]
    assert config["providers"]["local_ollama"]["baseUrl"] == "http://host.docker.internal:11434/v1"
    assert config["providers"]["local_ollama"]["apiKey"] == "holon-local"


def test_local_provider_preserves_existing_api_key() -> None:
    host_config = {
        "providers": {
            "local_vllm": {
                "baseUrl": "http://127.0.0.1:8000/v1",
                "apiKey": "custom-secret-key",
                "models": [{"id": "llama3"}],
            },
        },
    }
    config = local_llm_container.build_container_config(host_config)
    assert config["providers"]["local_vllm"]["apiKey"] == "custom-secret-key"


def test_only_cloud_providers_falls_back_to_synthesis(monkeypatch: pytest.MonkeyPatch) -> None:
    host_config = {
        "providers": {
            "openai": {
                "baseUrl": "https://api.openai.com/v1",
                "apiKey": "sk-secret",
            }
        }
    }
    env = {
        "HOLON_LOCAL_BASE_URL": "http://localhost:8081/v1",
        "HOLON_LOCAL_MODELS": "qwen3:8b",
    }
    _replace_env(monkeypatch, env)
    config = local_llm_container.build_container_config(host_config)
    assert "local" in config["providers"]
    assert "openai" not in config["providers"]
    assert config["providers"]["local"]["baseUrl"] == "http://host.docker.internal:8081/v1"


def test_host_config_is_not_mutated() -> None:
    host_config = {"providers": {"local": {"baseUrl": "http://localhost:11434/v1"}}}
    local_llm_container.build_container_config(host_config)
    assert host_config["providers"]["local"]["baseUrl"] == "http://localhost:11434/v1"


def test_synthesized_from_environment_when_no_host_config(monkeypatch: pytest.MonkeyPatch) -> None:
    env = {
        "HOLON_LOCAL_LLM": "1",
        "HOLON_LOCAL_BASE_URL": "http://localhost:11434/v1",
        "HOLON_LOCAL_MODELS": "llama3.2, qwen3:8b",
        "HOLON_LOCAL_PROVIDER": "ollama",
    }
    _replace_env(monkeypatch, env)
    config = local_llm_container.build_container_config(None)
    assert config["providers"]["ollama"]["baseUrl"] == "http://host.docker.internal:11434/v1"
    assert [model["id"] for model in config["providers"]["ollama"]["models"]] == ["llama3.2", "qwen3:8b"]


def test_missing_base_url_raises_actionable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _replace_env(monkeypatch, {"HOLON_LOCAL_LLM": "1"})
    with pytest.raises(local_llm.LocalLLMConfigError) as ctx:
        local_llm_container.build_container_config(None)
    assert "HOLON_LOCAL_BASE_URL" in str(ctx.value)


def test_missing_model_ids_raises_actionable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _replace_env(monkeypatch, {"HOLON_LOCAL_BASE_URL": "http://localhost:11434/v1"})
    with pytest.raises(local_llm.LocalLLMConfigError) as ctx:
        local_llm_container.build_container_config(None)
    assert "HOLON_LOCAL_MODELS" in str(ctx.value)


def test_empty_providers_fall_back_to_synthesis(monkeypatch: pytest.MonkeyPatch) -> None:
    _replace_env(monkeypatch, {"HOLON_LOCAL_BASE_URL": "http://127.0.0.1:8081/v1", "HOLON_LOCAL_MODELS": "m1"})
    config = local_llm_container.build_container_config({"providers": {}})
    assert config["providers"]["local"]["baseUrl"] == "http://host.docker.internal:8081/v1"


def test_synthesized_config_unrewritable_endpoint_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _replace_env(monkeypatch, {"HOLON_LOCAL_BASE_URL": "http://192.168.2.13:8081/v1", "HOLON_LOCAL_MODELS": "m1"})
    with pytest.raises(local_llm.LocalLLMConfigError) as ctx:
        local_llm_container.build_container_config(None)
    assert "HOLON_HOST_LOCAL_HOSTS" in str(ctx.value)


def test_writes_rewritten_models_json_with_safe_container_permissions(tmp_path: Path) -> None:
    old_umask = os.umask(0o077)
    try:
        host_config = {
            "providers": {
                "vmlx": {"baseUrl": "http://localhost:8081/v1", "models": [{"id": "m", "contextWindow": 32768}]}
            }
        }
        dest = str(tmp_path / "agent")
        config = local_llm_container.prepare_agent_dir(dest, host_config=host_config)
        path = os.path.join(dest, "models.json")
        with open(path) as handle:
            on_disk = json.load(handle)
        assert on_disk == config
        assert on_disk["providers"]["vmlx"]["baseUrl"] == "http://host.docker.internal:8081/v1"
        # why: a non-root container user (uid=1000) must be able to read these on Linux
        assert stat.S_IMODE(os.stat(dest).st_mode) == 0o777
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o644
    finally:
        os.umask(old_umask)


def test_container_mount_and_env_point_at_the_same_directory() -> None:
    mounts = local_llm_container.container_mount_args("/host/tmp/agent")
    assert mounts == ["-v", f"/host/tmp/agent:{local_llm.CONTAINER_AGENT_DIR}:rw"]
    assert local_llm_container.container_env("/host/tmp/agent") == {
        local_llm.ENV_PI_AGENT_DIR: local_llm.CONTAINER_AGENT_DIR,
    }


def test_rewritten_local_hosts_reports_only_gateway_authorities() -> None:
    config = {
        "providers": {
            "local": {"baseUrl": "http://host.docker.internal:8081/v1"},
            "cloud": {"baseUrl": "https://api.example.com/v1"},
            "other": {"baseUrl": "http://host.docker.internal/v1"},
        },
    }
    assert local_llm_container.rewritten_local_hosts(config) == ["host.docker.internal", "host.docker.internal:8081"]


def test_host_models_json_reads_preferred_layout_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    new_dir = tmp_path / ".pi" / "agent"
    new_dir.mkdir(parents=True)
    (new_dir / "models.json").write_text(
        json.dumps({"providers": {"vmlx": {"baseUrl": "http://localhost:8081/v1"}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(local_llm, "pi_agent_dirs", lambda: [str(new_dir), str(tmp_path / "missing")])
    assert local_llm.host_models_json()["providers"]["vmlx"]["baseUrl"] == "http://localhost:8081/v1"


def test_host_models_json_invalid_raises_naming_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "models.json").write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(local_llm, "pi_agent_dirs", lambda: [str(tmp_path)])
    with pytest.raises(local_llm.LocalLLMConfigError) as ctx:
        local_llm.host_models_json()
    assert "models.json is not valid JSON" in str(ctx.value)
    assert "not json" not in str(ctx.value)


def test_pi_agent_dirs_respects_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    _replace_env(monkeypatch, {local_llm.ENV_PI_AGENT_DIR: "/custom/pi/dir"})
    dirs = local_llm.pi_agent_dirs()
    assert dirs[0] == "/custom/pi/dir"


def test_pi_validates_without_key_when_local_endpoint_is_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    _replace_env(monkeypatch, {"HOLON_LOCAL_LLM": "1", "PI_CODING_AGENT_DIR": "/home/holon/.holon-pi-agent"})
    monkeypatch.setattr(os.path, "exists", lambda _path: False)
    get_runner("pi-agent").validate()


def test_pi_still_requires_a_key_without_local_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    _replace_env(monkeypatch, {})
    monkeypatch.setattr(os.path, "exists", lambda _path: False)
    with pytest.raises(SystemExit):
        get_runner("pi-agent").validate()


def test_stray_opt_in_without_endpoint_does_not_mask_missing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _replace_env(monkeypatch, {"HOLON_LOCAL_LLM": "1"})
    monkeypatch.setattr(os.path, "exists", lambda _path: False)
    with pytest.raises(SystemExit):
        get_runner("pi-agent").validate()


@pytest.mark.parametrize("agent_name", ["claude-agent", "opencode-agent"])
def test_non_pi_runners_still_require_keys_in_local_mode(agent_name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # why: host-local model mode is currently pi-only
    env = {
        "HOLON_LOCAL_LLM": "1",
        "HOLON_LOCAL_BASE_URL": "http://localhost:8081/v1",
        "PI_CODING_AGENT_DIR": "/home/holon/.holon-pi-agent",
    }
    _replace_env(monkeypatch, env)
    monkeypatch.setattr(os.path, "exists", lambda _path: False)
    with pytest.raises(SystemExit):
        get_runner(agent_name).validate()


def test_pi_build_cmd_defaults_provider_from_local_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    env = {
        "HOLON_LOCAL_LLM": "1",
        "HOLON_LOCAL_PROVIDER": "vmlx",
        "PI_CODING_AGENT_DIR": "/home/holon/.holon-pi-agent",
    }
    _replace_env(monkeypatch, env)
    monkeypatch.setattr(os.path, "exists", lambda _path: False)
    cmd = get_runner("pi-agent").build_cmd("test-model", "prompt.txt", "intent.json", "Hello")
    assert "--provider" in cmd
    assert "vmlx" in cmd


def test_pi_build_cmd_aligns_single_provider_from_models_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "models.json").write_text(
        json.dumps({"providers": {"vmlx": {"baseUrl": "http://localhost:8081/v1"}}}),
        encoding="utf-8",
    )
    _replace_env(monkeypatch, {"HOLON_LOCAL_LLM": "1", "PI_CODING_AGENT_DIR": str(tmp_path)})
    monkeypatch.setattr(os.path, "exists", lambda _path: False)
    cmd = get_runner("pi-agent").build_cmd("test-model", "prompt.txt", "intent.json", "Hello")
    assert "--provider" in cmd
    assert "vmlx" in cmd


def test_pi_build_cmd_aligns_local_named_provider_from_models_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    "local": {"baseUrl": "http://localhost:8081/v1"},
                    "ollama": {"baseUrl": "http://localhost:11434/v1"},
                }
            }
        ),
        encoding="utf-8",
    )
    _replace_env(monkeypatch, {"HOLON_LOCAL_LLM": "1", "PI_CODING_AGENT_DIR": str(tmp_path)})
    monkeypatch.setattr(os.path, "exists", lambda _path: False)
    cmd = get_runner("pi-agent").build_cmd("test-model", "prompt.txt", "intent.json", "Hello")
    assert "--provider" in cmd
    assert "local" in cmd


def test_pi_build_cmd_multiple_providers_without_local_or_env_does_not_set_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    "vmlx": {"baseUrl": "http://localhost:8081/v1"},
                    "ollama": {"baseUrl": "http://localhost:11434/v1"},
                }
            }
        ),
        encoding="utf-8",
    )
    _replace_env(monkeypatch, {"HOLON_LOCAL_LLM": "1", "PI_CODING_AGENT_DIR": str(tmp_path)})
    monkeypatch.setattr(os.path, "exists", lambda _path: False)
    cmd = get_runner("pi-agent").build_cmd("test-model", "prompt.txt", "intent.json", "Hello")
    assert "--provider" not in cmd


def test_normalize_agent_id() -> None:
    assert local_llm.normalize_agent_id("pi-agent") == "pi"
    assert local_llm.normalize_agent_id("agent-pi") == "pi"
    assert local_llm.normalize_agent_id("Pi") == "pi"
    assert local_llm.normalize_agent_id("claude-agent") == "claude"


def test_synthesises_quarter_of_context_window(caplog: pytest.LogCaptureFixture) -> None:
    config = _config({"id": "small", "contextWindow": 32768})
    with caplog.at_level(logging.INFO, logger="sandbox_executor.local_llm"):
        (envelope,) = local_llm_container.apply_model_envelope(config, {})
    entry = config["providers"]["vmlx"]["models"][0]
    assert entry["maxTokens"] == 8192
    assert (envelope.max_tokens, envelope.max_tokens_source) == (8192, "synthesised")
    assert any("'small'" in line and "8192" in line and "absent in host config" in line for line in caplog.messages)


def test_synthesis_is_capped() -> None:
    config = _config({"id": "big", "contextWindow": 999424})
    (envelope,) = local_llm_container.apply_model_envelope(config, {})
    assert envelope.max_tokens == 16384
    assert config["providers"]["vmlx"]["models"][0]["maxTokens"] == 16384


def test_valid_host_value_passes_through() -> None:
    config = _config({"id": "m", "contextWindow": 32768, "maxTokens": 4000})
    (envelope,) = local_llm_container.apply_model_envelope(config, {})
    assert config["providers"]["vmlx"]["models"][0]["maxTokens"] == 4000
    assert envelope.envelope_line() == "model=m context=32768 max_tokens=4000 source=host"


@pytest.mark.parametrize("bad", [0, -1, 1.5, 4096.0, "4096", True, None, 32768 - 4096 + 1])
def test_rejects_invalid_max_tokens(bad: object) -> None:
    with pytest.raises(local_llm.LocalLLMConfigError) as ctx:
        local_llm_container.apply_model_envelope(_config({"id": "m", "contextWindow": 32768, "maxTokens": bad}), {})
    assert "'m'" in str(ctx.value)


def test_reserve_is_configurable() -> None:
    config = _config({"id": "m", "contextWindow": 32768, "maxTokens": 30000})
    (envelope,) = local_llm_container.apply_model_envelope(config, {"HOLON_CONTEXT_RESERVE_TOKENS": "1024"})
    assert envelope.max_tokens == 30000


def test_missing_context_window_uses_env_or_fails() -> None:
    config = _config({"id": "m"})
    (envelope,) = local_llm_container.apply_model_envelope(config, {"HOLON_LOCAL_CONTEXT_WINDOW": "65536"})
    assert (envelope.context_window, envelope.max_tokens) == (65536, 16384)
    assert config["providers"]["vmlx"]["models"][0]["contextWindow"] == 65536
    with pytest.raises(local_llm.LocalLLMConfigError) as ctx:
        local_llm_container.apply_model_envelope(_config({"id": "m"}), {})
    assert "HOLON_LOCAL_CONTEXT_WINDOW" in str(ctx.value)


@pytest.mark.parametrize("bad", [0, -5, "32768", 3.5, False])
def test_invalid_context_window(bad: object) -> None:
    with pytest.raises(local_llm.LocalLLMConfigError):
        local_llm_container.apply_model_envelope(_config({"id": "m", "contextWindow": bad}), {})


@pytest.mark.parametrize(
    ("env", "extra", "expected", "flag"),
    [
        ({"HOLON_REASONING_MODE": "LOW"}, {"reasoning": True}, ("low", "env"), True),
        ({}, {"reasoning": "medium"}, ("medium", "host"), True),
        ({}, {"reasoning": False}, ("off", "host"), False),
        ({}, {"reasoning": True}, ("off", "default"), False),
        ({}, {}, ("off", "default"), False),
    ],
)
def test_reasoning_mode_from_env_host_and_default(
    env: dict[str, str],
    extra: dict[str, object],
    expected: tuple[str, str],
    flag: bool,
) -> None:
    config = _config({"id": "m", "contextWindow": 32768, **extra})
    (envelope,) = local_llm_container.apply_model_envelope(config, env)
    assert (envelope.reasoning, envelope.reasoning_source) == expected
    assert config["providers"]["vmlx"]["models"][0]["reasoning"] is flag
    assert envelope.reasoning_line() == f"reasoning={expected[0]} source={expected[1]}"


def test_env_reasoning_mode_never_overrides_host_reasoning_false(caplog: pytest.LogCaptureFixture) -> None:
    config = _config(
        {"id": "plain", "contextWindow": 32768, "reasoning": False},
        {"id": "thinker", "contextWindow": 32768, "reasoning": True},
    )
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.local_llm"):
        plain, thinker = local_llm_container.apply_model_envelope(config, {"HOLON_REASONING_MODE": "high"})
    assert (plain.reasoning, plain.reasoning_source) == ("off", "host")
    assert (thinker.reasoning, thinker.reasoning_source) == ("high", "env")
    models = config["providers"]["vmlx"]["models"]
    assert models[0]["reasoning"] is False
    assert models[1]["reasoning"] is True
    assert any("'plain'" in line and "reasoning: false" in line for line in caplog.messages)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.local_llm"):
        (envelope,) = local_llm_container.apply_model_envelope(
            _config({"id": "m", "contextWindow": 32768, "reasoning": False}), {"HOLON_REASONING_MODE": "off"}
        )
    assert not caplog.records
    assert (envelope.reasoning, envelope.reasoning_source) == ("off", "host")


def test_invalid_reasoning_mode_raises() -> None:
    with pytest.raises(local_llm.LocalLLMConfigError):
        local_llm_container.apply_model_envelope(
            _config({"id": "m", "contextWindow": 32768}), {"HOLON_REASONING_MODE": "turbo"}
        )
    with pytest.raises(local_llm.LocalLLMConfigError):
        local_llm_container.apply_model_envelope(_config({"id": "m", "contextWindow": 32768, "reasoning": "max"}), {})


def test_prepare_agent_dir_writes_envelope_and_thinking_level(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host_config = _config({"id": "m", "contextWindow": 32768})
    _replace_env(monkeypatch, {"HOLON_REASONING_MODE": "minimal"})
    dest = str(tmp_path / "agent")
    config = local_llm_container.prepare_agent_dir(dest, host_config=host_config)
    with open(os.path.join(dest, "models.json")) as f:
        on_disk = json.load(f)
    with open(os.path.join(dest, "settings.json")) as f:
        settings = json.load(f)
    assert on_disk["providers"]["vmlx"]["baseUrl"] == "http://host.docker.internal:8081/v1"
    assert on_disk == config
    entry = on_disk["providers"]["vmlx"]["models"][0]
    assert isinstance(entry["maxTokens"], int)
    assert entry["reasoning"] is True
    assert settings == {"defaultThinkingLevel": "minimal"}
    assert stat.S_IMODE(os.stat(os.path.join(dest, "settings.json")).st_mode) == 0o644
    assert local_llm_container.container_env(dest) == {"PI_CODING_AGENT_DIR": local_llm.CONTAINER_AGENT_DIR}
