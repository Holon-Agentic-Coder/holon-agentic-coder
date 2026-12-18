from __future__ import annotations

import ast
from pathlib import Path

import pytest
from sandbox_executor import agent_capabilities, agent_defaults, agent_id, local_llm
from sandbox_executor.runners import ModelCapability

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "sandbox_executor"


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
            for alias in node.names:
                modules.add(f"{node.module}.{alias.name}")
    return modules


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("antigravity-agent", "antigravity"),
        ("agent-claude", "claude"),
        ("  PI-AGENT  ", "pi"),
        ("codex", "codex"),
        ("", ""),
    ],
)
def test_agent_id_normalise_agent_id(raw: str, expected: str) -> None:
    assert agent_id.normalise_agent_id(raw) == expected


def test_agent_id_module_has_zero_sandbox_executor_imports() -> None:
    imported = _imported_modules(SRC_ROOT / "agent_id.py")
    assert not any(mod.startswith("sandbox_executor") for mod in imported)


def test_default_model_for_mapped_runner_and_unmapped_runner_error() -> None:
    assert agent_capabilities.default_model_for("claude-agent") == agent_capabilities.DEFAULT_MODELS["claude"]
    with pytest.raises(agent_capabilities.UnmappedAgentRunnerError, match="unknown-runner"):
        agent_capabilities.default_model_for("unknown-runner")
    with pytest.raises(agent_capabilities.UnmappedAgentRunnerError, match="no default model"):
        agent_capabilities.default_model_for("")


def test_get_model_capabilities_local_known_unknown_and_none(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_cap = ModelCapability(
        runner="claude",
        canonical_model="claude-test-1",
        aliases=["ct1"],
        effort_levels=["low", "high"],
        fallback_tier="Test",
    )
    monkeypatch.setattr(agent_capabilities, "_all_runner_capabilities", lambda: (fake_cap,))

    assert agent_capabilities.get_model_capabilities(None) == [fake_cap]
    assert [c.canonical_model for c in agent_capabilities.get_model_capabilities("local")] == ["local-model"]
    assert [c.canonical_model for c in agent_capabilities.get_model_capabilities("local-model")] == ["local-model"]
    assert agent_capabilities.get_model_capabilities("claude-agent")
    assert agent_capabilities.get_model_capabilities("nonexistent-runner") == []


def test_get_available_models_for_runner_preserves_order_and_deduplicates(monkeypatch: pytest.MonkeyPatch) -> None:
    caps = [
        ModelCapability(runner="pi", canonical_model="model-b", aliases=[], effort_levels=[], fallback_tier="Test"),
        ModelCapability(runner="pi", canonical_model="model-a", aliases=[], effort_levels=[], fallback_tier="Test"),
        ModelCapability(runner="pi", canonical_model="model-b", aliases=[], effort_levels=[], fallback_tier="Test"),
    ]
    monkeypatch.setattr(agent_capabilities, "get_model_capabilities", lambda _agent: caps)

    assert agent_capabilities.get_available_models_for_runner("pi-agent") == ["model-b", "model-a"]


def test_is_valid_model_for_runner_handles_canonical_alias_effort_invalid_and_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cap = ModelCapability(
        runner="claude",
        canonical_model="claude-fable-5-2",
        aliases=["claude-fable", "fable"],
        effort_levels=["low", "high"],
        fallback_tier="Test",
    )
    monkeypatch.setattr(
        agent_capabilities,
        "get_model_capabilities",
        lambda agent: [cap] if agent_id.normalise_agent_id(agent) == "claude" else [],
    )

    assert agent_capabilities.is_valid_model_for_runner("claude-agent", "claude-fable-5-2") is True
    assert agent_capabilities.is_valid_model_for_runner("claude-agent", "FABLE") is True
    assert agent_capabilities.is_valid_model_for_runner("claude-agent", "claude-fable-5-2-high") is True
    assert agent_capabilities.is_valid_model_for_runner("claude-agent", "not-a-model") is False
    assert agent_capabilities.is_valid_model_for_runner("unknown-runner", "anything-goes") is True


def test_normalise_model_and_effort_alias_default_and_unknown_runner() -> None:
    assert agent_capabilities.normalise_model_and_effort("claude-agent", "claude-fable", None) == (
        "claude-fable-5-2",
        None,
    )
    default_claude = agent_capabilities.default_model_for("claude-agent")
    assert agent_capabilities.normalise_model_and_effort("claude-agent", None, None)[0] == default_claude
    assert agent_capabilities.normalise_model_and_effort("claude-agent", "   ", None)[0] == default_claude
    assert agent_capabilities.normalise_model_and_effort("unknown-runner", "custom-model", "high") == (
        "custom-model",
        None,
    )


def test_agent_defaults_direct_reexport_identity_and_lazy_runner_capabilities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert agent_defaults.normalise_agent_id is agent_id.normalise_agent_id
    assert agent_defaults.UnmappedAgentRunnerError is agent_capabilities.UnmappedAgentRunnerError
    assert agent_defaults.DEFAULT_MODELS is agent_capabilities.DEFAULT_MODELS
    assert agent_defaults.default_model_for is agent_capabilities.default_model_for
    assert agent_defaults.get_model_capabilities is agent_capabilities.get_model_capabilities
    assert agent_defaults.get_available_models_for_runner is agent_capabilities.get_available_models_for_runner
    assert agent_defaults.is_valid_model_for_runner is agent_capabilities.is_valid_model_for_runner
    assert agent_defaults.normalise_model_and_effort is agent_capabilities.normalise_model_and_effort

    sentinel = (
        ModelCapability(
            runner="local-model",
            canonical_model="local-model",
            aliases=["local"],
            effort_levels=[],
            fallback_tier="Local Fallback",
        ),
    )
    monkeypatch.setattr(agent_defaults, "_all_runner_capabilities", lambda: sentinel)
    resolved_capabilities = agent_defaults.RUNNER_CAPABILITIES
    assert resolved_capabilities == sentinel
    assert isinstance(resolved_capabilities, tuple)

    with pytest.raises(AttributeError):
        _ = agent_defaults.NOT_A_REAL_ATTRIBUTE


def test_acyclic_imports_for_agent_capabilities_and_local_llm() -> None:
    cap_imports = _imported_modules(SRC_ROOT / "agent_capabilities.py")
    local_imports = _imported_modules(SRC_ROOT / "local_llm.py")

    assert not any("agent_defaults" in mod for mod in cap_imports)
    assert not any("agent_defaults" in mod for mod in local_imports)


def test_module_line_ceilings_for_agent_defaults_and_local_llm() -> None:
    agent_defaults_lines = len((SRC_ROOT / "agent_defaults.py").read_text(encoding="utf-8").splitlines())
    local_llm_lines = len(Path(local_llm.__file__).read_text(encoding="utf-8").splitlines())

    assert agent_defaults_lines <= 300
    assert local_llm_lines <= 859
