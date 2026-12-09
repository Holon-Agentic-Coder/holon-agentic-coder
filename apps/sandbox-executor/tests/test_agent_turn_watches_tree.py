from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.budgets_timer import BudgetBreach
from sandbox_executor.entrypoint import conflict_resolver
from sandbox_executor.entrypoint.conflict_resolver_verify import AGENT_FAILED
from sandbox_executor.turns import TurnResult


class FakeAgent:
    def __init__(self, result: TurnResult) -> None:
        self.result = result
        self.turn_kwargs: dict[str, Any] = {}

    def build_command(self, prompt: str, model: str) -> list[str]:
        return ["fake-agent", model, prompt]

    def run_turn(self, cmd: list[str], **kwargs: Any) -> TurnResult:
        self.turn_kwargs = kwargs
        return self.result


def _install(monkeypatch: pytest.MonkeyPatch, result: TurnResult) -> FakeAgent:
    agent = FakeAgent(result)
    monkeypatch.setattr(conflict_resolver, "get_runner", lambda name: agent)
    monkeypatch.setattr(conflict_resolver, "run_turn", agent.run_turn)
    return agent


def test_agent_turn_watches_its_worktree(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    agent = _install(monkeypatch, TurnResult(returncode=0))

    assert conflict_resolver.run_agent_turn(str(tmp_path), "claude", "model", "prompt") is None
    assert agent.turn_kwargs["watch_tree"] == agent.turn_kwargs["cwd"] == str(tmp_path)
    assert "watch_path" not in agent.turn_kwargs


def test_unchanged_worktree_turn_breach_fails_the_agent_turn(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOLON_TURN_TIMEOUT_SECONDS", "1800")
    monkeypatch.delenv("HOLON_TURN_STALL_SECONDS", raising=False)
    breach = BudgetBreach("conflict-resolver", "turn", 1800, 1800.5)
    agent = _install(monkeypatch, TurnResult(returncode=-1, breach=breach))

    verdict = conflict_resolver.run_agent_turn(str(tmp_path), "claude", "model", "prompt")

    assert verdict is not None
    assert verdict.verdict == AGENT_FAILED
    assert verdict.reason.startswith("agent turn timed out")
    assert agent.turn_kwargs["turn_budgets"].turn_seconds == 1800
