from __future__ import annotations

import shlex
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from sandbox_executor.entrypoint.review_failure_detail import failed_test_ids, with_short_summary
from sandbox_executor.entrypoint.review_verification import missing_tool_result
from sandbox_executor.entrypoint.targeted_test_mode import (
    NO_TARGETED_TESTS_REASON,
    PYTEST_NO_TESTS_COLLECTED_EXIT,
    TEST_MODE_FULL,
    TEST_MODE_TARGETED,
    select_targeted_tests,
    targeted_impacted_command,
)
from sandbox_executor.entrypoint.test_failure_classify import rerun_result
from sandbox_executor.entrypoint.test_measurement import checkout_identity, record_finished_run
from sandbox_executor.entrypoint.uv_lock import LockfileMismatchError, check_lockfile, frozen_env
from sandbox_executor.git_object_retry import run_completed_with_object_retry
from sandbox_executor.git_retry_state import subprocess_probe
from sandbox_executor.last_test_run import KIND_CONFLICT_RESOLVER, suite_run_kind
from sandbox_executor.redaction import redact_command
from sandbox_executor.resolver_result import bounded_output_tail
from sandbox_executor.test_slots import full_suite_slot

RESOLVED = "resolved"
CANNOT_DECIDE = "cannot_decide"
LINT_FAILED = "lint_failed"
TESTS_FAILED = "tests_failed"
AGENT_FAILED = "agent_failed"
CANNOT_DECIDE_PREFIX = "CANNOT_DECIDE"
MAX_FAILING_TESTS = 20


@dataclass(frozen=True)
class Verdict:
    verdict: str
    reason: str = ""
    lint_exit: int | None = None
    test_exit: int | None = None
    failing_tests: list[str] = field(default_factory=list)
    output_tail: str = ""
    # why: the measured test run is excluded from equality, so two verdicts with the same outcome stay equal.
    test_mode: str = field(default="", compare=False)
    test_seconds: float | None = field(default=None, compare=False)
    failing_tests_omitted: int = 0


