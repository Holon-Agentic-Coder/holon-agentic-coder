import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

import pytest
from sandbox_executor import cli, local_llm, local_llm_container, local_llm_health, local_llm_json
from sandbox_executor.agent_defaults import MissingModelError, resolve_model
from sandbox_executor.agent_runner import get_runner
from sandbox_executor.cli import doctor
from sandbox_executor.cli.commands import launch_check
from sandbox_executor.cli.preflight import resolve_runner_and_model
from sandbox_executor.launcher import proxy_paths, proxy_readiness, root_ca, sidecar
from sandbox_executor.preflight import PreflightResult, PreflightStatus

from tests.env_file_capture import DockerEnvFileRecorder
from tests.leak_assertions import assert_no_fragment, make_probe
from tests.test_local_llm_config import _config
from tests.test_local_llm_health import HEALTH_COLD, HEALTH_OFF, HEALTH_SMALL_PROMPT, HEALTH_WARM, _fetcher

__all__ = ["HEALTH_COLD", "HEALTH_OFF", "HEALTH_SMALL_PROMPT", "HEALTH_WARM", "_config", "_fetcher"]


def _replace_env(mp: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    for key in list(os.environ):
        mp.delenv(key, raising=False)
    for key, value in env.items():
        mp.setenv(key, value)


@pytest.fixture(autouse=True)
def _no_host_pi_config(monkeypatch: pytest.MonkeyPatch) -> None:
    # why: three tests failed on a host whose real ~/.pi/agent/models.json lists fm, omlx-m5-max and vmlx.
    monkeypatch.setattr(local_llm, "host_models_json", lambda *_args, **_kwargs: None)


THREE_PROVIDERS = {
    "providers": {
        "fm": {
            "baseUrl": "http://localhost:8081/v1",
            "models": [{"id": "fm-small", "contextWindow": 32768}, {"id": "shared-id", "contextWindow": 32768}],
        },
        "omlx-m5-max": {
            "baseUrl": "http://localhost:8082/v1",
            "models": [{"id": "qwen3-omlx", "contextWindow": 32768}],
        },
        "vmlx": {
            "baseUrl": "http://localhost:8083/v1",
            "models": [{"id": "vmlx-large", "contextWindow": 32768}, {"id": "shared-id", "contextWindow": 32768}],
        },
    }
}
REMEDY = "Please set HOLON_AGENT_PROVIDER or HOLON_LOCAL_PROVIDER to select one."


def _use_three_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(local_llm, "host_models_json", lambda *_args, **_kwargs: THREE_PROVIDERS)


class _LauncherHarness:
    def __init__(self, root: Path) -> None:
        # why: per-test dirs; a fixed path would be shared by parallel workers
        self.root = root
        self.default_agent_dir = str(root / "holon-pi-agent-test")
        self.generated_agent_dir = str(root / "generated-agent")
        os.mkdir(self.default_agent_dir)
        os.mkdir(self.generated_agent_dir)
        self.mkdtemp_dir = self.default_agent_dir
        self.forwarded: dict[str, str] = {}

    def run(
        self,
        env: dict[str, str],
        *,
        tr_envs: dict[str, str] | None = None,
        agent_id: str = "pi",
        token_reduce: bool = False,
        model: str | None = None,
    ) -> tuple[int, list[str], list[tuple[str, dict[str, object]]]]:
        # why: synthesised model entries declare no contextWindow; the envelope needs one
        merged_env = {
            "GITHUB_TOKEN": "mock-token",
            "HOLON_LOCAL_CONTEXT_WINDOW": "32768",
            "HOME": str(self.root),
            **env,
        }
        docker = DockerEnvFileRecorder()
        captured_cmd: list[str] = []
        rmtree_calls: list[tuple[str, dict[str, object]]] = []
        model_option = {"model": model} if model else {}

        def fake_run(cmd: list[str], *args: object, **kwargs: object) -> object:
            captured_cmd[:] = list(cmd)
            return docker(cmd, *args, **kwargs)

        def fake_rmtree(path: str, **kwargs: object) -> None:
            rmtree_calls.append((path, kwargs))

        with pytest.MonkeyPatch.context() as mp:
            _replace_env(mp, merged_env)
            mp.setattr(shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
            mp.setattr(subprocess, "run", fake_run)
            mp.setattr("sandbox_executor.launcher.mounts.get_agent_session_mounts", lambda _: [])
            mp.setattr(cli.git_flow, "sandbox_worktree_mounts", lambda *_args, **_kwargs: [])
            mp.setattr(
                sidecar,
                "get_token_reduction_mounts_and_envs",
                lambda *_args, **_kwargs: ([], dict(tr_envs or {})),
            )
            mp.setattr(tempfile, "mkdtemp", lambda *_args, **_kwargs: self.mkdtemp_dir)
            mp.setattr(shutil, "rmtree", fake_rmtree)
            code = cli.run_docker_container(
                "planner",
                f"holon/agent-{agent_id}",
                ["branch", f"{agent_id}-agent", "m"],
                agent_id=agent_id,
                token_reduce=token_reduce,
                **model_option,
            )
        assert not any(a.startswith("HOLON_") for a in captured_cmd)
        self.forwarded = docker.env_files[-1] if docker.env_files else {}
        return code, captured_cmd, rmtree_calls


@pytest.fixture
def launcher(tmp_path: Path) -> _LauncherHarness:
    return _LauncherHarness(tmp_path)


def test_gateway_host_mapping_is_added_to_every_run(launcher: _LauncherHarness) -> None:
    code, args, _ = launcher.run({})
    assert code == 0
    # why: the flag is only emitted on Linux; Docker Desktop already resolves the name
    if sys.platform not in ("darwin", "win32"):
        assert "--add-host" in args
        assert "host.docker.internal:host-gateway" in args


def test_gateway_host_mapping_not_duplicated_with_token_reduce(
    launcher: _LauncherHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    code, args, _ = launcher.run({}, token_reduce=True)
    assert code == 0
    assert args.count("host.docker.internal:host-gateway") == 1
    assert args.count("--add-host") == 1 + len(cli.BLOCKED_METADATA_HOSTS)


def test_setup_token_reduction_proxy_excludes_gateway_host_args(
    launcher: _LauncherHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # why: the proxy writes cache dirs under the repo root and home; keep them in this test's dir
    root = str(launcher.root)
    monkeypatch.setattr(proxy_paths, "_find_git_root", lambda *_args, **_kwargs: os.path.join(root, "repo"))
    monkeypatch.setattr(os.path, "expanduser", lambda path: os.path.join(root, "home", path.lstrip("~/")))
    monkeypatch.setattr(root_ca, "generate_root_ca", lambda *_args, **_kwargs: ("/tmp/mock-ca.crt", "/tmp/mock-ca.key"))
    monkeypatch.setattr(
        proxy_paths,
        "_mitm_proxy_ca_paths",
        lambda *_args, **_kwargs: ("/tmp/mock-ca.pem", "/tmp/mock-ca-cert.pem"),
    )
    monkeypatch.setattr(os.path, "isfile", lambda _path: True)
    monkeypatch.setattr(proxy_readiness, "wait_for_proxy", lambda *_a, **_k: True)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_k: subprocess.CompletedProcess([], 0, stdout="8080\n"),
    )
    try:
        mounts, _ = cli.setup_token_reduction_proxy()
        assert "--add-host" not in mounts
        assert "host.docker.internal:host-gateway" not in mounts
    finally:
        cli.teardown_token_reduction_proxy()


def test_local_provider_forwarded_to_agent_provider(launcher: _LauncherHarness) -> None:
    env = {
        "HOLON_LOCAL_LLM": "1",
        "HOLON_LOCAL_BASE_URL": "http://localhost:8081/v1",
        "HOLON_LOCAL_MODELS": "qwen3:test",
        "HOLON_LOCAL_PROVIDER": "vmlx",
    }
    code, _args, _ = launcher.run(env)
    assert code == 0
    assert launcher.forwarded["HOLON_AGENT_PROVIDER"] == "vmlx"


def test_local_provider_defaults_to_local_when_unset(
    launcher: _LauncherHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = {
        "HOLON_LOCAL_LLM": "1",
        "HOLON_LOCAL_BASE_URL": "http://localhost:8081/v1",
        "HOLON_LOCAL_MODELS": "qwen3:test",
    }
    monkeypatch.setattr(local_llm, "host_models_json", lambda *_args, **_kwargs: None)
    code, _args, _ = launcher.run(env)
    assert code == 0
    assert launcher.forwarded["HOLON_AGENT_PROVIDER"] == "local"


def test_host_models_json_named_provider_aligns_agent_provider(
    launcher: _LauncherHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host_config = {
        "providers": {
            "vmlx": {
                "baseUrl": "http://localhost:8081/v1",
                "models": [{"id": "local-model"}],
            }
        }
    }
    monkeypatch.setattr(local_llm, "host_models_json", lambda *_args, **_kwargs: host_config)
    code, _args, _ = launcher.run({"HOLON_LOCAL_LLM": "1"})
    assert code == 0
    assert launcher.forwarded["HOLON_AGENT_PROVIDER"] == "vmlx"


def test_multiple_local_providers_without_local_or_env_fails(
    launcher: _LauncherHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host_config = {
        "providers": {
            "vmlx": {"baseUrl": "http://localhost:8081/v1", "models": [{"id": "m1"}]},
            "ollama": {"baseUrl": "http://localhost:11434/v1", "models": [{"id": "m2"}]},
        }
    }
    monkeypatch.setattr(local_llm, "host_models_json", lambda *_args, **_kwargs: host_config)
    launcher.mkdtemp_dir = launcher.generated_agent_dir
    code, _, rmtree_calls = launcher.run({"HOLON_LOCAL_LLM": "1"})
    assert code == 1
    assert rmtree_calls == [(launcher.generated_agent_dir, {"ignore_errors": True})]


def test_multiple_local_providers_with_local_named_provider_defaults_to_local(
    launcher: _LauncherHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host_config = {
        "providers": {
            "local": {"baseUrl": "http://localhost:8081/v1", "models": [{"id": "m1"}]},
            "ollama": {"baseUrl": "http://localhost:11434/v1", "models": [{"id": "m2"}]},
        }
    }
    monkeypatch.setattr(local_llm, "host_models_json", lambda *_args, **_kwargs: host_config)
    code, _args, _ = launcher.run({"HOLON_LOCAL_LLM": "1"})
    assert code == 0
    assert launcher.forwarded["HOLON_AGENT_PROVIDER"] == "local"


def test_multiple_local_providers_with_env_provider_disambiguates(
    launcher: _LauncherHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host_config = {
        "providers": {
            "vmlx": {"baseUrl": "http://localhost:8081/v1", "models": [{"id": "m1"}]},
            "ollama": {"baseUrl": "http://localhost:11434/v1", "models": [{"id": "m2"}]},
        }
    }
    monkeypatch.setattr(local_llm, "host_models_json", lambda *_args, **_kwargs: host_config)
    code, _args, _ = launcher.run({"HOLON_LOCAL_LLM": "1", "HOLON_LOCAL_PROVIDER": "ollama"})
    assert code == 0
    assert launcher.forwarded["HOLON_AGENT_PROVIDER"] == "ollama"


def test_agent_id_normalization_accepts_agent_pi(
    launcher: _LauncherHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = {
        "HOLON_LOCAL_LLM": "1",
        "HOLON_LOCAL_BASE_URL": "http://localhost:8081/v1",
        "HOLON_LOCAL_MODELS": "qwen3:test",
    }
    real_prepare = local_llm_container.prepare_agent_dir
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def counting_prepare(*args: object, **kwargs: object) -> object:
        calls.append((args, kwargs))
        return real_prepare(*args, **kwargs)

    monkeypatch.setattr(local_llm_container, "prepare_agent_dir", counting_prepare)
    code, args, _ = launcher.run(env, agent_id="agent-pi")
    assert code == 0
    assert len(calls) == 1
    assert f"PI_CODING_AGENT_DIR={local_llm.CONTAINER_AGENT_DIR}" in args


def test_local_mode_mounts_generated_dir_and_sets_agent_dir(
    launcher: _LauncherHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = {
        "HOLON_LOCAL_LLM": "1",
        "HOLON_LOCAL_BASE_URL": "http://localhost:8081/v1",
        "HOLON_LOCAL_MODELS": "qwen3:test",
    }
    real_prepare = local_llm_container.prepare_agent_dir
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def counting_prepare(*args: object, **kwargs: object) -> object:
        calls.append((args, kwargs))
        return real_prepare(*args, **kwargs)

    monkeypatch.setattr(local_llm_container, "prepare_agent_dir", counting_prepare)
    launcher.mkdtemp_dir = launcher.generated_agent_dir
    code, args, rmtree_calls = launcher.run(env)
    assert code == 0
    assert len(calls) == 1
    assert "-v" in args
    assert f"{launcher.generated_agent_dir}:{local_llm.CONTAINER_AGENT_DIR}:rw" in args
    assert f"PI_CODING_AGENT_DIR={local_llm.CONTAINER_AGENT_DIR}" in args
    assert rmtree_calls == [(launcher.generated_agent_dir, {"ignore_errors": True})]


def test_local_mode_extends_no_proxy_for_local_endpoint(launcher: _LauncherHarness) -> None:
    env = {
        "HOLON_LOCAL_LLM": "1",
        "HOLON_LOCAL_BASE_URL": "http://localhost:8081/v1",
        "HOLON_LOCAL_MODELS": "qwen3:test",
    }
    tr_envs = {"NO_PROXY": "localhost,127.0.0.1", "HTTPS_PROXY": "http://host.docker.internal:8080"}
    code, args, _ = launcher.run(env, tr_envs=tr_envs, token_reduce=False)
    assert code == 0
    assert "NO_PROXY=localhost,127.0.0.1,host.docker.internal:8081" in args

    code, args, _ = launcher.run(env, tr_envs=tr_envs, token_reduce=True)
    assert code == 0
    assert "NO_PROXY=localhost,127.0.0.1,host.docker.internal,host.docker.internal:8081" in args


def test_unsatisfiable_local_mode_fails_loudly_and_cleans_up(
    launcher: _LauncherHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(local_llm, "host_models_json", lambda *_args, **_kwargs: None)
    launcher.mkdtemp_dir = launcher.generated_agent_dir
    code, _, rmtree_calls = launcher.run({"HOLON_LOCAL_LLM": "1"})
    assert code == 1
    assert rmtree_calls == [(launcher.generated_agent_dir, {"ignore_errors": True})]


def test_host_pi_agent_dir_is_not_mounted_in_local_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_dir = tmp_path / ".pi" / "agent"
    agent_dir.mkdir(parents=True)
    (agent_dir / "models.json").write_text("{}", encoding="utf-8")
    _replace_env(monkeypatch, {"HOME": str(tmp_path), "HOLON_LOCAL_LLM": "1"})
    assert cli.get_agent_session_mounts("pi") == []


def test_host_pi_agent_dir_is_mounted_read_only_without_local_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_dir = tmp_path / ".pi" / "agent"
    agent_dir.mkdir(parents=True)
    models_file = agent_dir / "models.json"
    models_file.write_text("{}", encoding="utf-8")
    (agent_dir / "auth.json").write_text("{}", encoding="utf-8")
    (agent_dir / "sessions").mkdir()
    _replace_env(monkeypatch, {"HOME": str(tmp_path)})
    mounts = cli.get_agent_session_mounts("pi")
    assert f"{models_file}:/home/holon/.pi/agent/models.json:ro" in mounts
    assert f"{agent_dir}:/home/holon/.pi/agent:ro" not in mounts
    assert mounts.count("-v") == 1


def test_non_pi_runner_warns_and_ignores_local_mode(
    launcher: _LauncherHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = {
        "HOLON_LOCAL_LLM": "1",
        "HOLON_LOCAL_BASE_URL": "http://localhost:8081/v1",
        "HOLON_LOCAL_MODELS": "qwen3:test",
    }
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    monkeypatch.setattr(local_llm_container, "prepare_agent_dir", lambda *args, **kwargs: calls.append((args, kwargs)))
    code, args, _ = launcher.run(env, agent_id="claude")
    assert code == 0
    assert calls == []
    assert f"PI_CODING_AGENT_DIR={local_llm.CONTAINER_AGENT_DIR}" not in args


def _write_models_bytes(directory: Path, raw: bytes) -> str:
    path = directory / "models.json"
    path.write_bytes(raw)
    return str(path)


def test_loader_rejects_bad_encoding_huge_numbers_and_deep_nesting(tmp_path: Path) -> None:
    # why: regression: UnicodeDecodeError, int digit limit and RecursionError used to escape
    probe = make_probe("k")
    cases = {
        "non-utf8": b'{"apiKey": "' + probe.encode() + b'\xff"}',
        "5000-digit": b'{"x": ' + b"9" * 5000 + b"}",
        "float-overflow": b'{"x": 1e400}',
        "nan": b'{"x": NaN}',
        "deep": b"[" * 200_000,
        "past-depth-bound": (
            b'{"a":' * (local_llm_json.MAX_JSON_DEPTH + 1) + b"1" + b"}" * (local_llm_json.MAX_JSON_DEPTH + 1)
        ),
    }
    for case, raw in cases.items():
        case_dir = tmp_path / case
        case_dir.mkdir()
        path = _write_models_bytes(case_dir, raw)
        with pytest.raises(local_llm.LocalLLMConfigError) as ctx:
            local_llm.load_models_json(path)
        assert path in str(ctx.value), case
        assert_no_fragment(str(ctx.value), probe)


def test_loader_rejects_oversized_file(tmp_path: Path) -> None:
    path = _write_models_bytes(tmp_path, b" " * (local_llm.MODELS_JSON_MAX_BYTES + 1))
    with pytest.raises(local_llm.LocalLLMConfigError, match="exceeds"):
        local_llm.load_models_json(path)


@pytest.mark.parametrize("providers", [[1, 2], "x", 5])
def test_non_dict_providers_is_a_config_error_everywhere(providers: object) -> None:
    # why: regression: host_base_urls used to raise AttributeError on a list of providers
    config = {"providers": providers}
    for consumer in (
        lambda c: local_llm_health.host_base_urls(c, {}),
        lambda c: local_llm_health.unparseable_base_url_sources(c, {}),
        lambda c: local_llm_health.host_gateways(c, {"providers": {}}, {}),
        local_llm_container.build_container_config,
    ):
        with pytest.raises(local_llm.LocalLLMConfigError, match="'providers' must be an object"):
            consumer(config)


@pytest.mark.parametrize("models", [5, True, "m", {"id": "m"}])
def test_non_list_models_is_a_config_error(models: object) -> None:
    # why: regression: apply_model_envelope used to raise TypeError iterating models=5
    config = {"providers": {"p": {"baseUrl": "http://localhost:8080/v1", "models": models}}}
    with pytest.raises(local_llm.LocalLLMConfigError, match="provider 'p' field 'models' must be a list"):
        local_llm_container.apply_model_envelope(config, {})


def test_run_path_reports_non_list_models_cleanly(
    launcher: _LauncherHarness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # why: regression: a TypeError from prepare_agent_dir used to escape run_docker_container
    config = {"providers": {"p": {"baseUrl": "http://localhost:8080/v1", "models": 5}}}
    monkeypatch.setattr(local_llm, "host_models_json", lambda *_args, **_kwargs: config)
    code, args, _ = launcher.run({"HOLON_LOCAL_LLM": "1"})
    captured = capsys.readouterr()
    assert code == 1
    assert args == []
    assert "Error: " in captured.err
    assert "'models' must be a list" in captured.err


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("id", 5),
        ("id", ""),
        ("contextWindow", 2**31),
        ("maxTokens", True),
        ("reasoning", 1),
    ],
)
def test_model_field_types_are_validated(field: str, value: object) -> None:
    model = {"id": "m", "contextWindow": 32768, field: value}
    config = {"providers": {"p": {"baseUrl": "http://localhost:8080/v1", "models": [model]}}}
    with pytest.raises(local_llm.LocalLLMConfigError, match=f"field '{field}'"):
        local_llm.validate_models_config(config)


@pytest.mark.parametrize("raw", ["9" * 5000, str(2**31), "0", "-1"])
def test_envelope_env_ints_are_bounded(raw: str) -> None:
    with pytest.raises(local_llm.LocalLLMConfigError) as ctx:
        local_llm_container.apply_model_envelope({}, {local_llm.ENV_LOCAL_CONTEXT_WINDOW: raw})
    assert local_llm.ENV_LOCAL_CONTEXT_WINDOW in str(ctx.value)
    assert raw not in str(ctx.value)


@pytest.mark.parametrize(
    ("case", "raw"),
    [
        ("model-id", b'{"providers": {"p": {"models": [{"id": "bad\\ud800id"}]}}}'),
        ("object-key", b'{"providers": {"p": {"k\\udcff": 1}}}'),
        ("unread-field", b'{"note": "x\\ud800"}'),
    ],
)
def test_loader_rejects_lone_surrogate_strings(tmp_path: Path, case: str, raw: bytes) -> None:
    # why: json.loads accepts a lone surrogate escape that cannot be printed on a UTF-8 terminal
    path = _write_models_bytes(tmp_path, raw)
    with pytest.raises(local_llm.LocalLLMConfigError, match="not valid Unicode") as ctx:
        local_llm.load_models_json(path)
    str(ctx.value).encode("utf-8")


def test_validator_rejects_non_text_fields() -> None:
    lone = chr(0xD800)
    model = {"id": "m", "contextWindow": 32768}
    cases = {
        "provider-name": {"providers": {f"p{lone}": {}}},
        "baseUrl": {"providers": {"p": {"baseUrl": f"http://localhost:8080/v1{lone}"}}},
        "id": {"providers": {"p": {"models": [{**model, "id": f"m{lone}"}]}}},
        "reasoning": {"providers": {"p": {"models": [{**model, "reasoning": f"off{lone}"}]}}},
    }
    for config in cases.values():
        with pytest.raises(local_llm.LocalLLMConfigError, match="not valid UTF-8 text") as ctx:
            local_llm.validate_models_config(config)
        str(ctx.value).encode("utf-8")


def test_text_settings_must_be_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    # why: os.environ decodes non-UTF-8 bytes with surrogateescape
    for name in local_llm.TEXT_SETTINGS:
        value = "v" + os.fsdecode(b"\xff")
        with pytest.raises(local_llm.LocalLLMConfigError) as ctx:
            local_llm_container.build_envelope_config(None, (), {name: value})
        message = str(ctx.value)
        assert message.startswith(f"{name} is not valid UTF-8 text"), name
        message.encode("utf-8")
    _replace_env(monkeypatch, {local_llm.ENV_HOST_LOCAL_HOSTS: "h" + os.fsdecode(b"\x80")})
    with pytest.raises(local_llm.LocalLLMConfigError, match=local_llm.ENV_HOST_LOCAL_HOSTS):
        local_llm.host_local_allow_list()


def test_loader_message_escapes_non_utf8_path(tmp_path: Path) -> None:
    path = os.path.join(str(tmp_path), os.fsdecode(b"dir\xff"), "models.json")
    with pytest.raises(local_llm.LocalLLMConfigError) as ctx:
        local_llm.load_models_json(path)
    assert "dir\\udcff" in str(ctx.value)
    str(ctx.value).encode("utf-8")


def test_probe_survives_deeply_nested_health_body() -> None:
    # why: regression: a 200 KB body of [ raised RecursionError out of the probe
    health = local_llm_health.probe_gateway_health(
        "http://127.0.0.1:8081/v1", fetch=lambda url, timeout: b"[" * 200_000
    )
    assert health.prefill_cache == "unknown"
    assert "nested deeper than" in health.error


def test_select_local_provider_picks_the_only_provider_listing_the_model(monkeypatch: pytest.MonkeyPatch) -> None:
    _replace_env(monkeypatch, {})
    assert local_llm.select_local_provider(THREE_PROVIDERS, "qwen3-omlx") == "omlx-m5-max"


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("missing-id", "is not listed by any host-local provider (fm, omlx-m5-max, vmlx)"),
        ("shared-id", "is listed by several host-local providers (fm, vmlx)"),
    ],
)
def test_select_local_provider_rejects_unlisted_and_shared_models(
    monkeypatch: pytest.MonkeyPatch, model: str, expected: str
) -> None:
    _replace_env(monkeypatch, {})
    with pytest.raises(local_llm.LocalLLMConfigError) as ctx:
        local_llm.select_local_provider(THREE_PROVIDERS, model)
    assert expected in str(ctx.value)
    assert REMEDY in str(ctx.value)


@pytest.mark.parametrize("variable", [local_llm.ENV_AGENT_PROVIDER, local_llm.ENV_LOCAL_PROVIDER])
def test_explicit_provider_env_wins_over_model_selection(monkeypatch: pytest.MonkeyPatch, variable: str) -> None:
    _replace_env(monkeypatch, {variable: "vmlx"})
    assert local_llm.select_local_provider(THREE_PROVIDERS, "qwen3-omlx") == "vmlx"


@pytest.mark.parametrize("model", [None, "", "  "])
def test_select_local_provider_without_model_keeps_single_or_local_rule(
    monkeypatch: pytest.MonkeyPatch, model: str | None
) -> None:
    _replace_env(monkeypatch, {})
    single = {"providers": {"fm": THREE_PROVIDERS["providers"]["fm"]}}
    with_local = {"providers": {**THREE_PROVIDERS["providers"], "local": THREE_PROVIDERS["providers"]["fm"]}}
    assert local_llm.select_local_provider(single, model) == "fm"
    assert local_llm.select_local_provider(with_local, model) == "local"
    with pytest.raises(local_llm.LocalLLMConfigError, match="Multiple host-local providers found"):
        local_llm.select_local_provider(THREE_PROVIDERS, model)


def test_launch_selects_provider_by_model_without_local_provider_env(
    launcher: _LauncherHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_three_providers(monkeypatch)
    code, _args, _ = launcher.run({"HOLON_LOCAL_LLM": "1"}, model="qwen3-omlx")
    assert code == 0
    assert launcher.forwarded["HOLON_AGENT_PROVIDER"] == "omlx-m5-max"


def test_launch_keeps_explicit_local_provider_over_model_selection(
    launcher: _LauncherHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_three_providers(monkeypatch)
    code, _args, _ = launcher.run({"HOLON_LOCAL_LLM": "1", "HOLON_LOCAL_PROVIDER": "vmlx"}, model="qwen3-omlx")
    assert code == 0
    assert launcher.forwarded["HOLON_AGENT_PROVIDER"] == "vmlx"


def test_launch_with_ambiguous_model_aborts_and_cleans_up(
    launcher: _LauncherHarness,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _use_three_providers(monkeypatch)
    launcher.mkdtemp_dir = launcher.generated_agent_dir
    code, args, rmtree_calls = launcher.run({"HOLON_LOCAL_LLM": "1"}, model="shared-id")
    assert code == 1
    assert args == []
    assert rmtree_calls == [(launcher.generated_agent_dir, {"ignore_errors": True})]
    assert REMEDY in capsys.readouterr().err


def test_selected_local_provider_reaches_pi_runner_command(
    launcher: _LauncherHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_three_providers(monkeypatch)
    code, _args, _ = launcher.run({"HOLON_LOCAL_LLM": "1"}, model="qwen3-omlx")
    assert code == 0
    _replace_env(monkeypatch, launcher.forwarded | {"PI_CODING_AGENT_DIR": local_llm.CONTAINER_AGENT_DIR})
    monkeypatch.setattr(os.path, "exists", lambda _path: False)
    cmd = get_runner("pi-agent").build_cmd("qwen3-omlx", "prompt.txt", "intent.json", "Hello")
    assert cmd[cmd.index("--provider") + 1] == "omlx-m5-max"


def _host_local_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _replace_env(monkeypatch, {"HOLON_LOCAL_LLM": "1", "HOME": str(tmp_path), "GITHUB_TOKEN": "mock-token"})
    _use_three_providers(monkeypatch)


def _skipped_probe(agent: str, model: str, **_kwargs: object) -> PreflightResult:
    return PreflightResult(
        status=PreflightStatus.OK,
        agent=agent,
        model=model,
        image="holon/agent-pi",
        exit_code=0,
        output_excerpt="",
        hint="",
        skipped=True,
    )


def _run_doctor_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], model: str
) -> tuple[int, dict]:
    monkeypatch.setattr(doctor, "run_preflight_probe", _skipped_probe)
    args = argparse.Namespace(agent="pi-agent", model=model, json=True, timeout=None)
    code = doctor.run_doctor(args, fetch=_fetcher(HEALTH_WARM))
    return code, json.loads(capsys.readouterr().out)


def test_doctor_accepts_host_local_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _host_local_env(monkeypatch, tmp_path)
    code, payload = _run_doctor_json(monkeypatch, capsys, "qwen3-omlx")
    assert payload["model"]["value"] == "qwen3-omlx"
    assert "error" not in payload
    assert payload["environment"]["ok"], payload["environment"]["lines"]
    assert code == 0


def test_doctor_rejects_ambiguous_model_with_remedy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _host_local_env(monkeypatch, tmp_path)
    code, payload = _run_doctor_json(monkeypatch, capsys, "shared-id")
    assert code == 1
    assert REMEDY in payload["error"]


def test_doctor_rejects_unknown_model_with_supported_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _host_local_env(monkeypatch, tmp_path)
    code, payload = _run_doctor_json(monkeypatch, capsys, "not-a-model")
    assert code == 1
    assert "Unrecognised model 'not-a-model'" in payload["error"]
    assert "holon models --agent pi" in payload["error"]
    assert "qwen3-omlx" in payload["available_models"]
    assert "claude-opus-5-5" in payload["available_models"]


def _resolution_outcome(resolve: Callable[[], str]) -> str:
    try:
        return resolve()
    except MissingModelError:
        return "rejected"


@pytest.mark.parametrize("model", ["qwen3-omlx", "shared-id", "missing-id", "not-a-model", "claude-opus-5-5"])
def test_doctor_and_flow_resolution_agree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str) -> None:
    _host_local_env(monkeypatch, tmp_path)
    doctor_outcome = _resolution_outcome(lambda: resolve_model("pi-agent", model, log=False, validate=True).value)
    flow_outcome = _resolution_outcome(lambda: resolve_runner_and_model("pi-agent", model)[1].value)
    assert doctor_outcome == flow_outcome
    assert (doctor_outcome == "qwen3-omlx") == (model == "qwen3-omlx")


def test_hosted_runner_validation_unchanged_under_local_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _host_local_env(monkeypatch, tmp_path)
    with pytest.raises(MissingModelError, match="Unrecognised model 'qwen3-omlx'"):
        resolve_model("claude", "qwen3-omlx", log=False, validate=True)
    assert resolve_model("claude", "qwen3-omlx", log=False).value == "qwen3-omlx"


def _launch_check_args(repo: Path, model: str) -> argparse.Namespace:
    (repo / "pkg").mkdir()
    (repo / "pkg" / "a.py").write_text("def compute_total(value):\n    return value * 2\n", encoding="utf-8")
    intent = {
        "slug": "demo-flow",
        "title": "Demo flow",
        "scope": ["pkg/a.py"],
        "goal": "Rename helper so its behaviour is self-explaining",
    }
    intent_path = repo / "intent.json"
    intent_path.write_text(json.dumps(intent), encoding="utf-8")
    return argparse.Namespace(
        intent_file=str(intent_path), target_worktree=str(repo), json=True, agent="pi-agent", model=model
    )


@pytest.mark.parametrize(("model", "expected_code"), [("shared-id", 1), ("qwen3-omlx", 0)])
def test_launch_check_reports_ambiguous_local_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    model: str,
    expected_code: int,
) -> None:
    _host_local_env(monkeypatch, tmp_path)
    code = launch_check.run(_launch_check_args(tmp_path, model))
    errors = json.loads(capsys.readouterr().out)["errors"]
    assert code == expected_code
    assert any(REMEDY in error for error in errors) == (expected_code == 1)
