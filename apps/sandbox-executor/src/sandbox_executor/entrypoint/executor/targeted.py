import shlex

from sandbox_executor.entrypoint.executor_impacted_tests import touch_set_from_plan
from sandbox_executor.entrypoint.targeted_test_mode import (
    plan_named_tests,
    select_targeted_tests,
    targeted_impacted_command,
)

TARGETED_VERIFICATION_STEP = (
    "Verify from the repository root: run only the targeted tests (the tests the plan names plus the tests that "
    "import the changed modules) with `uv run pytest <paths>`, and ensure they pass. Run tests and lint in the "
    "foreground and wait for the result in the same turn; never background a command (`&`, `nohup` or a background "
    "tool option) and end the turn: a backgrounded command cannot report back in the container, and the turn "
    "supervisor stops the agent as stalled."
)

# why: the sentence names no test command, so the prompt has no full-suite instruction even where it explains the rule.
_SKIPPED_PLAN_STEP = (
    "Any step in the plan that asks for the complete test run is skipped: merge-request CI runs every test before "
    "the merge."
)


def targeted_test_guidance(repo_dir: str, plan_content: str) -> str:
    selection = select_targeted_tests(
        repo_dir, touch_set_from_plan(plan_content), plan_named_tests(repo_dir, plan_content)
    )
    if not selection:
        return (
            "\n\nTargeted tests: no targeted tests were found for this plan, so none need to be run unless the plan "
            f"itself adds a test file. {_SKIPPED_PLAN_STEP}"
        )
    listed = "\n".join(f"- {path}" for path in selection)
    return (
        "\n\nTargeted tests for this plan (the tests it names plus the tests that import its changed modules); run "
        f"these and any test file the plan adds:\n{listed}\n\n"
        f"Targeted test command: `{shlex.join(targeted_impacted_command(selection))}`\n\n{_SKIPPED_PLAN_STEP}"
    )
