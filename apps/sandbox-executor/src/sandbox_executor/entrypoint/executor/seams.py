import functools
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from typing import Any

from sandbox_executor.agent_runner import get_runner as get_runner
from sandbox_executor.agent_runner import get_workspace_dir as get_workspace_dir
from sandbox_executor.configuration_read_retry import run_read_with_configuration_retry
from sandbox_executor.entrypoint.agent_output_block import prepare_agent_output_block as prepare_agent_output_block
from sandbox_executor.entrypoint.changed_markdown import markdown_to_format as markdown_to_format
from sandbox_executor.entrypoint.execution_args import ExecutionArgs as ExecutionArgs
from sandbox_executor.entrypoint.execution_workspace import validate_mounted_workspace as validate_mounted_workspace
from sandbox_executor.entrypoint.execution_workspace import workspace_mounted as workspace_mounted
from sandbox_executor.entrypoint.executor_impacted_tests import touch_set_from_plan
from sandbox_executor.entrypoint.executor_targeted_run import (
    TargetedSelectionInputs,
    execute_tests_are_targeted,
    measure_targeted_executor_tests,
)
from sandbox_executor.entrypoint.executor_test_run import (
    TEST_SOURCE_STAGE_3,
)
from sandbox_executor.entrypoint.executor_test_run import (
    FixRunner as FixRunner,
)
from sandbox_executor.entrypoint.executor_test_run import (
    measure_executor_tests as measure_executor_tests,
)
from sandbox_executor.entrypoint.executor_test_run import (
    measurement_fields as measurement_fields,
)
from sandbox_executor.entrypoint.executor_test_run import (
    run_impacted_precheck as run_impacted_precheck,
)
from sandbox_executor.entrypoint.test_failure_loop import measurement_passed as measurement_passed
from sandbox_executor.entrypoint.test_measurement import FULL_TEST_MODE
from sandbox_executor.entrypoint.test_run_entries import run_entry, run_entry_line
from sandbox_executor.execution_notes_format import format_execution_notes as format_execution_notes
from sandbox_executor.formatting import converge_prettier as converge_prettier
from sandbox_executor.ledger import append_action_record as append_action_record
from sandbox_executor.ledger import atomic_ledger_append as atomic_ledger_append
from sandbox_executor.redaction import redact_agent_secrets, redact_command_args
from sandbox_executor.resolver_result import TEST_RUNS_KEY
from sandbox_executor.turns import record_budget_failure as record_budget_failure
from sandbox_executor.turns import run_turn as run_turn
from sandbox_executor.turns import supervise_authoring_turn as supervise_authoring_turn

# why: distinct from 1 so the flow can tell a committed over-budget refusal from a failed run and read its row
OVER_BUDGET_EXIT_CODE = 3


BACKGROUND_PENDING = "background_pending"
DEFERRED_TO_BACKGROUND_ERROR = "full suite deferred to the background test measurement of the review stage"


def _suite_after_precheck(
    repo_dir: str, exec_status: str, touched_paths: Sequence[str] | None, suite: Callable[[], dict[str, Any]]
) -> dict[str, Any]:
    # why: a failed agent run must keep the empty measurement fields, so no targeted pytest runs before that gate
    if exec_status != "success":
        return {}
    precheck_runs: list[dict[str, Any]] = []
    precheck = run_impacted_precheck(repo_dir, touched_paths, precheck_runs=precheck_runs) if touched_paths else None
    if precheck is not None and not measurement_passed(precheck):
        print("The impacted-test pre-check failed; the full suite is skipped.")
        return measurement_fields(precheck)
    fields = suite()
    # why: a pre-check that ran already printed its mode and seconds on its status line, so only a run that
    # why: never finished prints an entry line.
    for entry in precheck_runs:
        print(run_entry_line(entry))
    # why: a pre-check without seconds measured no process, and its summary row keeps the historical key list.
    if precheck is not None and precheck.seconds is not None:
        precheck_runs.append(run_entry("impacted_precheck", precheck.mode, precheck.seconds))
    if precheck_runs:
        fields[TEST_RUNS_KEY] = [*precheck_runs, *fields.get(TEST_RUNS_KEY, [])]
    return fields


def measure_executor_tests_with_precheck(
    repo_dir: str,
    repo: Any,
    exec_status: str,
    *,
    fixer: FixRunner | None = None,
    touched_paths: Sequence[str] | None = None,
) -> dict[str, Any]:
    suite = functools.partial(measure_executor_tests, repo_dir, repo, exec_status, fixer=fixer)
    return _suite_after_precheck(repo_dir, exec_status, touched_paths, suite)


def _deferred_suite_fields() -> dict[str, Any]:
    print("Full suite deferred to the background test measurement of the review stage.")
    return {
        "test_pass_rate": None,
        "test_source": TEST_SOURCE_STAGE_3,
        "test_mode": FULL_TEST_MODE,
        "test_run_error": DEFERRED_TO_BACKGROUND_ERROR,
        "test_measurement": BACKGROUND_PENDING,
    }


