from __future__ import annotations

import pathlib

import pytest
from sandbox_executor.entrypoint.planner import _split_revise_token
from sandbox_executor.entrypoint.planner_test_mode import (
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


def test_apply_planner_test_mode_removes_full_suite_instructions_in_targeted_mode() -> None:
    assert apply_planner_test_mode(PLANNER_TEMPLATE, targeted_tests=False) == PLANNER_TEMPLATE

    targeted = apply_planner_test_mode(PLANNER_TEMPLATE, targeted_tests=True)
    flat = " ".join(targeted.split()).lower()

    assert TARGETED_PLANNER_TEST_RULE in targeted
    assert "uv run task test" not in flat
    assert "full suite" not in flat
    assert "merge-request ci runs every test" in flat
    assert "uv run pytest <paths>" in flat
    assert "typical children are `git`, `uv run pytest`, `pytest` and the agent runners." in flat


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            "1. Add the flag to src/a.py and then run uv run task test.\n",
            "1. Add the flag to src/a.py. TARGETED\n",
        ),
        (
            "1. Make the review stage never run the full suite when the selection is empty.\n",
            "1. Make the review stage never run the full suite when the selection is empty.\n",
        ),
        ("1. Run `uv run pytest`.\n", "1. TARGETED\n"),
        ("1. Run uv run pytest -q.\n", "1. TARGETED\n"),
        ("1. Run `task test`.\n", "1. TARGETED\n"),
        ("1. Run all tests.\n", "1. TARGETED\n"),
        (
            "1. Update `src/a.py`; then run `task test`.\n",
            "1. Update `src/a.py`. TARGETED\n",
        ),
        (
            "1. Run `uv run pytest apps/sandbox-executor/tests/test_a.py`.\n",
            "1. Run `uv run pytest apps/sandbox-executor/tests/test_a.py`.\n",
        ),
        (
            "1. Run `uv run pytest -m 'not integration_test' tests/test_a.py`.\n",
            "1. Run `uv run pytest -m 'not integration_test' tests/test_a.py`.\n",
        ),
        (
            "1. Edit `src/a.py`. Run all tests. Commit the result.\n",
            "1. Edit `src/a.py`. TARGETED Commit the result.\n",
        ),
    ],
)
def test_surgical_full_suite_rewrite_handles_all_counterexamples(source: str, expected: str) -> None:
    from sandbox_executor.entrypoint.targeted_test_mode import replace_full_suite_steps

    assert replace_full_suite_steps(source, "TARGETED") == expected
