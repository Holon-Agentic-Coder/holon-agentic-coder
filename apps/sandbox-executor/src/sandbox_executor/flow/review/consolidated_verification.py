from __future__ import annotations

import logging
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from sandbox_executor.flow.review.head_test_evidence import TestMeasurement
from sandbox_executor.redaction import redact_command
from sandbox_executor.resolver_result import bounded_output_tail
from sandbox_executor.test_slots import full_suite_slot

logger = logging.getLogger(__name__)

_LINT_COMMAND = ("uv", "run", "task", "lint")
_TEST_COMMAND = ("uv", "run", "task", "test")
_TARGETED_STEP = "targeted tests"
_LOCK_FILE = "uv.lock"
_FROZEN_ENV_NAME = "UV_FROZEN"
_ADDOPTS_ENV_NAME = "PYTEST_ADDOPTS"
_FAILURE_REPORTING_ADDOPTS = "-rfE"
_MISSING_TOOL_EXIT_CODE = 127
_MISSING_TOOL_MARKER = "was not found on PATH"
_MISSING_UV_HINT = "; it ships in the holon-base image (UV_VERSION): rebuild the agent image or install uv"

# why: the entrypoint helpers frozen_env and with_short_summary are reproduced here because importing
# why: sandbox_executor.entrypoint would grow the flow -> entrypoint import-cycle edge past its frozen baseline.
_TreeRunner = Callable[..., "subprocess.CompletedProcess[str]"]


@dataclass(frozen=True)
class _ConsolidatedTreeVerdict:
    lint_passed: bool
    tests_passed: bool
    step: str = ""
    output_tail: str = ""
    tests_measured: bool = True


_TreeVerifier = Callable[[str], _ConsolidatedTreeVerdict]
_TreeMeasure = Callable[[str], TestMeasurement]


def _frozen_env(cwd: str) -> dict[str, str]:
    env = dict(os.environ)
    if os.path.exists(os.path.join(cwd, _LOCK_FILE)):
        env[_FROZEN_ENV_NAME] = "1"
    return env


def _reports_failures_and_errors(flags: str) -> bool:
    return "A" in flags or {"f", "E"} <= set(flags) or {"a", "E"} <= set(flags)


def _short_summary_env(env: Mapping[str, str]) -> dict[str, str]:
    addopts = env.get(_ADDOPTS_ENV_NAME, "")
    for match in re.finditer(r"(?:^|\s)-r([A-Za-z]*)", addopts):
        if _reports_failures_and_errors(match.group(1)):
            return dict(env)
    return {**env, _ADDOPTS_ENV_NAME: f"{addopts} {_FAILURE_REPORTING_ADDOPTS}".strip()}


def _missing_tool_detail(tool: str, exc: OSError) -> str:
    if not (isinstance(exc, FileNotFoundError) and exc.filename in (None, tool)):
        return f"required tool '{tool}' could not be started ({type(exc).__name__}: {exc})"
    hint = _MISSING_UV_HINT if tool in ("uv", "uvx") else ""
    return f"required tool '{tool}' {_MISSING_TOOL_MARKER}{hint}"


def _missing_tool_result(args: Sequence[str], exc: OSError) -> subprocess.CompletedProcess[str]:
    tool = args[0] if args else "<empty command>"
    detail = _missing_tool_detail(tool, exc)
    return subprocess.CompletedProcess(list(args), _MISSING_TOOL_EXIT_CODE, stdout="", stderr=detail)


def _run_in_tree(args: Sequence[str], cwd: str, env: Mapping[str, str]) -> subprocess.CompletedProcess[str]:
    logger.info("Running: %s", redact_command(list(args)))
    try:
        return subprocess.run(list(args), cwd=cwd, env=dict(env), capture_output=True, text=True, check=False)
    except OSError as exc:
        return _missing_tool_result(args, exc)


def _failed_verdict_of(command: Sequence[str], result: subprocess.CompletedProcess[str]) -> _ConsolidatedTreeVerdict:
    output = "\n".join(part for part in (result.stderr, result.stdout) if part)
    return _ConsolidatedTreeVerdict(False, False, " ".join(command), bounded_output_tail(output))


_runner: _TreeRunner = _run_in_tree


def _failed_lint(worktree: str) -> _ConsolidatedTreeVerdict | None:
    lint = _runner(_LINT_COMMAND, cwd=worktree, env=_frozen_env(worktree))
    return _failed_verdict_of(_LINT_COMMAND, lint) if lint.returncode != 0 else None


def _verify_targeted_tree(measure: _TreeMeasure, worktree: str) -> _ConsolidatedTreeVerdict:
    if (failed := _failed_lint(worktree)) is not None:
        return failed
    # why: the targeted measurement takes no full-suite slot and never starts the full-suite command.
    measurement = measure(worktree)
    if measurement.exit_code != 0 or (measurement.rate is not None and measurement.rate < 1.0):
        detail = measurement.run_error or measurement.output_excerpt or ""
        return _ConsolidatedTreeVerdict(False, False, _TARGETED_STEP, bounded_output_tail(detail))
    # why: no selected test is not a failure, so the fixes still consolidate; the verdict says it measured nothing.
    return _ConsolidatedTreeVerdict(True, True, tests_measured=measurement.rate is not None)


def _verify_consolidated_tree(worktree: str) -> _ConsolidatedTreeVerdict:
    if (failed := _failed_lint(worktree)) is not None:
        return failed
    with full_suite_slot(worktree):
        tests = _runner(_TEST_COMMAND, cwd=worktree, env=_short_summary_env(_frozen_env(worktree)))
    if tests.returncode != 0:
        return _failed_verdict_of(_TEST_COMMAND, tests)
    return _ConsolidatedTreeVerdict(True, True)
