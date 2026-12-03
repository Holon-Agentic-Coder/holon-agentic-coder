import json
import os
import stat
import tempfile
import unittest
from unittest.mock import patch

from sandbox_executor import local_llm
from sandbox_executor.agent_runner import get_runner


def _config(*models, base_url="http://localhost:8081/v1"):
    return {"providers": {"vmlx": {"baseUrl": base_url, "apiKey": "holon-local", "models": list(models)}}}


class TestBuildContainerConfig(unittest.TestCase):
    def test_every_provider_base_url_is_rewritten_and_other_fields_survive(self):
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
        config = local_llm.build_container_config(host_config, {"192.168.2.13"})
        providers = config["providers"]
        self.assertEqual(providers["vmlx"]["baseUrl"], "http://host.docker.internal:8081/v1")
        self.assertEqual(providers["vmlx"]["api"], "openai-completions")
        self.assertEqual(providers["vmlx"]["models"][0]["contextWindow"], 999424)
        # why: host credentials must never cross the sandbox boundary
        self.assertNotIn("cloud", providers)

    def test_cloud_providers_with_api_keys_are_pruned(self):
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
        config = local_llm.build_container_config(host_config)
        self.assertIn("local_ollama", config["providers"])
        self.assertNotIn("openai", config["providers"])
        self.assertNotIn("anthropic", config["providers"])
        self.assertEqual(
            config["providers"]["local_ollama"]["baseUrl"],
            "http://host.docker.internal:11434/v1",
        )
        self.assertEqual(config["providers"]["local_ollama"]["apiKey"], "holon-local")

    def test_local_provider_preserves_existing_api_key(self):
        host_config = {
            "providers": {
                "local_vllm": {
                    "baseUrl": "http://127.0.0.1:8000/v1",
                    "apiKey": "custom-secret-key",
                    "models": [{"id": "llama3"}],
                },
            },
        }
        config = local_llm.build_container_config(host_config)
        self.assertEqual(config["providers"]["local_vllm"]["apiKey"], "custom-secret-key")

    def test_only_cloud_providers_falls_back_to_synthesis(self):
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
        with patch.dict(os.environ, env, clear=True):
            config = local_llm.build_container_config(host_config)
        self.assertIn("local", config["providers"])
        self.assertNotIn("openai", config["providers"])
        self.assertEqual(config["providers"]["local"]["baseUrl"], "http://host.docker.internal:8081/v1")

    def test_host_config_is_not_mutated(self):
        host_config = {"providers": {"local": {"baseUrl": "http://localhost:11434/v1"}}}
        local_llm.build_container_config(host_config)
        self.assertEqual(host_config["providers"]["local"]["baseUrl"], "http://localhost:11434/v1")

    def test_synthesized_from_environment_when_no_host_config(self):
        env = {
            "HOLON_LOCAL_LLM": "1",
            "HOLON_LOCAL_BASE_URL": "http://localhost:11434/v1",
            "HOLON_LOCAL_MODELS": "llama3.2, qwen3:8b",
            "HOLON_LOCAL_PROVIDER": "ollama",
        }
        with patch.dict(os.environ, env, clear=True):
            config = local_llm.build_container_config(None)
        self.assertEqual(config["providers"]["ollama"]["baseUrl"], "http://host.docker.internal:11434/v1")
        self.assertEqual(
            [model["id"] for model in config["providers"]["ollama"]["models"]],
            ["llama3.2", "qwen3:8b"],
        )

    def test_missing_base_url_raises_actionable_error(self):
        with (
            patch.dict(os.environ, {"HOLON_LOCAL_LLM": "1"}, clear=True),
            self.assertRaises(local_llm.LocalLLMConfigError) as ctx,
        ):
            local_llm.build_container_config(None)
        self.assertIn("HOLON_LOCAL_BASE_URL", str(ctx.exception))

    def test_missing_model_ids_raises_actionable_error(self):
        env = {"HOLON_LOCAL_BASE_URL": "http://localhost:11434/v1"}
        with (
            patch.dict(os.environ, env, clear=True),
            self.assertRaises(local_llm.LocalLLMConfigError) as ctx,
        ):
            local_llm.build_container_config(None)
        self.assertIn("HOLON_LOCAL_MODELS", str(ctx.exception))

    def test_empty_providers_fall_back_to_synthesis(self):
        env = {"HOLON_LOCAL_BASE_URL": "http://127.0.0.1:8081/v1", "HOLON_LOCAL_MODELS": "m1"}
        with patch.dict(os.environ, env, clear=True):
            config = local_llm.build_container_config({"providers": {}})
        self.assertEqual(config["providers"]["local"]["baseUrl"], "http://host.docker.internal:8081/v1")

    def test_synthesized_config_unrewritable_endpoint_raises(self):
        env = {
            "HOLON_LOCAL_BASE_URL": "http://192.168.2.13:8081/v1",
            "HOLON_LOCAL_MODELS": "m1",
        }
        with (
            patch.dict(os.environ, env, clear=True),
            self.assertRaises(local_llm.LocalLLMConfigError) as ctx,
        ):
            local_llm.build_container_config(None)
        self.assertIn("HOLON_HOST_LOCAL_HOSTS", str(ctx.exception))


