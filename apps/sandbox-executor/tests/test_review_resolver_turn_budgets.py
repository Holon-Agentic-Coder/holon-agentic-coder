import inspect
import json
from pathlib import Path

import pytest
from sandbox_executor.agent_runner import AgentRunner, get_runner
from sandbox_executor.budgets import BudgetBreach, StageTimer, TurnBudgets
from sandbox_executor.entrypoint import review_loop_resolver
from sandbox_executor.entrypoint.review_loop_resolver import _run_resolver_agent
from sandbox_executor.turns import TurnResult


def _captured_turn_budgets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> object:
    dispositions_path = str(tmp_path / "dispositions.json")
    captured: dict[str, object] = {}

    def fake_run_turn(cmd: list[str], cwd: str | None = None, **kwargs: object) -> TurnResult:
        captured["turn_budgets"] = kwargs.get("turn_budgets")
        with open(dispositions_path, "w", encoding="utf-8") as f:
            json.dump([{"id": "FIND-001", "disposition": "applied", "rejection_reason": None}], f)
        return TurnResult(returncode=0)

    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda _agent_id: get_runner("antigravity-agent"))
    monkeypatch.setattr(review_loop_resolver, "run_turn", fake_run_turn)
    _run_resolver_agent(str(tmp_path), "antigravity-agent", "test-model", "prompt", dispositions_path)
    return captured["turn_budgets"]


def test_resolver_turn_receives_configured_budgets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOLON_TURN_STALL_SECONDS", "900")
    monkeypatch.setenv("HOLON_TURN_TIMEOUT_SECONDS", "1800")

    turn_budgets = _captured_turn_budgets(tmp_path, monkeypatch)

    assert isinstance(turn_budgets, TurnBudgets)
    assert turn_budgets.stall_seconds == 900
    assert turn_budgets.turn_seconds == 1800


def test_resolver_turn_uses_default_budgets_when_unset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HOLON_TURN_STALL_SECONDS", raising=False)
    monkeypatch.delenv("HOLON_TURN_TIMEOUT_SECONDS", raising=False)

    assert _captured_turn_budgets(tmp_path, monkeypatch) == TurnBudgets()


def test_run_resolver_agent_with_autospec_agent_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_dir = str(tmp_path)
    dispositions_path = str(tmp_path / "dispositions.json")
    build_calls: list[tuple[str, str]] = []
    run_calls: list[tuple[list[str], str | None, TurnBudgets | None, str | None]] = []

    class _SpecRunner:
        def build_command(self, prompt: str, model_name: str) -> list[str]:
            inspect.signature(AgentRunner.build_command).bind(self, prompt, model_name)
            build_calls.append((prompt, model_name))
            return ["spec-agent", "--model", model_name, prompt]

    def fake_run_turn(
        cmd: list[str],
        cwd: str | None = None,
        turn_budgets: TurnBudgets | None = None,
        watch_tree: str | None = None,
        stage_timer: StageTimer | None = None,
    ) -> TurnResult:
        run_calls.append((cmd, cwd, turn_budgets, watch_tree))
        return TurnResult(returncode=0)

    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda _agent_id: _SpecRunner())
    monkeypatch.setattr(review_loop_resolver, "run_turn", fake_run_turn)
    with pytest.raises(RuntimeError, match="no usable output"):
        _run_resolver_agent(repo_dir, "spec-agent", "test-model", "prompt", dispositions_path)

    assert build_calls == [("prompt", "test-model")]
    assert len(run_calls) == 1
    assert run_calls[0][0] == ["spec-agent", "--model", "test-model", "prompt"]
    assert run_calls[0][1] == repo_dir
    assert isinstance(run_calls[0][2], TurnBudgets)
    assert run_calls[0][3] == repo_dir


def test_run_resolver_agent_fallback_to_compose_cmd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_dir = str(tmp_path)
    dispositions_path = str(tmp_path / "dispositions.json")
    run_calls: list[tuple[list[str], str | None, TurnBudgets | None, str | None]] = []

    class FallbackOnlyRunner:
        def compose_cmd(self, model_name: str, full_prompt: str) -> list[str]:
            return ["fallback-agent", "--model", model_name, full_prompt]

    fallback_runner = FallbackOnlyRunner()
    assert not hasattr(fallback_runner, "build_command")

    def fake_run_turn(
        cmd: list[str],
        cwd: str | None = None,
        turn_budgets: TurnBudgets | None = None,
        watch_tree: str | None = None,
        stage_timer: StageTimer | None = None,
    ) -> TurnResult:
        run_calls.append((cmd, cwd, turn_budgets, watch_tree))
        return TurnResult(returncode=0)

    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda _agent_id: fallback_runner)
    monkeypatch.setattr(review_loop_resolver, "run_turn", fake_run_turn)
    with pytest.raises(RuntimeError, match="no usable output"):
        _run_resolver_agent(repo_dir, "fallback-agent", "test-model", "prompt", dispositions_path)

    assert len(run_calls) == 1
    assert run_calls[0][0] == ["fallback-agent", "--model", "test-model", "prompt"]
    assert run_calls[0][1] == repo_dir
    assert isinstance(run_calls[0][2], TurnBudgets)
    assert run_calls[0][3] == repo_dir


def test_resolver_turn_watches_worktree_and_times_out_on_turn_breach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_dir = str(tmp_path)
    dispositions_path = str(tmp_path / "dispositions.json")
    recorded: dict[str, object] = {}

    def fake_run_turn(cmd: list[str], cwd: str | None = None, **kwargs: object) -> TurnResult:
        recorded["cwd"] = cwd
        recorded["kwargs"] = kwargs
        return TurnResult(returncode=0, breach=BudgetBreach("resolver", "turn", 1800, 1800.5))

    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda _agent_id: get_runner("antigravity-agent"))
    monkeypatch.setattr(review_loop_resolver, "run_turn", fake_run_turn)
    with pytest.raises(RuntimeError, match="Resolver agent timed out"):
        _run_resolver_agent(repo_dir, "antigravity-agent", "test-model", "prompt", dispositions_path)

    kwargs = recorded["kwargs"]
    assert isinstance(kwargs, dict)
    assert kwargs["watch_tree"] == recorded["cwd"] == repo_dir
    assert "watch_path" not in kwargs
