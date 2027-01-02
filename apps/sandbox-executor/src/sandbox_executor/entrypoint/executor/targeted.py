import shlex
from collections.abc import Mapping

from sandbox_executor.entrypoint.executor_impacted_tests import touch_set_from_plan
from sandbox_executor.entrypoint.targeted_test_mode import (
    plan_named_tests,
    select_targeted_tests,
    targeted_impacted_command,
)
from sandbox_executor.review_scoped_guard import DEFAULT_TARGETED_COMMAND, targeted_turn_env

FULL_VERIFICATION_STEP = (
    "Verify from the repository root: run the affected tests with `uv run pytest <paths>` first, then the full suite "
    "once with `uv run task test`, and ensure all tests pass."
)
TARGETED_VERIFICATION_STEP = (
    "Verify from the repository root: run only the targeted tests (the tests the plan names plus the tests that "
    "import the changed modules) with `uv run pytest <paths>`, and ensure they pass."
)

# why: stated once in targeted guidance so both template and fallback prompts state it without repetition.
_NO_FULL_SUITE_NOTE = "The full suite is not run here: merge-request CI runs every test before the merge."
_ADDED_TEST_FILE_NOTE = (
    "Run a test file that the plan adds in a `uv run pytest <path>` command of its own, not together with the "
    "targeted test command."
)


def targeted_test_guidance(repo_dir: str, plan_content: str) -> str:
    selection = select_targeted_tests(
        repo_dir, touch_set_from_plan(plan_content), plan_named_tests(repo_dir, plan_content)
    )
    if not selection:
        return (
            "\n\nTargeted tests: no targeted tests were found for this plan, so none need to be run unless the plan "
            f"itself adds a test file. {_ADDED_TEST_FILE_NOTE} {_NO_FULL_SUITE_NOTE}"
        )
    listed = "\n".join(f"- {path}" for path in selection)
    return (
        "\n\nTargeted tests for this plan (the tests it names plus the tests that import its changed modules); run "
        f"these:\n{listed}\n\n"
        f"Targeted test command: `{shlex.join(targeted_impacted_command(selection))}`\n\n"
        f"{_ADDED_TEST_FILE_NOTE} {_NO_FULL_SUITE_NOTE}"
    )


def executor_turn_env(
    repo_dir: str,
    plan_content: str,
    *,
    targeted_tests: bool,
    base: Mapping[str, str] | None = None,
    plugin_dir: str | None = None,
) -> dict[str, str] | None:
    if not targeted_tests:
        return None
    selection = select_targeted_tests(
        repo_dir, touch_set_from_plan(plan_content), plan_named_tests(repo_dir, plan_content)
    )
    command = shlex.join(targeted_impacted_command(selection)) if selection else DEFAULT_TARGETED_COMMAND
    return targeted_turn_env(repo_dir, base=base, targeted_command=command, plugin_dir=plugin_dir)
