from __future__ import annotations

import ast
import itertools
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import agent_defaults, agent_runner, local_llm, preflight, preflight_cooldown
from sandbox_executor.agent_runner_base import StandardAgentRunner
from sandbox_executor.launcher import container_env, containers
from sandbox_executor.preflight_result import PreflightStatus
from sandbox_executor.runners import RUNNER_SPECS, RunnerSpec

_PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "src" / "sandbox_executor"
_VARIANTS_MODULE = "agent_runner_variants.py"
_AGENT_SUFFIX = "-agent"
_CREDENTIAL_KIND_LOOKUP = "credential_kind"
_MULTI_ID_COLLECTION_SIZE = 2
# why: agy is the antigravity binary name; it is pinned so the rule does not depend on what the specs declare.
_RUNNER_IDS = frozenset(
    {
        "agy",
        *RUNNER_SPECS,
        *(agent_id + _AGENT_SUFFIX for agent_id in RUNNER_SPECS),
        *(name for spec in RUNNER_SPECS.values() for name in spec.turn_command_names),
    }
)

Rule = Callable[[ast.AST, frozenset[str]], str | None]


def _runner_ids_among(nodes: Iterable[ast.AST | None], runner_ids: frozenset[str]) -> list[str]:
    values = [node.value for node in nodes if isinstance(node, ast.Constant) and isinstance(node.value, str)]
    return [value for value in values if value in runner_ids]


def _names_runner_id(node: ast.AST, runner_ids: frozenset[str]) -> bool:
    candidates = node.elts if isinstance(node, (ast.Tuple, ast.List, ast.Set)) else [node]
    return bool(_runner_ids_among(candidates, runner_ids))


def _is_credential_kind_lookup(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
    return name == _CREDENTIAL_KIND_LOOKUP


def _comparison_finding(node: ast.AST, runner_ids: frozenset[str]) -> str | None:
    if not isinstance(node, ast.Compare):
        return None
    for left, right in itertools.pairwise([node.left, *node.comparators]):
        for literal, other in ((left, right), (right, left)):
            if _names_runner_id(literal, runner_ids) and not _is_credential_kind_lookup(other):
                return "comparison"
    return None


def _set_finding(node: ast.AST, runner_ids: frozenset[str]) -> str | None:
    if isinstance(node, ast.Set) and _runner_ids_among(node.elts, runner_ids):
        return "set"
    return None


def _collection_finding(node: ast.AST, runner_ids: frozenset[str]) -> str | None:
    if not isinstance(node, (ast.Tuple, ast.List)):
        return None
    multi_id = len(_runner_ids_among(node.elts, runner_ids)) >= _MULTI_ID_COLLECTION_SIZE
    return "collection" if multi_id else None


def _dict_finding(node: ast.AST, runner_ids: frozenset[str]) -> str | None:
    if isinstance(node, ast.Dict) and _runner_ids_among(node.keys, runner_ids):
        return "dict"
    return None


def _match_finding(node: ast.AST, runner_ids: frozenset[str]) -> str | None:
    if isinstance(node, ast.MatchValue) and _runner_ids_among([node.value], runner_ids):
        return "match"
    return None


_TABLE_RULES: tuple[Rule, ...] = (_set_finding, _collection_finding, _dict_finding, _match_finding)


def _rules_for(label: str) -> tuple[Rule, ...]:
    if label == _VARIANTS_MODULE:
        return (_comparison_finding,)
    return (_comparison_finding, *_TABLE_RULES)


def _find_dispatch_in_source(source: str, label: str, runner_ids: frozenset[str] = _RUNNER_IDS) -> list[str]:
    rules = _rules_for(label)
    return [
        f"{label}:{node.lineno}:{finding}"
        for node in ast.walk(ast.parse(source, filename=label))
        for rule in rules
        if (finding := rule(node, runner_ids))
    ]


def _scan_package() -> list[str]:
    violations: list[str] = []
    for py_file in sorted(_PACKAGE_ROOT.rglob("*.py")):
        rel = py_file.relative_to(_PACKAGE_ROOT)
        if rel.parts[0] == "runners":
            continue
        violations.extend(_find_dispatch_in_source(py_file.read_text(encoding="utf-8"), rel.as_posix()))
    return violations


def test_no_literal_runner_id_switches_outside_runners() -> None:
    violations = _scan_package()
    assert violations == [], f"Literal runner-ID dispatch found outside runners/: {violations}"


@pytest.mark.parametrize(
    ("snippet", "expected"),
    [
        ('if agent_id == "claude": pass', True),
        ('if norm_agent_id != "pi": pass', True),
        ('if kind == "codex": pass', True),
        ('if normalise_agent_id(agent) == "codex": pass', True),
        ('if self.agent_id != "claude": pass', True),
        ('if runner is not None and runner == "agy": pass', True),
        ('if name == "codex-agent": pass', True),
        ('if agent in ("claude", "codex"): pass', True),
        ('NAMES = frozenset({"claude", "opencode"})\nif name in NAMES: pass', True),
        ('WRAPPED = frozenset({"codex"})', True),
        ('IDS = ("pi", "antigravity")', True),
        ('match agent:\n    case "claude":\n        pass', True),
        ('match agent:\n    case "pi" | "codex":\n        pass', True),
        ('TABLE = {"codex": 1}', True),
        ('if agent_capabilities.credential_kind(agent_id) == "claude": pass', False),
        ('if credential_kind(agent) != "claude": pass', False),
        ("if agent_capabilities.supports_local_llm(agent_id): pass", False),
        ('subprocess.run(["codex", "exec", "--json"])', False),
        ('cmd = ("claude", "-p", prompt)', False),
        ('TOOLS = {"read", "grep"}', False),
        ('if norm in ("local", "local-model"): pass', False),
    ],
)
def test_ast_detector_flags_runner_id_dispatch_forms(snippet: str, expected: bool) -> None:
    assert bool(_find_dispatch_in_source(snippet, "<snippet>")) is expected


def test_variants_module_may_hold_runner_tables_but_not_comparisons() -> None:
    assert _find_dispatch_in_source('TABLE = {"codex": 1}', _VARIANTS_MODULE) == []
    assert _find_dispatch_in_source('if agent == "codex": pass', _VARIANTS_MODULE) != []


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
