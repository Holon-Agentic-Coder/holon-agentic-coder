from __future__ import annotations

from collections.abc import Sequence

from sandbox_executor.entrypoint.targeted_test_mode import replace_full_suite_steps

TARGETED_EXECUTE_TESTS_FLAG = "--targeted-execute-tests"
TARGETED_PLANNER_TEST_RULE = (
    "Otherwise plan only the affected tests with `uv run pytest <paths>` and write no complete-suite step: "
    "merge-request CI runs every test before merge."
)


def split_targeted_tests_flag(argv: Sequence[str]) -> tuple[list[str], bool]:
    targeted = TARGETED_EXECUTE_TESTS_FLAG in argv
    return [arg for arg in argv if arg != TARGETED_EXECUTE_TESTS_FLAG], targeted


def apply_planner_test_mode(template: str, *, targeted_tests: bool) -> str:
    if not targeted_tests:
        return template
    return replace_full_suite_steps(template, TARGETED_PLANNER_TEST_RULE)
