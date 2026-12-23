from __future__ import annotations

import shlex
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from sandbox_executor.entrypoint.review_failure_detail import failed_test_ids, with_short_summary
from sandbox_executor.entrypoint.review_verification import missing_tool_result
from sandbox_executor.entrypoint.targeted_test_mode import (
    FOREGROUND_VERIFICATION_RULE,
    NO_TARGETED_TESTS_REASON,
    PYTEST_NO_TESTS_COLLECTED_EXIT,
    select_targeted_tests,
    targeted_impacted_command,
)
from sandbox_executor.entrypoint.uv_lock import LockfileMismatchError, check_lockfile, frozen_env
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


def run_cmd(args: list[str], cwd: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    print(f"Running: {redact_command(args)}", file=sys.stderr)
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


def targeted_verification_step(repo_dir: str, conflict_paths: Sequence[str]) -> str:
    files = select_targeted_tests(repo_dir, conflict_paths, conflict_paths)
    command = (
        f"`{shlex.join(targeted_impacted_command(files))}`"
        if files
        else "`uv run pytest <paths>` for any test file you edit (no targeted test was found for the conflicted files)"
    )
    return (
        "Verify from the repository root: run `uv run task lint`, then only the targeted tests (the conflicted test "
        f"files, any test file you edit and the tests that import the conflicted modules) with {command}. The "
        "complete test run is skipped here: merge-request CI runs every test before the merge. "
        f"{FOREGROUND_VERIFICATION_RULE}"
    )


def _resolution_paths(repo_dir: str, conflict_paths: Sequence[str]) -> list[str]:
    # why: the agent may repair test files outside the conflict list; those edits are unstaged in the merge.
    edited = run_cmd(["git", "-c", f"safe.directory={repo_dir}", "diff", "--name-only"], cwd=repo_dir)
    listed = edited.stdout.splitlines() if edited.returncode == 0 and isinstance(edited.stdout, str) else []
    return sorted({*conflict_paths, *(line.strip() for line in listed if line.strip())})


def _failed_tests_verdict(reason: str, test: subprocess.CompletedProcess[str]) -> Verdict:
    output = "\n".join(part for part in (test.stderr, test.stdout) if part)
    return Verdict(
        TESTS_FAILED,
        reason=reason,
        lint_exit=0,
        test_exit=test.returncode,
        failing_tests=failed_test_ids(output)[:MAX_FAILING_TESTS],
        output_tail=bounded_output_tail(output),
    )


def _targeted_verdict(repo_dir: str, conflict_paths: Sequence[str]) -> Verdict:
    paths = _resolution_paths(repo_dir, conflict_paths)
    files = select_targeted_tests(repo_dir, paths, paths)
    # why: an empty selection starts no test and is never widened; merge-request CI stays the full-suite gate.
    not_measured = Verdict(RESOLVED, reason=f"lint passed; {NO_TARGETED_TESTS_REASON}", lint_exit=0)
    if not files:
        return not_measured
    # why: the full-suite slot serialises full-suite runs only, so the targeted run takes none.
    test = run_cmd(
        list(targeted_impacted_command(files)), cwd=repo_dir, env=with_short_summary(frozen_env(cwd=repo_dir))
    )
    if test.returncode == PYTEST_NO_TESTS_COLLECTED_EXIT:
        return not_measured
    if test.returncode != 0:
        return _failed_tests_verdict("targeted tests failed", test)
    return Verdict(RESOLVED, reason="lint and targeted tests passed", lint_exit=0, test_exit=0)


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
        test = run_cmd(["uv", "run", "task", "test"], cwd=repo_dir, env=with_short_summary(frozen_env(cwd=repo_dir)))
    if test.returncode != 0:
        return _failed_tests_verdict("uv run task test failed", test)
    return Verdict(RESOLVED, reason="lint and tests passed", lint_exit=0, test_exit=0)
