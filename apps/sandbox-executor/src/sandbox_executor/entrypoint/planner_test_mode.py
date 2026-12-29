from __future__ import annotations

from collections.abc import Sequence

from sandbox_executor.entrypoint.targeted_test_mode import apply_test_mode_rule

TARGETED_EXECUTE_TESTS_FLAG = "--targeted-execute-tests"
FULL_PLANNER_TEST_RULE = (
    "Otherwise plan the affected tests first with `uv run pytest <paths>`, then the full suite once with "
    "`uv run task test`."
)
TARGETED_PLANNER_TEST_RULE = (
    "Otherwise plan only the affected tests with `uv run pytest <paths>` and write no complete-suite step: "
    "merge-request CI runs every test before merge."
)


def split_targeted_tests_flag(argv: Sequence[str]) -> tuple[list[str], bool]:
    targeted = TARGETED_EXECUTE_TESTS_FLAG in argv
    return [arg for arg in argv if arg != TARGETED_EXECUTE_TESTS_FLAG], targeted


def apply_planner_test_mode(template: str, *, targeted_tests: bool) -> str:
    rule = TARGETED_PLANNER_TEST_RULE if targeted_tests else FULL_PLANNER_TEST_RULE
    return apply_test_mode_rule(template, "{test_run_rule}", rule, targeted_tests=targeted_tests)