def run_cmd(args: list[str], cwd: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    print(f"Running: {redact_command(args)}", file=sys.stderr)
    return run_completed_with_object_retry(args, lambda: _run_once(args, cwd, env), subprocess_probe(cwd, env))


def _run_once(args: list[str], cwd: str, env: dict[str, str] | None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, check=False)
    except OSError as exc:
        return missing_tool_result(args, exc)


def read_decision(decision_file: str) -> str | None:
    try:
        text = Path(decision_file).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text.startswith(CANNOT_DECIDE_PREFIX):
        return None
    return text.removeprefix(CANNOT_DECIDE_PREFIX).lstrip(": ").strip() or "the intents are incompatible"


FULL_VERIFICATION_STEP = (
    "Verify from the repository root: run `uv run task lint`, then the affected tests with `uv run pytest <paths>`, "
    "then the full suite once with `uv run task test`."
)


def targeted_verification_step(repo_dir: str, conflict_paths: Sequence[str]) -> str:
    files = select_targeted_tests(repo_dir, conflict_paths, conflict_paths)
    command = (
        f"`{shlex.join(targeted_impacted_command(files))}`"
        if files
        else "`uv run pytest <paths>` for any test file you edit (no targeted test was found for the conflicted files)"
    )
    return (
        "Verify from the repository root: run `uv run task lint`, then only the targeted tests (the conflicted test "
        f"files, any test file you edit and the tests that import the conflicted modules) with {command}. The full "
        "suite is not run here: merge-request CI runs every test before the merge."
    )


def _resolution_paths(repo_dir: str, conflict_paths: Sequence[str]) -> list[str]:
    # why: the agent may repair test files outside the conflict list; those edits are unstaged in the merge.
    edited = run_cmd(["git", "-c", f"safe.directory={repo_dir}", "diff", "--name-only"], cwd=repo_dir)
    listed = edited.stdout.splitlines() if edited.returncode == 0 and isinstance(edited.stdout, str) else []
    return sorted({*conflict_paths, *(line.strip() for line in listed if line.strip())})


def _failed_tests_verdict(reason: str, test: subprocess.CompletedProcess[str]) -> Verdict:
    output = "\n".join(part for part in (test.stderr, test.stdout) if part)
    failing_ids = failed_test_ids(output)
    return Verdict(
        TESTS_FAILED,
        reason=reason,
        lint_exit=0,
        test_exit=test.returncode,
        failing_tests=failing_ids[:MAX_FAILING_TESTS],
        output_tail=bounded_output_tail(output),
        failing_tests_omitted=max(0, len(failing_ids) - MAX_FAILING_TESTS),
    )


@suite_run_kind(KIND_CONFLICT_RESOLVER)
def _timed_tests(
    args: list[str], repo_dir: str, selected_tests: Sequence[str] | None = None
) -> tuple[subprocess.CompletedProcess[str], float]:
    test_env = with_short_summary(frozen_env(cwd=repo_dir))
    started = time.monotonic()
    test = run_cmd(args, cwd=repo_dir, env=test_env)
    seconds = round(time.monotonic() - started, 3)
    if selected_tests is None or test.returncode != PYTEST_NO_TESTS_COLLECTED_EXIT:
        run = rerun_result(test, seconds, repo_dir, None)
        record_finished_run(checkout_identity(repo_dir), run.passed, run.output, selected_tests)
    return test, seconds


def _targeted_verdict(repo_dir: str, conflict_paths: Sequence[str]) -> Verdict:
    paths = _resolution_paths(repo_dir, conflict_paths)
    files = select_targeted_tests(repo_dir, paths, paths)
    # why: an empty selection starts no test and is never widened; merge-request CI stays the full-suite gate.
    not_measured = Verdict(RESOLVED, reason=f"lint passed; {NO_TARGETED_TESTS_REASON}", lint_exit=0)
    if not files:
        return not_measured
    # why: the full-suite slot serialises full-suite runs only, so the targeted run takes none.
    test, seconds = _timed_tests(list(targeted_impacted_command(files)), repo_dir, files)
    verdict = Verdict(RESOLVED, reason="lint and targeted tests passed", lint_exit=0, test_exit=0)
    if test.returncode == PYTEST_NO_TESTS_COLLECTED_EXIT:
        verdict = not_measured
    elif test.returncode != 0:
        verdict = _failed_tests_verdict("targeted tests failed", test)
    return replace(verdict, test_mode=TEST_MODE_TARGETED, test_seconds=seconds)


# why: never trust what the agent says it ran; lint runs first so a broken resolution never pays for the suite
def verify_resolution(repo_dir: str, decision_file: str, targeted_paths: Sequence[str] | None = None) -> Verdict:
    reason = read_decision(decision_file)
    if reason is not None:
        return Verdict(CANNOT_DECIDE, reason=bounded_output_tail(reason))
    try:
        lock_problem = check_lockfile(repo_dir)
    except LockfileMismatchError as exc:
        lock_problem = str(exc)
    if lock_problem:
        return Verdict(LINT_FAILED, reason="uv.lock check failed", output_tail=bounded_output_tail(lock_problem))
    lint = run_cmd(["uv", "run", "task", "lint"], cwd=repo_dir, env=frozen_env(cwd=repo_dir))
    if lint.returncode != 0:
        tail = bounded_output_tail("\n".join(part for part in (lint.stderr, lint.stdout) if part))
        return Verdict(LINT_FAILED, reason="uv run task lint failed", lint_exit=lint.returncode, output_tail=tail)
    if targeted_paths is not None:
        return _targeted_verdict(repo_dir, targeted_paths)
    with full_suite_slot(repo_dir):
        test, seconds = _timed_tests(["uv", "run", "task", "test"], repo_dir)
    verdict = Verdict(RESOLVED, reason="lint and tests passed", lint_exit=0, test_exit=0)
    if test.returncode != 0:
        verdict = _failed_tests_verdict("uv run task test failed", test)
    return replace(verdict, test_mode=TEST_MODE_FULL, test_seconds=seconds)
