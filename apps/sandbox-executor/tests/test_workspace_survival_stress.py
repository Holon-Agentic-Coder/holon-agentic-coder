import os
import shutil
import subprocess

import pytest

from tests.hermetic_fixtures import (
    CHILD_SUITE_SENTINEL,
    REPO_ROOT,
    UNIT_MARKER_EXPRESSION,
    UV,
)
from tests.stress_support import (
    child_context,
    child_env,
    child_suite_command,
    load_survival_shard_targets,
    run_child,
    survival_child_junit_path,
    survival_violations,
)

CHILD_RECURSION_SENTINEL_VAR = "HOLON_STRESS_CHILD"
# why: the timeout is long because a child run executes the full non-integration suite
CHILD_TIMEOUT_SECONDS = 1800


@pytest.fixture
def require_workspace_survival_prereqs() -> None:
    if os.environ.get(CHILD_RECURSION_SENTINEL_VAR) == "1" or os.environ.get(CHILD_SUITE_SENTINEL) == "1":
        pytest.skip("running inside the stress suite's own child run")

    # why: uv and git are hard requirements; their absence is a skip here that the CI job post-run assertion fails
    if not shutil.which(UV):
        pytest.skip(f"{UV} is not available; this suite runs only under '{UV} run pytest'.")

    if not shutil.which("git"):
        pytest.skip("git is not available; the reproduction needs a clone.")


# why: the workspace-deletion incident only shows when the suite runs from the live executor workspace path
# why: kept out of the unit matrix by marker, because it clones the repository and re-runs the suite
@pytest.mark.stress
def test_suite_run_from_live_executor_workspace_preserves_workspace_and_history(
    require_workspace_survival_prereqs: None,
) -> None:
    # why: its own HOME, workspace, TMPDIR and --basetemp let it run concurrently with the hermetic canary guard
    with child_context("survival") as context:
        # why: ALLOWED_PARENTS deliberately covers the clone under this HOME, as it did in the original deletion
        workspace = context.workspace

        clone = subprocess.run(
            ["git", "clone", "--quiet", "--no-hardlinks", "--local", REPO_ROOT, workspace],
            capture_output=True,
            text=True,
            timeout=600,
        )
        assert clone.returncode == 0, f"Failed to clone the repository into the simulated workspace:\n{clone.stderr}"

        head_before = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=workspace, capture_output=True, text=True, timeout=60, check=False
        )
        assert head_before.returncode == 0, f"Clone has no HEAD: {head_before.stderr}"
        head_sha = head_before.stdout.strip()

        canary = os.path.join(workspace, "canary-executor-workspace.txt")
        canary_content = "canary-must-survive-suite-run"
        with open(canary, "w") as f:
            f.write(canary_content)

        shard_targets = load_survival_shard_targets()
        child_junit = survival_child_junit_path()
        extra_args = (f"--junitxml={child_junit}",) if child_junit else ()
        cmd = child_suite_command(context, *extra_args, targets=shard_targets)
        res = run_child(
            cmd,
            label=context.label,
            cwd=workspace,
            env=child_env(context, CHILD_RECURSION_SENTINEL_VAR),
            timeout=CHILD_TIMEOUT_SECONDS,
        ).completed

        # why: survival is asserted before the return code, because the disappearance is the incident
        assert survival_violations(workspace, canary, canary_content, head_sha) == [], (
            f"Command: {' '.join(cmd)}\nStdout:\n{res.stdout}\nStderr:\n{res.stderr}"
        )
        assert res.returncode == 0, (
            f"The suite did not pass when run from a live executor workspace "
            f"(selection: -m '{UNIT_MARKER_EXPRESSION}').\n"
            f"Command: {' '.join(cmd)}\nStdout:\n{res.stdout}\nStderr:\n{res.stderr}"
        )
