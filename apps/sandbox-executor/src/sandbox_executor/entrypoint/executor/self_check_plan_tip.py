from __future__ import annotations

import math
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from sandbox_executor.entrypoint.review_failure_detail import failed_test_ids
from sandbox_executor.entrypoint.test_failure_classify import (
    PYTEST_NO_TESTS_COLLECTED,
    BaseSnapshot,
    RerunResult,
    SessionRun,
    rerun_ids_command,
)

UNCHANGED_EXIT_CODES = (0, PYTEST_NO_TESTS_COLLECTED)
CASE_FAILURE_EXIT_CODE = 1
UNBOUNDED_TIMEOUT = math.inf


def run_output(result: subprocess.CompletedProcess[str]) -> str:
    return "\n".join(part for part in (result.stdout, result.stderr) if part)


def errored_for_the_whole_file(result: RerunResult) -> bool:
    if result.exit_code in UNCHANGED_EXIT_CODES:
        return False
    return result.exit_code != CASE_FAILURE_EXIT_CODE or not result.failing_ids


@dataclass(frozen=True)
class PlanTipComparison:
    worktree: str
    plan_tip: str
    session: SessionRun
    deadline: float
    clock: Callable[[], float] = field(default=time.monotonic)

    def budgeted_session(
        self, argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> subprocess.CompletedProcess[str]:
        remaining_seconds = self.deadline - self.clock()
        if remaining_seconds <= 0:
            raise subprocess.TimeoutExpired(argv, 0.0)
        return self.session(argv, cwd, min(timeout, remaining_seconds), env)

    def still_failing_on_head(self, failing_ids: tuple[str, ...], env: Mapping[str, str]) -> tuple[str, ...]:
        try:
            result = self.budgeted_session(rerun_ids_command(failing_ids), self.worktree, UNBOUNDED_TIMEOUT, env)
        except subprocess.TimeoutExpired:
            # why: a rerun stopped by the budget proves nothing, so every case stays listed.
            return failing_ids
        if result.returncode in UNCHANGED_EXIT_CODES:
            return ()
        reported_again = set(failed_test_ids(run_output(result)))
        return tuple(case for case in failing_ids if case in reported_again) or failing_ids

    def changed_against_plan_tip(self, original_ids: tuple[str, ...]) -> tuple[str, ...]:
        if not original_ids:
            return ()
        result = BaseSnapshot(self.worktree, self.plan_tip, self.budgeted_session)(original_ids)
        if not result.ran:
            return original_ids
        if errored_for_the_whole_file(result):
            return ()
        already_failing = set(result.failing_ids)
        return tuple(case for case in original_ids if case not in already_failing)
