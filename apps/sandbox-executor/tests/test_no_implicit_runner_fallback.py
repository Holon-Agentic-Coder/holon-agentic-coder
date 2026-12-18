from __future__ import annotations

from pathlib import Path

import pytest
from sandbox_executor import agent_capabilities, agent_defaults
from sandbox_executor.entrypoint.execution_args import ExecutionArgs
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.container_agent import container_agent
from sandbox_executor.launcher import role_dispatch

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "sandbox_executor"
ANTIGRAVITY_DEFAULT_MODEL = "gemini-3.8-flash-medium"


def test_no_source_module_names_the_implicit_fallback_runner() -> None:
    needle = "FALLBACK" + "_AGENT"
    offenders = [path for path in SRC_ROOT.rglob("*.py") if needle in path.read_text(encoding="utf-8")]

    assert offenders == []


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


@pytest.mark.parametrize("agent", [*sorted(agent_capabilities.DEFAULT_MODELS), "unknown-runner"])
@pytest.mark.parametrize("model", [None, "", "   "])
def test_normalise_model_and_effort_refuses_a_missing_model(agent: str, model: str | None) -> None:
    with pytest.raises(agent_capabilities.MissingModelError, match="Model is mandatory"):
        agent_capabilities.normalise_model_and_effort(agent, model)


@pytest.mark.parametrize("model", [None, ""])
def test_an_empty_model_never_resolves_to_the_antigravity_default(model: str | None) -> None:
    with pytest.raises(agent_capabilities.MissingModelError):
        canonical, effort = agent_capabilities.normalise_model_and_effort("antigravity-agent", model)
        assert (canonical, effort) != (ANTIGRAVITY_DEFAULT_MODEL, None)


def test_missing_model_error_is_one_class_across_modules() -> None:
    assert agent_defaults.MissingModelError is agent_capabilities.MissingModelError
    assert issubclass(agent_capabilities.MissingModelError, ValueError)


def test_resolve_model_without_a_model_for_an_unmapped_runner_raises_missing_model() -> None:
    with pytest.raises(agent_defaults.MissingModelError, match="Model is mandatory") as raised:
        agent_defaults.resolve_model("local-model", None, {}, log=False)

    assert "e.g." not in str(raised.value)


def test_resolve_model_without_a_model_names_the_mapped_runner_example() -> None:
    with pytest.raises(agent_defaults.MissingModelError, match=agent_capabilities.DEFAULT_MODELS["claude"]):
        agent_defaults.resolve_model("claude-agent", None, {}, log=False)


def _refuse_container_launch(*args: object, **kwargs: object) -> int:
    raise AssertionError("run_docker_container must not be reached")


@pytest.mark.parametrize("runner", [None, "", "  "])
def test_dispatch_refuses_a_non_intent_role_without_a_runner(
    runner: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(role_dispatch.containers, "run_docker_container", _refuse_container_launch)

    with pytest.raises(agent_defaults.MissingAgentRunnerError, match="planner"):
        role_dispatch.dispatch_role_agent("planner", runner, "claude-opus-5-5", [])


def test_dispatch_refuses_the_inherit_placeholder_before_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(role_dispatch.containers, "run_docker_container", _refuse_container_launch)

    with pytest.raises(agent_defaults.UnmappedAgentRunnerError):
        role_dispatch.dispatch_role_agent("planner", "inherit", None, [])


def test_from_argv_requires_a_runner() -> None:
    with pytest.raises(agent_defaults.MissingAgentRunnerError, match="runner"):
        ExecutionArgs.from_argv(["executor", "plan-branch"])


@pytest.mark.parametrize("argv_tail", [[], [""]])
def test_from_argv_requires_a_model(argv_tail: list[str]) -> None:
    with pytest.raises(agent_defaults.MissingModelError, match="Model is mandatory"):
        ExecutionArgs.from_argv(["executor", "plan-branch", "claude-agent", *argv_tail])


def test_from_argv_accepts_an_explicit_runner_and_model() -> None:
    args = ExecutionArgs.from_argv(["executor", "plan-branch", "claude-agent", "claude-opus-5-5"])

    assert (args.agent_name, args.model_name, args.partial_branch) == ("claude-agent", "claude-opus-5-5", None)


def test_flow_context_defaults_to_an_unresolved_runner_and_model() -> None:
    context = FlowContext()

    assert (context.agent, context.model) == ("", "")


def test_container_agent_passes_the_runner_or_the_inherit_placeholder() -> None:
    assert container_agent(FlowContext(agent="claude-agent")) == "claude-agent"
    assert container_agent(FlowContext()) == "inherit"
