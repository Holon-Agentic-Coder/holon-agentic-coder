from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import (
    agent_capabilities,
    agent_defaults,
    agent_runner,
    local_llm,
    preflight,
    preflight_cooldown,
    preflight_probe_cmd,
    review_ensemble_isolation,
)
from sandbox_executor.agent_runner_base import StandardAgentRunner
from sandbox_executor.budget_limits import is_long_thinking_env
from sandbox_executor.claude_credential import (
    CLAUDE_CREDENTIAL_ENV_NAMES,
    CLAUDE_CREDENTIAL_KIND,
    HOLON_OAUTH_TOKEN_ENV,
    OAUTH_TOKEN_PREFIX,
    pin_claude_credential,
)
from sandbox_executor.launcher import container_env, containers
from sandbox_executor.preflight_result import PreflightStatus
from sandbox_executor.runner_dispatch_tables import (
    LONG_THINKING_AGENT_IDS,
    RECOGNISED_RUNNER_COMMANDS,
    WRAPPED_AGENT_PROCESS_NAMES,
)
from sandbox_executor.runners import RUNNER_SPECS, RunnerSpec
from sandbox_executor.runners.antigravity import ANTIGRAVITY_WRITABLE_TMPFS
from sandbox_executor.runners.pi import CONTAINER_HOME
from sandbox_executor.runners.spec import ReviewerPrivateState

from tests.leak_assertions import make_probe

# why: `python -c` puts its working directory first on the import path, so the checked-out package is imported.
_SRC_DIR = Path(__file__).resolve().parents[1] / "src"


def test_long_thinking_agent_ids_cover_bare_and_agent_suffixed_ids() -> None:
    assert frozenset({"antigravity", "antigravity-agent", "codex", "codex-agent"}) == LONG_THINKING_AGENT_IDS
    assert is_long_thinking_env({"HOLON_AGENT": "Codex-Agent"})
    assert not is_long_thinking_env({"HOLON_AGENT": "claude"})


def test_recognised_runner_commands_keep_unregistered_names_and_leave_pi_out() -> None:
    expected = frozenset({"claude", "codex", "agy", "gemini", "opencode", "aider", "cursor", "antigravity"})
    assert expected == RECOGNISED_RUNNER_COMMANDS
    assert "pi" not in RECOGNISED_RUNNER_COMMANDS


def test_wrapped_agent_process_names_are_codex_only() -> None:
    assert frozenset({"codex"}) == WRAPPED_AGENT_PROCESS_NAMES


def test_reviewer_private_states_match_the_previous_table() -> None:
    states = review_ensemble_isolation._AGENT_STATES
    assert set(states) == set(RUNNER_SPECS)
    assert states["claude"] == ReviewerPrivateState(
        "CLAUDE_CONFIG_DIR",
        "~/.claude",
        ("settings.json",),
        temp_variable="CLAUDE_CODE_TMPDIR",
        login_variable="CLAUDE_SECURESTORAGE_CONFIG_DIR",
    )
    assert states["codex"] == ReviewerPrivateState("CODEX_HOME", "~/.codex", ("auth.json", "config.toml"))
    assert states["pi"] == ReviewerPrivateState(
        "PI_CODING_AGENT_DIR", "~/.pi/agent", ("auth.json", "models.json", "settings.json")
    )
    assert states["opencode"] == ReviewerPrivateState(
        "XDG_DATA_HOME", "~/.local/share", (os.path.join("opencode", "auth.json"), "uv")
    )


def test_antigravity_registry_entry_carries_its_dispatch_fields() -> None:
    antigravity = RUNNER_SPECS["antigravity"]
    writable_dirs = frozenset(
        os.path.relpath(mount.partition(":")[0], CONTAINER_HOME) for mount in ANTIGRAVITY_WRITABLE_TMPFS
    )
    assert antigravity.long_thinking
    assert antigravity.turn_command_names == ("agy", "antigravity")
    assert antigravity.reviewer_private_state == ReviewerPrivateState("HOME", "~", unlinked=writable_dirs)
    assert review_ensemble_isolation.has_private_agent_state("codex-agent")
    assert not review_ensemble_isolation.has_private_agent_state("unknown")


