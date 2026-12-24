from __future__ import annotations

import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from sandbox_executor.entrypoint.targeted_test_mode import TEST_MODE_TARGETED
from sandbox_executor.entrypoint.test_failure_classify import SessionRun
from sandbox_executor.entrypoint.test_run_entries import run_entry
from sandbox_executor.resolver_result import RESOLVER_TEST_RUN_KEYS, TEST_RUNS_KEY

SELF_CHECK_BASE_TEST_SOURCE = "self_check_base_test"


@dataclass(frozen=True)
class TimedBaseTestSession:
    session: SessionRun
    clock: Callable[[], float]
    runs: list[dict[str, Any]] = field(default_factory=list)

    def __call__(
        self, argv: list[str], cwd: str, timeout: float, env: Mapping[str, str]
    ) -> subprocess.CompletedProcess[str]:
        started = self.clock()
        stopped_by_timeout: subprocess.TimeoutExpired | None = None
        try:
            result = self.session(argv, cwd, timeout, env)
        except subprocess.TimeoutExpired as timeout_expired:
            # why: a timed-out process ran until stopped; an OSError means none started, so it records nothing.
            stopped_by_timeout = timeout_expired
        self.runs.append(run_entry(SELF_CHECK_BASE_TEST_SOURCE, TEST_MODE_TARGETED, self.clock() - started))
        if stopped_by_timeout is not None:
            raise stopped_by_timeout
        return result


def measured_and_self_check_fields(measured: Mapping[str, Any], self_check: Mapping[str, Any]) -> dict[str, Any]:
    self_check_own = {key: value for key, value in self_check.items() if key not in RESOLVER_TEST_RUN_KEYS}
    fields = {**measured, **self_check_own}
    test_runs = [*measured.get(TEST_RUNS_KEY, []), *self_check.get(TEST_RUNS_KEY, [])]
    if test_runs:
        fields[TEST_RUNS_KEY] = test_runs
    return fields
