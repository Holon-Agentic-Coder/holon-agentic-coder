from __future__ import annotations

from pathlib import Path

import pytest
from sandbox_executor import agent_capabilities

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "sandbox_executor"
ANTIGRAVITY_DEFAULT_MODEL = "gemini-3.8-flash-medium"


def test_the_antigravity_default_model_is_named_only_by_its_runner_spec() -> None:
    naming_modules = {
        path.relative_to(SRC_ROOT).as_posix()
        for path in SRC_ROOT.rglob("*.py")
        if ANTIGRAVITY_DEFAULT_MODEL in path.read_text(encoding="utf-8")
    }

    assert naming_modules == {"runners/antigravity.py"}


def test_default_model_for_returns_the_mapped_model() -> None:
    assert agent_capabilities.default_model_for("claude-agent") == agent_capabilities.DEFAULT_MODELS["claude"]


@pytest.mark.parametrize("runner", ["unknown-runner", ""])
def test_default_model_for_refuses_a_runner_without_a_mapped_model(runner: str) -> None:
    with pytest.raises(agent_capabilities.UnmappedAgentRunnerError, match="has no default model") as raised:
        agent_capabilities.default_model_for(runner)

    assert isinstance(raised.value, ValueError)