def measure_run_tests(run: Any, fixer: FixRunner) -> dict[str, Any]:
    if execute_tests_are_targeted(run.args):
        # why: the changed paths are read against the base the pre-push sync merges, which the intent can name.
        inputs = TargetedSelectionInputs(run.plan_content, run.pre_push.target_base())
        return measure_targeted_executor_tests(run.repo_dir, run.repo, run.exec_status, fixer=fixer, inputs=inputs)
    if getattr(run.args, "background_test_measurement", False) is True:
        touched = touch_set_from_plan(run.plan_content)
        return _suite_after_precheck(run.repo_dir, run.exec_status, touched, _deferred_suite_fields)
    return measure_executor_tests_with_precheck(
        run.repo_dir, run.repo, run.exec_status, fixer=fixer, touched_paths=touch_set_from_plan(run.plan_content)
    )


EXECUTOR_GIT_EMAIL = "executor-agent@holon-agentic-coder.com"
EXECUTOR_GIT_NAME = "Holon Executor Agent"
EXECUTIONS_LEDGER_REL = "holon-knowledge/ledger/executions.jsonl"

_MAX_PRINT_LEN: int = 5000
_MAX_PRINT_ARG_LEN: int = 250
_CLEAN_GIT_ENV_VARS: tuple[str, ...] = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


def _get_clean_git_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    return {k: v for k, v in (os.environ if base_env is None else base_env).items() if k not in _CLEAN_GIT_ENV_VARS}


_FALLBACK_SAFE_DIRECTORIES: set[str] = set()


def _get_local_safe_directories(repo_dir: str) -> list[str]:
    cmd = ["git", "-c", f"safe.directory={repo_dir}", "config", "--local", "--get-all", "safe.directory"]
    res = run_read_with_configuration_retry(
        cmd, lambda: subprocess.run(cmd, cwd=repo_dir, capture_output=True, text=True)
    )
    if res.returncode == 0:
        return [line.strip() for line in res.stdout.splitlines() if line.strip()]
    return []


def _inject_safe_directory_if_needed(cmd_args: list[str], cwd: str | None) -> list[str]:
    has_safe_dir = any(arg == "safe.directory" or arg.startswith("safe.directory=") for arg in cmd_args)
    if cwd and _is_safe_directory(cwd) and not has_safe_dir and len(cmd_args) > 1:
        return [cmd_args[0], "-c", f"safe.directory={cwd}", *cmd_args[1:]]
    return cmd_args


def run_cmd(
    args: list[str],
    cwd: str | None = None,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    redacted_args = redact_command_args(args)
    print_args = [arg[:_MAX_PRINT_ARG_LEN] + "..." if len(arg) > _MAX_PRINT_ARG_LEN else arg for arg in redacted_args]
    cmd_str = " ".join(print_args)
    if len(cmd_str) > _MAX_PRINT_LEN:
        cmd_str = cmd_str[: _MAX_PRINT_LEN - 3] + "..."
    print(f"Running: {cmd_str}")

    is_git = bool(args) and args[0] == "git"
    cmd_env = _get_clean_git_env(env) if is_git else env

    def run_once() -> subprocess.CompletedProcess[str]:
        # why: this lookup reads the same configuration file, so it belongs to the attempt and is made again with it
        cmd_args = _inject_safe_directory_if_needed(list(args), cwd) if is_git else list(args)
        return subprocess.run(cmd_args, cwd=cwd, capture_output=True, text=True, env=cmd_env)

    result = run_read_with_configuration_retry(args, run_once)
    if result.returncode != 0 and check:
        print(f"Command failed with code {result.returncode}", file=sys.stderr)
        print(f"Command args: {cmd_str}", file=sys.stderr)
        full_out = redact_agent_secrets(result.stdout)
        full_err = redact_agent_secrets(result.stderr)
        print(f"Stdout:\n{_clip_for_print(full_out)}", file=sys.stderr)
        print(f"Stderr:\n{_clip_for_print(full_err)}", file=sys.stderr)
        raise subprocess.CalledProcessError(result.returncode, redacted_args, output=full_out, stderr=full_err)
    return result


def _is_safe_directory(cwd: str) -> bool:
    norm_cwd = os.path.realpath(cwd)
    if norm_cwd in _FALLBACK_SAFE_DIRECTORIES:
        return True
    return any(sd == "*" or os.path.realpath(sd) == norm_cwd for sd in _get_local_safe_directories(cwd))


def _clip_for_print(text: str) -> str:
    if len(text) <= _MAX_PRINT_LEN:
        return text
    half_print = _MAX_PRINT_LEN // 2
    return text[:half_print] + "\n... (truncated) ...\n" + text[-half_print:]
