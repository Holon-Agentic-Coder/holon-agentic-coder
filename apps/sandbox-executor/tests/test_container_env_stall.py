import os
import subprocess
import sys

import pytest
from sandbox_executor.budgets import ENV_TURN_STALL, load_budgets
from sandbox_executor.launcher import container_env


@pytest.fixture
def clean_holon_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("HOLON_"):
            monkeypatch.delenv(name)
    monkeypatch.setattr(container_env.mounts, "resolve_github_token", lambda: (None, "none"))


def test_forwarded_env_sets_holon_agent_and_resolves_long_thinking_stall(clean_holon_env: None) -> None:
    forwarded = container_env.forwarded_env("planner", "antigravity-agent", pin_workspace=False)
    assert forwarded["HOLON_AGENT_ID"] == "antigravity"
    assert forwarded["HOLON_AGENT"] == "antigravity"
    assert load_budgets(forwarded).turn.stall_seconds == 300.0


def test_forwarded_env_preserves_explicit_host_holon_agent(
    clean_holon_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOLON_AGENT", "custom-runner")
    forwarded = container_env.forwarded_env("planner", "antigravity-agent", pin_workspace=False)
    assert forwarded["HOLON_AGENT"] == "custom-runner"
    assert forwarded["HOLON_AGENT_ID"] == "antigravity"


def test_forwarded_env_replaces_blank_host_holon_agent(clean_holon_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOLON_AGENT", "   ")
    forwarded = container_env.forwarded_env("planner", "antigravity-agent", pin_workspace=False)
    assert forwarded["HOLON_AGENT"] == "antigravity"
    assert forwarded["HOLON_AGENT_ID"] == "antigravity"


@pytest.mark.parametrize(("raw", "expected"), [("45", 45.0), ("0", 0.0)])
def test_forwarded_env_honours_explicit_stall_override(
    clean_holon_env: None, monkeypatch: pytest.MonkeyPatch, raw: str, expected: float
) -> None:
    monkeypatch.setenv(ENV_TURN_STALL, raw)
    forwarded = container_env.forwarded_env("executor", "antigravity-agent", pin_workspace=False)
    assert forwarded[ENV_TURN_STALL] == raw
    assert load_budgets(forwarded).turn.stall_seconds == expected


def test_forwarded_env_keeps_base_stall_for_non_long_thinking_agent(clean_holon_env: None) -> None:
    forwarded = container_env.forwarded_env("executor", "claude-agent", pin_workspace=False)
    assert forwarded["HOLON_AGENT_ID"] == "claude"
    assert forwarded["HOLON_AGENT"] == "claude"
    assert load_budgets(forwarded).turn.stall_seconds == 90.0


def _child_resolved_stall_seconds(forwarded: dict[str, str]) -> float:
    base_env = {key: value for key, value in os.environ.items() if not key.startswith("HOLON_")}
    child_env = {**base_env, **forwarded}
    snippet = (
        "import os; "
        "from sandbox_executor.budgets import load_budgets; "
        "print(load_budgets(os.environ).turn.stall_seconds)"
    )
    result = subprocess.run(
        [sys.executable, "-c", snippet],
        env=child_env,
        check=True,
        capture_output=True,
        text=True,
    )
    return float(result.stdout.strip())


def test_child_process_under_forwarded_env_resolves_long_thinking_stall(
    clean_holon_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    default_forwarded = container_env.forwarded_env("executor", "antigravity-agent", pin_workspace=False)
    assert _child_resolved_stall_seconds(default_forwarded) == 300.0

    monkeypatch.setenv(ENV_TURN_STALL, "45")
    override_forwarded = container_env.forwarded_env("executor", "antigravity-agent", pin_workspace=False)
    assert _child_resolved_stall_seconds(override_forwarded) == 45.0