class TestPrepareAgentDir(unittest.TestCase):
    def test_writes_rewritten_models_json_with_safe_container_permissions(self):
        old_umask = os.umask(0o077)
        try:
            host_config = {
                "providers": {
                    "vmlx": {"baseUrl": "http://localhost:8081/v1", "models": [{"id": "m", "contextWindow": 32768}]}
                }
            }
            with tempfile.TemporaryDirectory() as tmp:
                dest = os.path.join(tmp, "agent")
                config = local_llm.prepare_agent_dir(dest, host_config=host_config)
                path = os.path.join(dest, "models.json")
                with open(path) as handle:
                    on_disk = json.load(handle)
                self.assertEqual(on_disk, config)
                self.assertEqual(on_disk["providers"]["vmlx"]["baseUrl"], "http://host.docker.internal:8081/v1")
                # why: a non-root container user (uid=1000) must be able to read these on Linux
                self.assertEqual(stat.S_IMODE(os.stat(dest).st_mode), 0o777)
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o644)
        finally:
            os.umask(old_umask)

    def test_container_mount_and_env_point_at_the_same_directory(self):
        mounts = local_llm.container_mount_args("/host/tmp/agent")
        self.assertEqual(mounts, ["-v", f"/host/tmp/agent:{local_llm.CONTAINER_AGENT_DIR}:rw"])
        self.assertEqual(
            local_llm.container_env("/host/tmp/agent"),
            {local_llm.ENV_PI_AGENT_DIR: local_llm.CONTAINER_AGENT_DIR},
        )

    def test_rewritten_local_hosts_reports_only_gateway_authorities(self):
        config = {
            "providers": {
                "local": {"baseUrl": "http://host.docker.internal:8081/v1"},
                "cloud": {"baseUrl": "https://api.example.com/v1"},
                "other": {"baseUrl": "http://host.docker.internal/v1"},
            },
        }
        self.assertEqual(
            local_llm.rewritten_local_hosts(config),
            ["host.docker.internal", "host.docker.internal:8081"],
        )

    def test_host_models_json_reads_preferred_layout_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            new_dir = os.path.join(tmp, ".pi", "agent")
            os.makedirs(new_dir)
            with open(os.path.join(new_dir, "models.json"), "w") as handle:
                json.dump({"providers": {"vmlx": {"baseUrl": "http://localhost:8081/v1"}}}, handle)
            with patch.object(local_llm, "pi_agent_dirs", lambda: [new_dir, os.path.join(tmp, "missing")]):
                self.assertEqual(
                    local_llm.host_models_json()["providers"]["vmlx"]["baseUrl"], "http://localhost:8081/v1"
                )

    def test_host_models_json_invalid_raises_naming_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "models.json"), "w") as handle:
                handle.write("{not json")
            with (
                patch.object(local_llm, "pi_agent_dirs", lambda: [tmp]),
                self.assertRaises(local_llm.LocalLLMConfigError) as ctx,
            ):
                local_llm.host_models_json()
        self.assertIn("models.json is not valid JSON", str(ctx.exception))
        self.assertNotIn("not json", str(ctx.exception))

    def test_pi_agent_dirs_respects_env_var(self):
        with patch.dict(os.environ, {local_llm.ENV_PI_AGENT_DIR: "/custom/pi/dir"}, clear=True):
            dirs = local_llm.pi_agent_dirs()
            self.assertEqual(dirs[0], "/custom/pi/dir")


