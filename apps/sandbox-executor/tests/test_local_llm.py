import io
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from sandbox_executor import cli, local_llm
from sandbox_executor.launcher import proxy_paths, root_ca, sidecar

from tests.env_file_capture import DockerEnvFileRecorder
from tests.leak_assertions import assert_no_fragment, make_probe
from tests.test_local_llm_config import _config
from tests.test_local_llm_health import HEALTH_COLD, HEALTH_OFF, HEALTH_SMALL_PROMPT, HEALTH_WARM, _fetcher

__all__ = ["HEALTH_COLD", "HEALTH_OFF", "HEALTH_SMALL_PROMPT", "HEALTH_WARM", "_config", "_fetcher"]


class TestLauncherIntegration(unittest.TestCase):
    def setUp(self):
        # why: per-test dirs; a fixed path would be shared by parallel workers
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.default_agent_dir = os.path.join(tmp.name, "holon-pi-agent-test")
        self.generated_agent_dir = os.path.join(tmp.name, "generated-agent")
        os.mkdir(self.default_agent_dir)
        os.mkdir(self.generated_agent_dir)

    def _run(self, env, mounts=None, tr_envs=None, mkdtemp_dir=None, agent_id="pi", token_reduce=False):  # noqa: PLR0913
        # why: synthesised model entries declare no contextWindow; the envelope needs one
        merged_env = {
            "GITHUB_TOKEN": "mock-token",
            "HOLON_LOCAL_CONTEXT_WINDOW": "32768",
            **env,
        }
        with (
            patch("shutil.which", side_effect=lambda name: "/usr/bin/docker" if name == "docker" else None),
            patch("subprocess.run", side_effect=(docker := DockerEnvFileRecorder())) as mock_run,
            patch("sandbox_executor.launcher.mounts.get_agent_session_mounts", side_effect=mounts or (lambda _: [])),
            patch.object(cli.git_flow, "sandbox_worktree_mounts", return_value=[]),
            patch.object(sidecar, "get_token_reduction_mounts_and_envs", return_value=([], dict(tr_envs or {}))),
            patch.object(tempfile, "mkdtemp", return_value=mkdtemp_dir or self.default_agent_dir),
            patch("shutil.rmtree") as mock_rmtree,
            patch.dict(os.environ, merged_env, clear=True),
        ):
            code = cli.run_docker_container(
                "planner",
                f"holon/agent-{agent_id}",
                ["branch", f"{agent_id}-agent", "m"],
                agent_id=agent_id,
                token_reduce=token_reduce,
            )
        args = mock_run.call_args[0][0] if mock_run.called else []
        self.assertFalse(any(a.startswith("HOLON_") for a in args))
        self.forwarded = docker.env_files[-1] if docker.env_files else {}
        return code, args, mock_rmtree

    def test_gateway_host_mapping_is_added_to_every_run(self):
        code, args, _ = self._run({})
        self.assertEqual(code, 0)
        # why: the flag is only emitted on Linux; Docker Desktop already resolves the name
        if sys.platform not in ("darwin", "win32"):
            self.assertIn("--add-host", args)
            self.assertIn("host.docker.internal:host-gateway", args)

    def test_gateway_host_mapping_not_duplicated_with_token_reduce(self):
        with patch.object(sys, "platform", "linux"):
            code, args, _ = self._run({}, token_reduce=True)
            self.assertEqual(code, 0)
            self.assertEqual(args.count("host.docker.internal:host-gateway"), 1)
            self.assertEqual(args.count("--add-host"), 1 + len(cli.BLOCKED_METADATA_HOSTS))

    def test_setup_token_reduction_proxy_excludes_gateway_host_args(self):
        # why: the proxy writes cache dirs under the repo root and home; keep them in this test's dir
        root = os.path.dirname(self.default_agent_dir)
        with (
            patch.object(proxy_paths, "_find_git_root", return_value=os.path.join(root, "repo")),
            patch.object(os.path, "expanduser", lambda path: os.path.join(root, "home", path.lstrip("~/"))),
            patch.object(root_ca, "generate_root_ca", return_value=("/tmp/mock-ca.crt", "/tmp/mock-ca.key")),
            patch.object(
                proxy_paths, "_mitm_proxy_ca_paths", return_value=("/tmp/mock-ca.pem", "/tmp/mock-ca-cert.pem")
            ),
            patch.object(os.path, "isfile", lambda path: True),
            patch("sandbox_executor.launcher.proxy_readiness.wait_for_proxy", lambda *a, **k: True),
            patch("subprocess.run") as mock_subproc,
        ):
            mock_subproc.return_value = MagicMock(returncode=0, stdout="8080\n")
            try:
                mounts, _ = cli.setup_token_reduction_proxy()
                self.assertNotIn("--add-host", mounts)
                self.assertNotIn("host.docker.internal:host-gateway", mounts)
            finally:
                cli.teardown_token_reduction_proxy()

    def test_local_provider_forwarded_to_agent_provider(self):
        env = {
            "HOLON_LOCAL_LLM": "1",
            "HOLON_LOCAL_BASE_URL": "http://localhost:8081/v1",
            "HOLON_LOCAL_MODELS": "qwen3:test",
            "HOLON_LOCAL_PROVIDER": "vmlx",
        }
        code, _args, _ = self._run(env)
        self.assertEqual(code, 0)
        self.assertEqual(self.forwarded["HOLON_AGENT_PROVIDER"], "vmlx")

    def test_local_provider_defaults_to_local_when_unset(self):
        env = {
            "HOLON_LOCAL_LLM": "1",
            "HOLON_LOCAL_BASE_URL": "http://localhost:8081/v1",
            "HOLON_LOCAL_MODELS": "qwen3:test",
        }
        with patch.object(local_llm, "host_models_json", return_value=None):
            code, _args, _ = self._run(env)
        self.assertEqual(code, 0)
        self.assertEqual(self.forwarded["HOLON_AGENT_PROVIDER"], "local")

    def test_host_models_json_named_provider_aligns_agent_provider(self):
        host_config = {
            "providers": {
                "vmlx": {
                    "baseUrl": "http://localhost:8081/v1",
                    "models": [{"id": "local-model"}],
                }
            }
        }
        with patch.object(local_llm, "host_models_json", return_value=host_config):
            code, _args, _ = self._run({"HOLON_LOCAL_LLM": "1"})
        self.assertEqual(code, 0)
        self.assertEqual(self.forwarded["HOLON_AGENT_PROVIDER"], "vmlx")

    def test_multiple_local_providers_without_local_or_env_fails(self):
        host_config = {
            "providers": {
                "vmlx": {"baseUrl": "http://localhost:8081/v1", "models": [{"id": "m1"}]},
                "ollama": {"baseUrl": "http://localhost:11434/v1", "models": [{"id": "m2"}]},
            }
        }
        with patch.object(local_llm, "host_models_json", return_value=host_config):
            code, _, rmtree = self._run({"HOLON_LOCAL_LLM": "1"}, mkdtemp_dir=self.generated_agent_dir)
        self.assertEqual(code, 1)
        rmtree.assert_called_once_with(self.generated_agent_dir, ignore_errors=True)

    def test_multiple_local_providers_with_local_named_provider_defaults_to_local(self):
        host_config = {
            "providers": {
                "local": {"baseUrl": "http://localhost:8081/v1", "models": [{"id": "m1"}]},
                "ollama": {"baseUrl": "http://localhost:11434/v1", "models": [{"id": "m2"}]},
            }
        }
        with patch.object(local_llm, "host_models_json", return_value=host_config):
            code, _args, _ = self._run({"HOLON_LOCAL_LLM": "1"})
        self.assertEqual(code, 0)
        self.assertEqual(self.forwarded["HOLON_AGENT_PROVIDER"], "local")

    def test_multiple_local_providers_with_env_provider_disambiguates(self):
        host_config = {
            "providers": {
                "vmlx": {"baseUrl": "http://localhost:8081/v1", "models": [{"id": "m1"}]},
                "ollama": {"baseUrl": "http://localhost:11434/v1", "models": [{"id": "m2"}]},
            }
        }
        with patch.object(local_llm, "host_models_json", return_value=host_config):
            code, _args, _ = self._run({"HOLON_LOCAL_LLM": "1", "HOLON_LOCAL_PROVIDER": "ollama"})
        self.assertEqual(code, 0)
        self.assertEqual(self.forwarded["HOLON_AGENT_PROVIDER"], "ollama")

    def test_agent_id_normalization_accepts_agent_pi(self):
        env = {
            "HOLON_LOCAL_LLM": "1",
            "HOLON_LOCAL_BASE_URL": "http://localhost:8081/v1",
            "HOLON_LOCAL_MODELS": "qwen3:test",
        }
        with patch.object(local_llm, "prepare_agent_dir", wraps=local_llm.prepare_agent_dir) as prep:
            code, args, _ = self._run(env, agent_id="agent-pi")
        self.assertEqual(code, 0)
        prep.assert_called_once()
        self.assertIn(f"PI_CODING_AGENT_DIR={local_llm.CONTAINER_AGENT_DIR}", args)

    def test_local_mode_mounts_generated_dir_and_sets_agent_dir(self):
        env = {
            "HOLON_LOCAL_LLM": "1",
            "HOLON_LOCAL_BASE_URL": "http://localhost:8081/v1",
            "HOLON_LOCAL_MODELS": "qwen3:test",
        }
        with patch.object(local_llm, "prepare_agent_dir", wraps=local_llm.prepare_agent_dir) as prep:
            code, args, rmtree = self._run(env, mkdtemp_dir=self.generated_agent_dir)
        self.assertEqual(code, 0)
        prep.assert_called_once()
        self.assertIn("-v", args)
        self.assertIn(f"{self.generated_agent_dir}:{local_llm.CONTAINER_AGENT_DIR}:rw", args)
        self.assertIn(f"PI_CODING_AGENT_DIR={local_llm.CONTAINER_AGENT_DIR}", args)
        rmtree.assert_called_once_with(self.generated_agent_dir, ignore_errors=True)

    def test_local_mode_extends_no_proxy_for_local_endpoint(self):
        env = {
            "HOLON_LOCAL_LLM": "1",
            "HOLON_LOCAL_BASE_URL": "http://localhost:8081/v1",
            "HOLON_LOCAL_MODELS": "qwen3:test",
        }
        tr_envs = {"NO_PROXY": "localhost,127.0.0.1", "HTTPS_PROXY": "http://host.docker.internal:8080"}
        code, args, _ = self._run(env, tr_envs=tr_envs, token_reduce=False)
        self.assertEqual(code, 0)
        self.assertIn("NO_PROXY=localhost,127.0.0.1,host.docker.internal:8081", args)

        code, args, _ = self._run(env, tr_envs=tr_envs, token_reduce=True)
        self.assertEqual(code, 0)
        self.assertIn("NO_PROXY=localhost,127.0.0.1,host.docker.internal,host.docker.internal:8081", args)

    def test_unsatisfiable_local_mode_fails_loudly_and_cleans_up(self):
        with patch.object(local_llm, "host_models_json", return_value=None):
            code, _, rmtree = self._run({"HOLON_LOCAL_LLM": "1"}, mkdtemp_dir=self.generated_agent_dir)
        self.assertEqual(code, 1)
        rmtree.assert_called_once_with(self.generated_agent_dir, ignore_errors=True)

    def test_host_pi_agent_dir_is_not_mounted_in_local_mode(self):
        with tempfile.TemporaryDirectory() as home:
            agent_dir = os.path.join(home, ".pi", "agent")
            os.makedirs(agent_dir)
            models_file = os.path.join(agent_dir, "models.json")
            with open(models_file, "w") as handle:
                handle.write("{}")
            env = {"HOME": home, "HOLON_LOCAL_LLM": "1"}
            with patch.dict(os.environ, env, clear=True):
                self.assertEqual(cli.get_agent_session_mounts("pi"), [])

    def test_host_pi_agent_dir_is_mounted_read_only_without_local_mode(self):
        with tempfile.TemporaryDirectory() as home:
            agent_dir = os.path.join(home, ".pi", "agent")
            os.makedirs(agent_dir)
            models_file = os.path.join(agent_dir, "models.json")
            with open(models_file, "w") as handle:
                handle.write("{}")
            with open(os.path.join(agent_dir, "auth.json"), "w") as handle:
                handle.write("{}")
            os.makedirs(os.path.join(agent_dir, "sessions"))
            with patch.dict(os.environ, {"HOME": home}, clear=True):
                mounts = cli.get_agent_session_mounts("pi")
            self.assertIn(f"{models_file}:/home/holon/.pi/agent/models.json:ro", mounts)
            self.assertNotIn(f"{agent_dir}:/home/holon/.pi/agent:ro", mounts)
            self.assertEqual(mounts.count("-v"), 1)

    def test_non_pi_runner_warns_and_ignores_local_mode(self):
        env = {
            "HOLON_LOCAL_LLM": "1",
            "HOLON_LOCAL_BASE_URL": "http://localhost:8081/v1",
            "HOLON_LOCAL_MODELS": "qwen3:test",
        }
        with patch.object(local_llm, "prepare_agent_dir") as mock_prep:
            code, args, _ = self._run(env, agent_id="claude")
        self.assertEqual(code, 0)
        mock_prep.assert_not_called()
        self.assertNotIn(f"PI_CODING_AGENT_DIR={local_llm.CONTAINER_AGENT_DIR}", args)


