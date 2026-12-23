import pytest
from sandbox_executor import agent_defaults
from sandbox_executor.budget_limits import resolve_default_stall_seconds
from sandbox_executor.budgets import ENV_TURN_STALL, load_budgets

FABLE_MODEL = "claude-fable-5-2"


@pytest.mark.parametrize(
    ("model", "turn_seconds", "expected"),
    [
        (FABLE_MODEL, 3600.0, 600.0),
        ("Anthropic/Claude-Fable-5-2 ", 3600.0, 600.0),
        (FABLE_MODEL, 450.0, 450.0),
        (FABLE_MODEL, None, 600.0),
        ("claude-opus-5-5", 3600.0, 300.0),
        ("claude-haiku-4-5", 3600.0, 90.0),
        ("   ", 3600.0, 90.0),
    ],
)
def test_model_table_decides_the_default_stall_budget(model: str, turn_seconds: float | None, expected: float) -> None:
    assert resolve_default_stall_seconds({"HOLON_MODEL": model}, turn_seconds) == expected


def test_long_thinking_agent_keeps_300_seconds() -> None:
    env = {"HOLON_AGENT": "codex", "HOLON_MODEL": "plain-model"}
    assert resolve_default_stall_seconds(env, 3600.0) == 300.0


def test_fable_alias_from_the_command_line_gets_600_seconds() -> None:
    resolved_model = agent_defaults.resolve_model("claude-agent", "fable", {}, log=False).value
    assert "claude-fable" in resolved_model
    assert load_budgets({"HOLON_MODEL": resolved_model}).turn.stall_seconds == 600.0


@pytest.mark.parametrize(("raw", "expected"), [("0", 0.0), ("45", 45.0), ("900", 900.0)])
def test_explicit_stall_setting_wins_over_the_model_default(raw: str, expected: float) -> None:
    env = {"HOLON_MODEL": FABLE_MODEL, ENV_TURN_STALL: raw}
    assert load_budgets(env).turn.stall_seconds == expected