class TestRunnerValidation(unittest.TestCase):
    def test_pi_validates_without_key_when_local_endpoint_is_configured(self):
        env = {"HOLON_LOCAL_LLM": "1", "PI_CODING_AGENT_DIR": "/home/holon/.holon-pi-agent"}
        with patch.dict(os.environ, env, clear=True), patch("os.path.exists", return_value=False):
            get_runner("pi-agent").validate()

    def test_pi_still_requires_a_key_without_local_mode(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("os.path.exists", return_value=False),
            self.assertRaises(SystemExit),
        ):
            get_runner("pi-agent").validate()

    def test_stray_opt_in_without_endpoint_does_not_mask_missing_key(self):
        env = {"HOLON_LOCAL_LLM": "1"}
        with (
            patch.dict(os.environ, env, clear=True),
            patch("os.path.exists", return_value=False),
            self.assertRaises(SystemExit),
        ):
            get_runner("pi-agent").validate()

    def test_non_pi_runners_still_require_keys_in_local_mode(self):
        # why: host-local model mode is currently pi-only
        env = {
            "HOLON_LOCAL_LLM": "1",
            "HOLON_LOCAL_BASE_URL": "http://localhost:8081/v1",
            "PI_CODING_AGENT_DIR": "/home/holon/.holon-pi-agent",
        }
        for agent_name in ("claude-agent", "opencode-agent"):
            with (
                self.subTest(agent=agent_name),
                patch.dict(os.environ, env, clear=True),
                patch("os.path.exists", return_value=False),
                self.assertRaises(SystemExit),
            ):
                get_runner(agent_name).validate()

    def test_pi_build_cmd_defaults_provider_from_local_provider(self):
        env = {
            "HOLON_LOCAL_LLM": "1",
            "HOLON_LOCAL_PROVIDER": "vmlx",
            "PI_CODING_AGENT_DIR": "/home/holon/.holon-pi-agent",
        }
        with patch.dict(os.environ, env, clear=True), patch("os.path.exists", return_value=False):
            cmd = get_runner("pi-agent").build_cmd("test-model", "prompt.txt", "intent.json", "Hello")
            self.assertIn("--provider", cmd)
            self.assertIn("vmlx", cmd)

    def test_pi_build_cmd_aligns_single_provider_from_models_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            models_file = os.path.join(tmp, "models.json")
            with open(models_file, "w") as handle:
                json.dump({"providers": {"vmlx": {"baseUrl": "http://localhost:8081/v1"}}}, handle)
            env = {"HOLON_LOCAL_LLM": "1", "PI_CODING_AGENT_DIR": tmp}
            with patch.dict(os.environ, env, clear=True), patch("os.path.exists", return_value=False):
                cmd = get_runner("pi-agent").build_cmd("test-model", "prompt.txt", "intent.json", "Hello")
                self.assertIn("--provider", cmd)
                self.assertIn("vmlx", cmd)

    def test_pi_build_cmd_aligns_local_named_provider_from_models_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            models_file = os.path.join(tmp, "models.json")
            with open(models_file, "w") as handle:
                json.dump(
                    {
                        "providers": {
                            "local": {"baseUrl": "http://localhost:8081/v1"},
                            "ollama": {"baseUrl": "http://localhost:11434/v1"},
                        }
                    },
                    handle,
                )
            env = {"HOLON_LOCAL_LLM": "1", "PI_CODING_AGENT_DIR": tmp}
            with patch.dict(os.environ, env, clear=True), patch("os.path.exists", return_value=False):
                cmd = get_runner("pi-agent").build_cmd("test-model", "prompt.txt", "intent.json", "Hello")
                self.assertIn("--provider", cmd)
                self.assertIn("local", cmd)

    def test_pi_build_cmd_multiple_providers_without_local_or_env_does_not_set_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            models_file = os.path.join(tmp, "models.json")
            with open(models_file, "w") as handle:
                json.dump(
                    {
                        "providers": {
                            "vmlx": {"baseUrl": "http://localhost:8081/v1"},
                            "ollama": {"baseUrl": "http://localhost:11434/v1"},
                        }
                    },
                    handle,
                )
            env = {"HOLON_LOCAL_LLM": "1", "PI_CODING_AGENT_DIR": tmp}
            with patch.dict(os.environ, env, clear=True), patch("os.path.exists", return_value=False):
                cmd = get_runner("pi-agent").build_cmd("test-model", "prompt.txt", "intent.json", "Hello")
                self.assertNotIn("--provider", cmd)

    def test_normalize_agent_id(self):
        self.assertEqual(local_llm.normalize_agent_id("pi-agent"), "pi")
        self.assertEqual(local_llm.normalize_agent_id("agent-pi"), "pi")
        self.assertEqual(local_llm.normalize_agent_id("Pi"), "pi")
        self.assertEqual(local_llm.normalize_agent_id("claude-agent"), "claude")


