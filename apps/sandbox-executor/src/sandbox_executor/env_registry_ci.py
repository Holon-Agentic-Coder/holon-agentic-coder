from __future__ import annotations

from sandbox_executor.env_registry_model import Area, EnvironmentVariable

CI_ENVIRONMENT_VARIABLES: tuple[EnvironmentVariable, ...] = (
    EnvironmentVariable(
        name="HOLON_ALLOW_MODULE_BUDGET_CHANGE",
        area=Area.CI_ONLY,
        purpose=(
            "Lets `scripts/check_module_budgets.py` accept a change to the frozen module budgets. CI sets it from a "
            "pull-request label; the flow sets it for a role container only when the intent quotes the maintainer."
        ),
        value_type="`1`",
        default="unset",
        when_unset="any change to the budget configuration fails the check",
        when_invalid="any value other than `1` does not authorise",
        read_side="ci and container",
        since="`holon-config/hygiene/module_budgets.json`",
        internal=True,
    ),
    EnvironmentVariable(
        name="HOLON_LEDGER_BOT_TOKEN",
        area=Area.CI_ONLY,
        purpose=(
            "Repository secret a maintainer creates to enable `promote-ledger.yml`: the token that pushes a "
            "`holon-ledger-promote/` branch with the promoted ledger rows and opens the promotion pull request into "
            "`main`. Never set outside CI."
        ),
        value_type=(
            "string (credential): a token with `Contents: Read and write` and `Pull requests: Read and write` on this "
            "repository"
        ),
        default="unset",
        when_unset="the workflow logs why and skips promotion; the run stays green",
        when_invalid="the checkout, branch push or pull request creation is rejected and the run fails",
        read_side="ci",
        since="`.github/workflows/README.md`",
        forwarding="not forwarded",
        secret=True,
        internal=True,
    ),
    EnvironmentVariable(
        name="HOLON_PYTEST_RANDOM_SEED",
        area=Area.CI_ONLY,
        purpose=(
            "Deterministic seed used by `pytest_collection_modifyitems` to shuffle unit test collection order "
            "during scheduled serial runs."
        ),
        value_type="integer or non-empty string",
        default="unset",
        when_unset="collection order is left unchanged",
        when_invalid="blank or whitespace-only values leave collection order unchanged",
        read_side="ci",
        since="`.github/workflows/test-unit.yml`",
        forwarding="not forwarded",
        secret=False,
        internal=True,
    ),
    EnvironmentVariable(
        name="HOLON_SURVIVAL_CHILD_JUNIT",
        area=Area.CI_ONLY,
        purpose=(
            "Path where the workspace-survival stress child pytest run writes its JUnit XML report for shard roll-up "
            "verification."
        ),
        value_type="file path",
        default="unset",
        when_unset="the child suite runs without `--junitxml`",
        when_invalid="blank or whitespace-only values omit `--junitxml`",
        read_side="ci",
        since="`.github/workflows/test-stress.yml`",
        forwarding="not forwarded",
        secret=False,
        internal=True,
    ),
    EnvironmentVariable(
        name="HOLON_SURVIVAL_SHARD_FILES",
        area=Area.CI_ONLY,
        purpose=(
            "Path to a newline-delimited list of test files restricting the workspace-survival stress child run to "
            "one CI shard."
        ),
        value_type="file path",
        default="unset",
        when_unset="the child suite runs the full `apps/sandbox-executor/tests` tree",
        when_invalid="an empty or unreadable file fails the stress test",
        read_side="ci",
        since="`.github/workflows/test-stress.yml`",
        forwarding="not forwarded",
        secret=False,
        internal=True,
    ),
)
