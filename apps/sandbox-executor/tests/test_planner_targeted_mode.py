from __future__ import annotations

import pathlib

import pytest
from sandbox_executor.entrypoint.planner import _split_revise_token
from sandbox_executor.entrypoint.planner_test_mode import (
    FULL_PLANNER_TEST_RULE,
    TARGETED_EXECUTE_TESTS_FLAG,
    TARGETED_PLANNER_TEST_RULE,
    apply_planner_test_mode,
    split_targeted_tests_flag,
)
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.dispatch import _role_arguments

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
PLANNER_TEMPLATE = (REPO_ROOT / "holon-config" / "prompts" / "planner.template.md").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("switches", "expected_args"),
    [
        ({"targeted_execute_tests": True}, ["I-1/_", "agent", "model", TARGETED_EXECUTE_TESTS_FLAG]),
        ({"targeted_execute_tests": False}, ["I-1/_", "agent", "model"]),
        ({"targeted_review_tests": True}, ["I-1/_", "agent", "model"]),
    ],
)
def test_dispatch_passes_targeted_flag_to_planner_only_when_execute_is_targeted(
    switches: dict[str, bool], expected_args: list[str]
) -> None:
    context = FlowContext(token_reduce=False, **switches)

    args = _role_arguments(context, "planner", ["I-1/_", "agent", "model"])

    assert args == expected_args


@pytest.mark.parametrize(
    ("raw_argv", "expected_positional", "expected_targeted", "expected_revised"),
    [
        (["planner.py", "I-1/_", "agent", "model"], ["planner.py", "I-1/_", "agent", "model"], False, None),
        (
            ["planner.py", "I-1/_", "agent", "model", TARGETED_EXECUTE_TESTS_FLAG],
            ["planner.py", "I-1/_", "agent", "model"],
            True,
            None,
        ),
        (
            ["planner.py", "I-1/_", "agent", "model", "--revise-plan=I-1/P-2/_", TARGETED_EXECUTE_TESTS_FLAG],
            ["planner.py", "I-1/_", "agent", "model"],
            True,
            "I-1/P-2/_",
        ),
        (
            ["planner.py", "I-1/_", "agent", "model", "--revise-plan=I-1/P-2/_"],
            ["planner.py", "I-1/_", "agent", "model"],
            False,
            "I-1/P-2/_",
        ),
    ],
)
def test_planner_argv_parses_with_and_without_targeted_flag_and_revise_token(
    raw_argv: list[str],
    expected_positional: list[str],
    expected_targeted: bool,
    expected_revised: str | None,
) -> None:
    without_targeted, targeted = split_targeted_tests_flag(raw_argv)
    positional, revised = _split_revise_token(without_targeted)

    assert positional == expected_positional
    assert targeted is expected_targeted
    assert revised == expected_revised


def test_apply_planner_test_mode_fills_placeholder_for_both_modes() -> None:
    assert "{test_run_rule}" in PLANNER_TEMPLATE

    full = apply_planner_test_mode(PLANNER_TEMPLATE, targeted_tests=False)
    assert "{test_run_rule}" not in full
    assert FULL_PLANNER_TEST_RULE in full
    assert "uv run task test" in full

    targeted = apply_planner_test_mode(PLANNER_TEMPLATE, targeted_tests=True)
    flat = " ".join(targeted.split()).lower()

    assert "{test_run_rule}" not in targeted
    assert TARGETED_PLANNER_TEST_RULE in targeted
    assert "uv run task test" not in flat
    assert "full suite" not in flat
    assert "merge-request ci runs every test" in flat
    assert "uv run pytest <paths>" in flat
    assert "typical children are `git`, `uv run pytest`, `pytest` and the agent runners." in flat