class TestModelEnvelope(unittest.TestCase):
    def apply(self, config, env=None):
        return local_llm.apply_model_envelope(config, env or {})

    def test_synthesises_quarter_of_context_window(self):
        config = _config({"id": "small", "contextWindow": 32768})
        with self.assertLogs("sandbox_executor.local_llm", level="INFO") as logs:
            (envelope,) = self.apply(config)
        entry = config["providers"]["vmlx"]["models"][0]
        self.assertEqual(entry["maxTokens"], 8192)
        self.assertEqual((envelope.max_tokens, envelope.max_tokens_source), (8192, "synthesised"))
        self.assertTrue(
            any("'small'" in line and "8192" in line and "absent in host config" in line for line in logs.output)
        )

    def test_synthesis_is_capped(self):
        config = _config({"id": "big", "contextWindow": 999424})
        (envelope,) = self.apply(config)
        self.assertEqual(envelope.max_tokens, 16384)
        self.assertEqual(config["providers"]["vmlx"]["models"][0]["maxTokens"], 16384)

    def test_valid_host_value_passes_through(self):
        config = _config({"id": "m", "contextWindow": 32768, "maxTokens": 4000})
        (envelope,) = self.apply(config)
        self.assertEqual(config["providers"]["vmlx"]["models"][0]["maxTokens"], 4000)
        self.assertEqual(envelope.envelope_line(), "model=m context=32768 max_tokens=4000 source=host")

    def test_rejects_invalid_max_tokens(self):
        for bad in (0, -1, 1.5, 4096.0, "4096", True, None, 32768 - 4096 + 1):
            with self.subTest(bad=bad), self.assertRaises(local_llm.LocalLLMConfigError) as ctx:
                self.apply(_config({"id": "m", "contextWindow": 32768, "maxTokens": bad}))
            self.assertIn("'m'", str(ctx.exception))

    def test_reserve_is_configurable(self):
        config = _config({"id": "m", "contextWindow": 32768, "maxTokens": 30000})
        (envelope,) = self.apply(config, {"HOLON_CONTEXT_RESERVE_TOKENS": "1024"})
        self.assertEqual(envelope.max_tokens, 30000)

    def test_missing_context_window_uses_env_or_fails(self):
        config = _config({"id": "m"})
        (envelope,) = self.apply(config, {"HOLON_LOCAL_CONTEXT_WINDOW": "65536"})
        self.assertEqual((envelope.context_window, envelope.max_tokens), (65536, 16384))
        self.assertEqual(config["providers"]["vmlx"]["models"][0]["contextWindow"], 65536)
        with self.assertRaises(local_llm.LocalLLMConfigError) as ctx:
            self.apply(_config({"id": "m"}))
        self.assertIn("HOLON_LOCAL_CONTEXT_WINDOW", str(ctx.exception))

    def test_invalid_context_window(self):
        for bad in (0, -5, "32768", 3.5, False):
            with self.subTest(bad=bad), self.assertRaises(local_llm.LocalLLMConfigError):
                self.apply(_config({"id": "m", "contextWindow": bad}))

    def test_reasoning_mode_from_env_host_and_default(self):
        cases = [
            ({"HOLON_REASONING_MODE": "LOW"}, {"reasoning": True}, ("low", "env"), True),
            ({}, {"reasoning": "medium"}, ("medium", "host"), True),
            ({}, {"reasoning": False}, ("off", "host"), False),
            ({}, {"reasoning": True}, ("off", "default"), False),
            ({}, {}, ("off", "default"), False),
        ]
        for env, extra, expected, flag in cases:
            with self.subTest(env=env, extra=extra):
                config = _config({"id": "m", "contextWindow": 32768, **extra})
                (envelope,) = self.apply(config, env)
                self.assertEqual((envelope.reasoning, envelope.reasoning_source), expected)
                self.assertIs(config["providers"]["vmlx"]["models"][0]["reasoning"], flag)
                self.assertEqual(envelope.reasoning_line(), f"reasoning={expected[0]} source={expected[1]}")

    def test_env_reasoning_mode_never_overrides_host_reasoning_false(self):
        config = _config(
            {"id": "plain", "contextWindow": 32768, "reasoning": False},
            {"id": "thinker", "contextWindow": 32768, "reasoning": True},
        )
        with self.assertLogs("sandbox_executor.local_llm", level="WARNING") as logs:
            plain, thinker = self.apply(config, {"HOLON_REASONING_MODE": "high"})
        self.assertEqual((plain.reasoning, plain.reasoning_source), ("off", "host"))
        self.assertEqual((thinker.reasoning, thinker.reasoning_source), ("high", "env"))
        models = config["providers"]["vmlx"]["models"]
        self.assertIs(models[0]["reasoning"], False)
        self.assertIs(models[1]["reasoning"], True)
        self.assertTrue(any("'plain'" in line and "reasoning: false" in line for line in logs.output))
        with self.assertNoLogs("sandbox_executor.local_llm", level="WARNING"):
            (envelope,) = self.apply(
                _config({"id": "m", "contextWindow": 32768, "reasoning": False}), {"HOLON_REASONING_MODE": "off"}
            )
        self.assertEqual((envelope.reasoning, envelope.reasoning_source), ("off", "host"))

    def test_invalid_reasoning_mode_raises(self):
        with self.assertRaises(local_llm.LocalLLMConfigError):
            self.apply(_config({"id": "m", "contextWindow": 32768}), {"HOLON_REASONING_MODE": "turbo"})
        with self.assertRaises(local_llm.LocalLLMConfigError):
            self.apply(_config({"id": "m", "contextWindow": 32768, "reasoning": "max"}))

    def test_prepare_agent_dir_writes_envelope_and_thinking_level(self):
        host_config = _config({"id": "m", "contextWindow": 32768})
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"HOLON_REASONING_MODE": "minimal"}, clear=True),
        ):
            dest = os.path.join(tmp, "agent")
            config = local_llm.prepare_agent_dir(dest, host_config=host_config)
            with open(os.path.join(dest, "models.json")) as f:
                on_disk = json.load(f)
            with open(os.path.join(dest, "settings.json")) as f:
                settings = json.load(f)
            self.assertEqual(on_disk["providers"]["vmlx"]["baseUrl"], "http://host.docker.internal:8081/v1")
            self.assertEqual(on_disk, config)
            entry = on_disk["providers"]["vmlx"]["models"][0]
            self.assertIsInstance(entry["maxTokens"], int)
            self.assertIs(entry["reasoning"], True)
            self.assertEqual(settings, {"defaultThinkingLevel": "minimal"})
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(dest, "settings.json")).st_mode), 0o644)
            self.assertEqual(local_llm.container_env(dest), {"PI_CODING_AGENT_DIR": local_llm.CONTAINER_AGENT_DIR})
