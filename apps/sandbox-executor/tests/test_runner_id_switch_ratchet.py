from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from sandbox_executor import (
    agent_defaults,
    agent_runner,
    local_llm,
    preflight,
    preflight_cooldown,
)
from sandbox_executor.agent_runner_base import StandardAgentRunner
from sandbox_executor.launcher import container_env, containers
from sandbox_executor.preflight_result import PreflightStatus
from sandbox_executor.runners import RUNNER_SPECS, RunnerSpec

_PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "src" / "sandbox_executor"
# why: runners/ owns runner definitions; claude_credential and local_llm are low-level helpers kept cycle-free.
_EXEMPT_RELATIVE_PATHS = frozenset({"claude_credential.py", "local_llm.py"})
_RUNNER_ID_NAMES = frozenset({"agent_id", "norm_agent_id"})
_NORMALISE_CALL_NAMES = frozenset({"normalise_agent_id", "normalize_agent_id"})
_RUNNER_IDS = frozenset(RUNNER_SPECS)


def _is_exempt(path: Path) -> bool:
    rel = path.relative_to(_PACKAGE_ROOT)
    return rel.parts[0] == "runners" or rel.as_posix() in _EXEMPT_RELATIVE_PATHS


def _is_agent_id_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Name) and node.id in _RUNNER_ID_NAMES:
        return True
    if isinstance(node, ast.Attribute) and node.attr in _RUNNER_ID_NAMES:
        return True
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name) and func.id in _NORMALISE_CALL_NAMES:
            return True
        if isinstance(func, ast.Attribute) and func.attr in _NORMALISE_CALL_NAMES:
            return True
    return False


def _has_runner_id_literal(node: ast.AST, runner_ids: frozenset[str]) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value in runner_ids
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return any(
            isinstance(elt, ast.Constant) and isinstance(elt.value, str) and elt.value in runner_ids for elt in node.elts
        )
    return False


def _find_switches_in_source(source: str, label: str, runner_ids: frozenset[str] = _RUNNER_IDS) -> list[str]:
    tree = ast.parse(source, filename=label)
    hits: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        sides = [node.left, *node.comparators]
        for left, right in zip(sides, sides[1:], strict=False):
            matched = (_is_agent_id_expr(left) and _has_runner_id_literal(right, runner_ids)) or (
                _is_agent_id_expr(right) and _has_runner_id_literal(left, runner_ids)
            )
            if matched:
                hits.append(f"{label}:{node.lineno}")
    return hits


def _scan_package() -> list[str]:
    violations: list[str] = []
    for py_file in sorted(_PACKAGE_ROOT.rglob("*.py")):
        if _is_exempt(py_file):
            continue
        rel = py_file.relative_to(_PACKAGE_ROOT).as_posix()
        violations.extend(_find_switches_in_source(py_file.read_text(encoding="utf-8"), rel))
    return violations


def test_no_literal_runner_id_switches_outside_runners() -> None:
    violations = _scan_package()
    assert violations == [], f"Literal runner-ID switches found outside runners/: {violations}"


@pytest.mark.parametrize(
    ("snippet", "expected_count"),
    [
        ('if agent_id == "claude": pass', 1),
        ('if norm_agent_id != "pi": pass', 1),
        ('if normalise_agent_id(agent) == "codex": pass', 1),
        ('if local_llm.normalize_agent_id(self.agent_id) != "pi": pass', 1),
        ('if self.agent_id != "claude": pass', 1),
        ('if agent_id in ("claude", "codex"): pass', 1),
        ('if agent_capabilities.credential_kind(agent_id) == "claude": pass', 0),
        ('if agent_capabilities.supports_local_llm(agent_id): pass', 0),
    ],
)
def test_ast_detector_matches_switches_and_ignores_capabilities(snippet: str, expected_count: int) -> None:
    assert len(_find_switches_in_source(snippet, "<snippet>")) == expected_count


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