class TestValidatedModelsConfig(unittest.TestCase):
    def _write(self, tmp, raw: bytes) -> str:
        path = os.path.join(tmp, "models.json")
        with open(path, "wb") as handle:
            handle.write(raw)
        return path

    def test_loader_rejects_bad_encoding_huge_numbers_and_deep_nesting(self):
        # why: regression: UnicodeDecodeError, int digit limit and RecursionError used to escape
        probe = make_probe("k")
        for case, raw in {
            "non-utf8": b'{"apiKey": "' + probe.encode() + b'\xff"}',
            "5000-digit": b'{"x": ' + b"9" * 5000 + b"}",
            "float-overflow": b'{"x": 1e400}',
            "nan": b'{"x": NaN}',
            "deep": b"[" * 200_000,
            "past-depth-bound": b'{"a":' * (local_llm.MAX_JSON_DEPTH + 1)
            + b"1"
            + b"}" * (local_llm.MAX_JSON_DEPTH + 1),
        }.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                path = self._write(tmp, raw)
                with self.assertRaises(local_llm.LocalLLMConfigError) as ctx:
                    local_llm.load_models_json(path)
                self.assertIn(path, str(ctx.exception))
                assert_no_fragment(str(ctx.exception), probe)

    def test_loader_rejects_oversized_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, b" " * (local_llm.MODELS_JSON_MAX_BYTES + 1))
            with self.assertRaisesRegex(local_llm.LocalLLMConfigError, "exceeds"):
                local_llm.load_models_json(path)

    def test_non_dict_providers_is_a_config_error_everywhere(self):
        # why: regression: host_base_urls used to raise AttributeError on a list of providers
        for providers in ([1, 2], "x", 5):
            config = {"providers": providers}
            for consumer in (
                lambda c: local_llm.host_base_urls(c, {}),
                lambda c: local_llm.unparseable_base_url_sources(c, {}),
                lambda c: local_llm.host_gateways(c, {"providers": {}}, {}),
                local_llm.build_container_config,
            ):
                with (
                    self.subTest(providers=providers),
                    self.assertRaisesRegex(local_llm.LocalLLMConfigError, "'providers' must be an object"),
                ):
                    consumer(config)

    def test_non_list_models_is_a_config_error(self):
        # why: regression: apply_model_envelope used to raise TypeError iterating models=5
        for models in (5, True, "m", {"id": "m"}):
            config = {"providers": {"p": {"baseUrl": "http://localhost:8080/v1", "models": models}}}
            with (
                self.subTest(models=models),
                self.assertRaisesRegex(local_llm.LocalLLMConfigError, "provider 'p' field 'models' must be a list"),
            ):
                local_llm.apply_model_envelope(config, {})

    def test_run_path_reports_non_list_models_cleanly(self):
        # why: regression: a TypeError from prepare_agent_dir used to escape run_docker_container
        config = {"providers": {"p": {"baseUrl": "http://localhost:8080/v1", "models": 5}}}
        with tempfile.TemporaryDirectory() as tmp:
            stderr = io.StringIO()
            with patch.object(local_llm, "host_models_json", return_value=config), patch("sys.stderr", stderr):
                code, args, _ = TestLauncherIntegration._run(
                    TestLauncherIntegration(), {"HOLON_LOCAL_LLM": "1"}, mkdtemp_dir=tmp
                )
        self.assertEqual(code, 1)
        self.assertEqual(args, [])
        self.assertIn("Error: ", stderr.getvalue())
        self.assertIn("'models' must be a list", stderr.getvalue())

    def test_model_field_types_are_validated(self):
        for field, value in (
            ("id", 5),
            ("id", ""),
            ("contextWindow", 2**31),
            ("maxTokens", True),
            ("reasoning", 1),
        ):
            model = {"id": "m", "contextWindow": 32768, field: value}
            config = {"providers": {"p": {"baseUrl": "http://localhost:8080/v1", "models": [model]}}}
            with (
                self.subTest(field=field, value=value),
                self.assertRaisesRegex(local_llm.LocalLLMConfigError, f"field '{field}'"),
            ):
                local_llm.validate_models_config(config)

    def test_envelope_env_ints_are_bounded(self):
        for raw in ("9" * 5000, str(2**31), "0", "-1"):
            with self.subTest(size=len(raw)), self.assertRaises(local_llm.LocalLLMConfigError) as ctx:
                local_llm.apply_model_envelope({}, {local_llm.ENV_LOCAL_CONTEXT_WINDOW: raw})
            self.assertIn(local_llm.ENV_LOCAL_CONTEXT_WINDOW, str(ctx.exception))
            self.assertNotIn(raw, str(ctx.exception))

    def test_loader_rejects_lone_surrogate_strings(self):
        # why: json.loads accepts a lone surrogate escape that cannot be printed on a UTF-8 terminal
        for case, raw in {
            "model-id": b'{"providers": {"p": {"models": [{"id": "bad\\ud800id"}]}}}',
            "object-key": b'{"providers": {"p": {"k\\udcff": 1}}}',
            "unread-field": b'{"note": "x\\ud800"}',
        }.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                path = self._write(tmp, raw)
                with self.assertRaisesRegex(local_llm.LocalLLMConfigError, "not valid Unicode") as ctx:
                    local_llm.load_models_json(path)
                str(ctx.exception).encode("utf-8")

    def test_validator_rejects_non_text_fields(self):
        lone = chr(0xD800)
        model = {"id": "m", "contextWindow": 32768}
        for case, config in {
            "provider-name": {"providers": {f"p{lone}": {}}},
            "baseUrl": {"providers": {"p": {"baseUrl": f"http://localhost:8080/v1{lone}"}}},
            "id": {"providers": {"p": {"models": [{**model, "id": f"m{lone}"}]}}},
            "reasoning": {"providers": {"p": {"models": [{**model, "reasoning": f"off{lone}"}]}}},
        }.items():
            with (
                self.subTest(case=case),
                self.assertRaisesRegex(local_llm.LocalLLMConfigError, "not valid UTF-8 text") as ctx,
            ):
                local_llm.validate_models_config(config)
            str(ctx.exception).encode("utf-8")

    def test_text_settings_must_be_utf8(self):
        # why: os.environ decodes non-UTF-8 bytes with surrogateescape
        for name in local_llm.TEXT_SETTINGS:
            value = "v" + os.fsdecode(b"\xff")
            with self.subTest(name=name), self.assertRaises(local_llm.LocalLLMConfigError) as ctx:
                local_llm.build_envelope_config(None, (), {name: value})
            message = str(ctx.exception)
            self.assertTrue(message.startswith(f"{name} is not valid UTF-8 text"))
            message.encode("utf-8")
        with (
            patch.dict(os.environ, {local_llm.ENV_HOST_LOCAL_HOSTS: "h" + os.fsdecode(b"\x80")}, clear=True),
            self.assertRaisesRegex(local_llm.LocalLLMConfigError, local_llm.ENV_HOST_LOCAL_HOSTS),
        ):
            local_llm.host_local_allow_list()

    def test_loader_message_escapes_non_utf8_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, os.fsdecode(b"dir\xff"), "models.json")
            with self.assertRaises(local_llm.LocalLLMConfigError) as ctx:
                local_llm.load_models_json(path)
        self.assertIn("dir\\udcff", str(ctx.exception))
        str(ctx.exception).encode("utf-8")

    def test_probe_survives_deeply_nested_health_body(self):
        # why: regression: a 200 KB body of [ raised RecursionError out of the probe
        health = local_llm.probe_gateway_health("http://127.0.0.1:8081/v1", fetch=lambda url, timeout: b"[" * 200_000)
        self.assertEqual(health.prefill_cache, "unknown")
        self.assertIn("nested deeper than", health.error)
