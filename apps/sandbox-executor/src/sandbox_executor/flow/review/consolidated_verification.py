from __future__ import annotations

import logging
import os
import re
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath
from typing import Any

from sandbox_executor.flow.review.head_test_evidence import TestMeasurement, _record_tree_run
from sandbox_executor.flow.test_evidence import _TEST_MODES
from sandbox_executor.git import run_git
from sandbox_executor.redaction import redact_command
from sandbox_executor.resolver_result import bounded_output_tail
from sandbox_executor.test_slots import full_suite_slot

logger = logging.getLogger(__name__)

_LINT_COMMAND = ("uv", "run", "task", "lint")
_TEST_COMMAND = ("uv", "run", "task", "test")
_TARGETED_STEP = "targeted tests"
_NOT_MEASURED_REASON = "tests not measured"
_UNTESTED_CODE_FIX_REASON = "no test was selected for a fix that changes code, so tests were not measured"
_UNREADABLE_FIX_REASON = "the files of the fix could not be read, so tests were not measured"
_FIX_FILES_DIFF = ["diff", "--name-only", "-z", "--no-renames", "HEAD^", "HEAD"]
_CONFIGURATION_DIRECTORY = "holon-config"
_DOCUMENTATION_DIRECTORY = "docs"
_TEMPLATE_SUFFIX = ".template"
_README_STEM = "readme"
_MARKDOWN_SUFFIXES = frozenset({".md", ".markdown"})
_README_SUFFIXES = _MARKDOWN_SUFFIXES | {"", ".rst", ".txt"}
_CODE_LIKE_SUFFIXES = frozenset(
    {".py", ".pyi", ".ipynb", ".yaml", ".yml", ".json", ".jsonc", ".jsonl", ".toml", ".ini", ".cfg", ".conf", ".env"}
    | {".j2", ".jinja", ".jinja2", ".tmpl"}
)
_FULL_MODE = _TEST_MODES[1]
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
    # why: the measured test run is excluded from equality, so two verdicts with the same outcome stay equal.
    test_mode: str = field(default="", compare=False)
    test_seconds: float | None = field(default=None, compare=False)

    def reported_test_run(self) -> dict[str, Any]:
        if not self.test_mode:
            return {}
        reported: dict[str, Any] = {"test_mode": self.test_mode, "test_seconds": self.test_seconds}
        if not self.tests_measured:
            reported["test_run_error"] = _NOT_MEASURED_REASON
        return reported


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


def _committed_fix_files(tree: str) -> list[str] | None:
    try:
        diff = run_git(_FIX_FILES_DIFF, cwd=tree, check=False)
    except OSError:
        return None
    return [path for path in diff.stdout.split("\0") if path] if diff.returncode == 0 else None


def _is_documentation(path: str) -> bool:
    pure = PurePosixPath(path.replace("\\", "/"))
    suffixes = [suffix.lower() for suffix in pure.suffixes]
    # why: a prompt template and every file of the configuration tree steer the agents, so they count like code.
    if _CONFIGURATION_DIRECTORY in pure.parts or _TEMPLATE_SUFFIX in suffixes:
        return False
    suffix = pure.suffix.lower()
    # why: a dotfile such as .env or .gitignore has no suffix of its own but is configuration.
    if suffix in _CODE_LIKE_SUFFIXES or pure.name.startswith("."):
        return False
    # why: only the root docs/ tree holds documentation of any kind; a nested docs directory may be an application.
    in_documentation_tree = len(pure.parts) > 1 and pure.parts[0] == _DOCUMENTATION_DIRECTORY
    if in_documentation_tree or suffix in _MARKDOWN_SUFFIXES:
        return True
    return pure.stem.lower() == _README_STEM and suffix in _README_SUFFIXES


def _unmeasured_fix_refusal(worktree: str) -> str:
    fix_files = _committed_fix_files(worktree)
    if not fix_files:
        return _UNREADABLE_FIX_REASON
    return "" if all(map(_is_documentation, fix_files)) else _UNTESTED_CODE_FIX_REASON


def _merged_single_verdict(verdicts: Sequence[_ConsolidatedTreeVerdict]) -> _ConsolidatedTreeVerdict:
    last = verdicts[-1]
    measured = any(v.tests_measured for v in verdicts)
    seconds = [v.test_seconds for v in verdicts if v.test_seconds is not None]
    mode = next((v.test_mode for v in reversed(verdicts) if v.test_mode), last.test_mode)
    return _ConsolidatedTreeVerdict(
        True, True, tests_measured=measured, test_mode=mode, test_seconds=sum(seconds) if seconds else None
    )


def _first_failure_message(ctx: Any, fallback: str | None) -> str:
    if ctx.initial_verdict is not None:
        return f"{ctx.initial_verdict.step} failed on the consolidated tree: {ctx.initial_verdict.output_tail}"
    return fallback or "all single-patch tries failed verification"


def _is_full_suite_verdict(verdict: _ConsolidatedTreeVerdict | None) -> bool:
    if verdict is None:
        return False
    return verdict.test_mode == "full" or "task test" in (verdict.step or "")


def _verify_targeted_tree(
    measure: _TreeMeasure, worktree: str, target_branch: str = "main"
) -> _ConsolidatedTreeVerdict:
    if (failed := _failed_lint(worktree)) is not None:
        return failed
    # why: the targeted measurement takes no full-suite slot and never starts the full-suite command.
    measurement = measure(worktree)
    # why: no selected test is not a failure for a fix that changes documentation only; the verdict says it
    # why: measured nothing. Any other fix without a measured test is refused, so it is never pushed as passed.
    verdict = _ConsolidatedTreeVerdict(True, True, tests_measured=measurement.rate is not None)
    if measurement.exit_code != 0 or (measurement.rate is not None and measurement.rate < 1.0):
        detail = measurement.run_error or measurement.output_excerpt or ""
        verdict = _ConsolidatedTreeVerdict(False, False, _TARGETED_STEP, bounded_output_tail(detail))
    elif measurement.rate is None and (refusal := _unmeasured_fix_refusal(worktree)):
        verdict = _ConsolidatedTreeVerdict(False, False, _TARGETED_STEP, refusal, tests_measured=False)
    verdict = replace(verdict, test_mode=measurement.mode, test_seconds=measurement.seconds)
    from sandbox_executor.flow.review.whole_tree_landing import _join_whole_tree_verdict

    return _join_whole_tree_verdict(worktree, verdict, target_branch)


def _verify_consolidated_tree(worktree: str) -> _ConsolidatedTreeVerdict:
    if (failed := _failed_lint(worktree)) is not None:
        return failed
    test_env = _short_summary_env(_frozen_env(worktree))
    with full_suite_slot(worktree):
        started = time.monotonic()
        tests = _runner(_TEST_COMMAND, cwd=worktree, env=test_env)
        seconds = time.monotonic() - started
    _record_tree_run(worktree, tests)
    verdict = (
        _failed_verdict_of(_TEST_COMMAND, tests) if tests.returncode != 0 else _ConsolidatedTreeVerdict(True, True)
    )
    return replace(verdict, test_mode=_FULL_MODE, test_seconds=seconds)