def test_bare_runner_spec_has_neutral_dispatch_defaults() -> None:
    spec = RunnerSpec(agent_id="fake", image="holon/agent-fake", default_model="m", ticker=None, api_key_env_vars=())
    assert spec.long_thinking is False
    assert spec.turn_command_names == ()
    assert spec.wrapped_process_names == ()
    assert spec.reviewer_private_state is None


def test_non_claude_runner_drops_the_forwarded_claude_token() -> None:
    generic_key = make_probe("generic")
    forwarded = {HOLON_OAUTH_TOKEN_ENV: make_probe("oauth"), "HOLON_AGENT_KEY": generic_key}
    pin_claude_credential(forwarded, agent_capabilities.credential_kind("codex"))
    assert forwarded == {"HOLON_AGENT_KEY": generic_key}


@pytest.mark.parametrize(
    "module",
    [
        "runner_dispatch_tables",
        "budget_limits",
        "flow_observability",
        "turns",
        "claude_credential",
        "review_ensemble_isolation",
    ],
)
def test_changed_module_imports_in_a_fresh_interpreter(module: str) -> None:
    result = subprocess.run(
        [sys.executable, "-c", f"import sandbox_executor.{module}"],
        cwd=_SRC_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _register_fake_runner(monkeypatch: pytest.MonkeyPatch, spec: RunnerSpec) -> None:
    monkeypatch.setitem(RUNNER_SPECS, spec.agent_id, spec)
    monkeypatch.setitem(agent_defaults.AGENT_IMAGE_MAPPING, spec.agent_id, spec.image)
    monkeypatch.setitem(preflight.AGENT_IMAGE_MAPPING, spec.agent_id, spec.image)
    monkeypatch.setitem(
        agent_runner.runners,
        spec.agent_id,
        StandardAgentRunner(spec.agent_id, spec.agent_id, "--model"),
    )


def _clear_holon_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    for var in (
        "HOLON_AGENT_KEY",
        "HOLON_AGENT_OSS_MODE",
        "HOLON_AGENT_PROVIDER",
        local_llm.ENV_LOCAL_MODE,
        local_llm.ENV_LOCAL_PROVIDER,
        local_llm.ENV_LOCAL_BASE_URL,
        local_llm.ENV_LOCAL_MODELS,
    ):
        monkeypatch.delenv(var, raising=False)


def test_fake_local_llm_runner_honoured_by_preflight_cooldown_and_launcher(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_holon_env(monkeypatch, tmp_path)
    spec = RunnerSpec(
        agent_id="fake-local",
        image="holon/agent-fake-local",
        default_model="fake-local-model",
        ticker=None,
        api_key_env_vars=("HOLON_AGENT_KEY",),
        supports_local_gateway=True,
    )
    _register_fake_runner(monkeypatch, spec)
    monkeypatch.setenv(local_llm.ENV_LOCAL_MODE, "1")
    monkeypatch.setenv(local_llm.ENV_LOCAL_PROVIDER, "ollama")

    preflight_cooldown.record_cooldown("fake-local", "fake-local-model", "quota", ttl_seconds=120.0)
    assert preflight_cooldown.active_cooldown_result("fake-local", "fake-local-model") is None

    def _fail_if_invoked(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("container probe should be skipped for local-LLM runner")

    result = preflight.run_preflight_probe("fake-local", "fake-local-model", runner_fn=_fail_if_invoked)
    assert result.ok
    assert result.skipped

    forwarded = container_env.forwarded_env("executor", "fake-local", pin_workspace=False)
    assert forwarded["HOLON_AGENT_PROVIDER"] == "ollama"

    prepared_dir = str(tmp_path / "fake-agent-dir")
    prepared: list[str] = []

    def _fake_prepare(self: containers.ContainerLaunch) -> tuple[str, dict[str, Any]]:
        prepared.append(self.agent_id)
        return prepared_dir, {"providers": {}}

    monkeypatch.setattr(containers.ContainerLaunch, "_prepare_local_agent_dir", _fake_prepare)
    launch = containers.ContainerLaunch("executor", spec.image, [], "fake-local")
    launch._local_model({})

    assert prepared == ["fake-local"]
    assert "Warning: host-local model mode applies" not in capsys.readouterr().err


def test_fake_oss_mode_runner_honoured_by_preflight(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_holon_env(monkeypatch, tmp_path)
    monkeypatch.setenv("HOLON_AGENT_OSS_MODE", "true")
    monkeypatch.setitem(
        RUNNER_SPECS,
        "fake-oss",
        RunnerSpec(
            agent_id="fake-oss",
            image="holon/agent-fake-oss",
            default_model="m",
            ticker=None,
            api_key_env_vars=("HOLON_AGENT_KEY",),
            supports_oss_mode=True,
        ),
    )
    monkeypatch.setitem(
        RUNNER_SPECS,
        "fake-no-oss",
        RunnerSpec(
            agent_id="fake-no-oss",
            image="holon/agent-fake-no-oss",
            default_model="m",
            ticker=None,
            api_key_env_vars=("HOLON_AGENT_KEY",),
            supports_oss_mode=False,
        ),
    )

    assert preflight._missing_credential_output("fake-oss", "fake-oss", []) is None
    assert preflight._missing_credential_output("fake-no-oss", "fake-no-oss", []) is not None


def test_fake_runner_legacy_migrator_and_not_logged_in_hint_honoured_by_preflight(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_holon_env(monkeypatch, tmp_path)
    migrator_calls: list[str] = []
    spec = RunnerSpec(
        agent_id="fake-hook",
        image="holon/agent-fake-hook",
        default_model="fake-model",
        ticker=None,
        api_key_env_vars=("HOLON_AGENT_KEY",),
        legacy_token_migrator=lambda: migrator_calls.append("migrated"),
        not_logged_in_hint_provider=lambda: "run fake-hook login",
    )
    _register_fake_runner(monkeypatch, spec)

    def _fail_if_invoked(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("container probe should not run when credentials are missing")

    result = preflight.run_preflight_probe("fake-hook", "fake-model", runner_fn=_fail_if_invoked)
    assert migrator_calls == ["migrated"]
    assert result.status is PreflightStatus.NOT_LOGGED_IN
    assert result.hint == "run fake-hook login"


_FAKE_RUNNER_OF_CLAUDE_KIND = RunnerSpec(
    agent_id="fake-claude-kind",
    image="holon/agent-fake-claude-kind",
    default_model="m",
    ticker=None,
    api_key_env_vars=(),
    credential_kind=CLAUDE_CREDENTIAL_KIND,
)
_CLAUDE_OF_GENERIC_KIND = replace(RUNNER_SPECS["claude"], credential_kind="generic")


@pytest.mark.parametrize(("spec", "pinned"), [(_FAKE_RUNNER_OF_CLAUDE_KIND, True), (_CLAUDE_OF_GENERIC_KIND, False)])
def test_pin_follows_the_declared_credential_kind_not_the_runner_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, spec: RunnerSpec, pinned: bool
) -> None:
    _clear_holon_env(monkeypatch, tmp_path)
    _register_fake_runner(monkeypatch, spec)
    for name in CLAUDE_CREDENTIAL_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    token = OAUTH_TOKEN_PREFIX + make_probe("pinned")
    monkeypatch.setenv(HOLON_OAUTH_TOKEN_ENV, token)
    expected = token if pinned else None

    forwarded = preflight_probe_cmd._collect_forwarded_holon_env(spec.agent_id)
    direct = {HOLON_OAUTH_TOKEN_ENV: token}
    pin_claude_credential(direct, agent_capabilities.credential_kind(spec.agent_id))

    assert forwarded.get(HOLON_OAUTH_TOKEN_ENV) == expected
    assert direct.get(HOLON_OAUTH_TOKEN_ENV) == expected
