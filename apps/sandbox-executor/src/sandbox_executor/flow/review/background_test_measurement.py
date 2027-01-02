from __future__ import annotations

import dataclasses
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.github.stage5_test_failure import _MAX_RECORDED_IDS, _failed_test_ids_from_output
from sandbox_executor.flow.review.background_code_state import same_code_state
from sandbox_executor.flow.review.background_measurement_record import BackgroundResult, measurement_output
from sandbox_executor.flow.review.background_suite_process import (
    CHECKOUT_DIR_PREFIX,
    CHECKOUT_NAME,
    GroupKiller,
    Session,
    StartTimeReader,
    SuiteProcess,
    process_start_time,
    remove_checkout,
    suite_record_path,
)
from sandbox_executor.git import run_git
from sandbox_executor.last_test_run import KIND_BACKGROUND, SuiteRun, record_suite_run
from sandbox_executor.test_slots import SlotSettings

logger = logging.getLogger(__name__)

_KILL_GRACE_SECONDS = 10.0
_RESULT_GRACE_SECONDS = 10.0
_UNMEASURED_EXIT_CODE = 1
_NO_MEASUREMENT_REASON = "the background suite run ended without a measurement"
_NO_RECORD_REASON = "the background suite record could not be written"


def suite_wait_bound(timeout_seconds: float) -> float:
    # why: the suite may first wait for a host full-suite slot, and its own timeout starts only once it holds one.
    return timeout_seconds + SlotSettings.from_environment().wait_seconds + _KILL_GRACE_SECONDS


def _left_out_count(result: BackgroundResult) -> int:
    named, measurement = len(result.failing_ids), result.measurement
    if full_output := getattr(measurement, "full_output", ""):
        return max(0, len(_failed_test_ids_from_output(full_output)) - named)
    # why: a stored result keeps the capped ids and the counts only, and a test that fails and errors counts twice.
    if result.blocks or named < _MAX_RECORDED_IDS:
        return 0
    return max(0, measurement.failed + measurement.errored - named)


@dataclass(frozen=True)
class BackgroundSuite:
    measure: Callable[..., Any]
    runner_type: Callable[[Session], Any]
    measurement_type: Callable[..., Any]
    wait_seconds: float
    session: Session
    recorded_failures: Callable[[str], tuple[tuple[str, ...], Any]]
    kill_group: GroupKiller = os.killpg
    clock: Callable[[], float] = time.monotonic
    read_start_time: StartTimeReader = process_start_time

    def unmeasured(self, reason: str) -> Any:
        logger.warning("The background test measurement did not complete: %s", reason)
        return self.measurement_type(None, None, None, None, _UNMEASURED_EXIT_CODE, reason, "")

    def recorded(self, row: dict[str, Any]) -> Any:
        return self.measurement_type(
            row.get("test_pass_rate"),
            row.get("tests_passed"),
            row.get("tests_failed"),
            row.get("tests_errored"),
            row.get("test_exit_code", 0),
            row.get("test_run_error"),
            "\n".join(f"FAILED {test_id}" for test_id in row.get("test_failing_ids") or ()),
            seconds=row.get("test_seconds"),
        )


class BackgroundTestMeasurement:
    def __init__(
        self,
        commit: str,
        suite: BackgroundSuite,
        repo_dir: str,
        on_result: Callable[[BackgroundResult], bool | None] | None = None,
    ) -> None:
        self.commit = commit
        self._suite = suite
        self.repo_dir = repo_dir
        self._on_result = on_result
        self._process = SuiteProcess(suite.session, suite.read_start_time, suite.kill_group)
        self._started_at = suite.clock()
        self._code_states: dict[str, bool] = {}
        self._consulted = False
        self._checkout = ""
        self._thread: threading.Thread | None = None
        self._measurement: Any = None
        self._result: BackgroundResult | None = None
        self.flaky_selection: Any = None
        self.on_rerun_start: Callable[[str, tuple[str, ...]], bool] | None = None
        self.on_rerun_end: Callable[[str, Mapping[str, Any]], bool] | None = None

    def start(self, temp_root: str | None = None) -> None:
        try:
            # why: git and the child process report resolved paths, so a symlinked temporary root must not differ.
            temp_dir = os.path.realpath(tempfile.mkdtemp(prefix=CHECKOUT_DIR_PREFIX, dir=temp_root))
            self._checkout = os.path.join(temp_dir, CHECKOUT_NAME)
            # why: the record names the checkout before it exists, so a flow killed at any later point leaves a trace.
            if not self._process.track(suite_record_path(self.repo_dir), self.commit, self._checkout):
                raise OSError(_NO_RECORD_REASON)
            # why: the checkout lives outside the flow worktree because the resolver edits that worktree meanwhile.
            added = run_git(
                ["worktree", "add", "--detach", self._checkout, self.commit], cwd=self.repo_dir, check=False
            )
        except OSError as exc:
            self._settle(self._suite.unmeasured(f"the background test checkout could not be created: {exc}"), 0.0)
            return
        if added.returncode != 0:
            detail = (added.stderr or added.stdout or "").strip()
            self._settle(self._suite.unmeasured(f"the background test checkout could not be created: {detail}"), 0.0)
            return
        self._thread = threading.Thread(target=self._run, name=f"background-tests-{self.commit[:7]}", daemon=True)
        self._thread.start()

    def adopt(self, measurement: Any, flaky_ids: tuple[str, ...] = (), rerun_failed_ids: tuple[str, ...] = ()) -> None:
        adopted = self._result_of(measurement, float(measurement.seconds or 0.0), 0.0, flaky_ids)
        self._result = dataclasses.replace(adopted, rerun_failed_ids=rerun_failed_ids)

    def _result_of(
        self, measurement: Any, suite_seconds: float, waited_seconds: float, flaky_ids: tuple[str, ...] = ()
    ) -> BackgroundResult:
        failing_ids, _excerpts = self._suite.recorded_failures(measurement_output(measurement))
        consulted = self._consulted
        return BackgroundResult(
            self.commit, measurement, suite_seconds, waited_seconds, consulted, tuple(failing_ids), flaky_ids
        )

    def judged_flaky(self, judged: Any) -> None:
        if self._result is not None:
            self._rejudged(dataclasses.replace(self._result, measurement=judged, flaky_ids=self._result.failing_ids))

    def rerun_failed(self, not_passed_ids: tuple[str, ...]) -> None:
        if self._result is not None:
            self._rejudged(dataclasses.replace(self._result, rerun_failed_ids=not_passed_ids))

    def _unsaved_result(self, result: BackgroundResult) -> BackgroundResult:
        sha = self.commit[:7] if self.commit else "this commit"
        reason = (
            f"the background test result of {sha} could not be saved; "
            "commit a new code state to run a fresh measurement"
        )
        return dataclasses.replace(result, measurement=self._suite.unmeasured(reason), failing_ids=(), flaky_ids=())

    def _rejudged(self, result: BackgroundResult) -> None:
        self._result = result
        if self._on_result is not None and self._on_result(result) is False:
            self._result = self._unsaved_result(result)
        self._record_tests(self._result)

    def _record_tests(self, result: BackgroundResult) -> None:
        failing_ids = () if result.passed else result.failing_ids
        run = SuiteRun(KIND_BACKGROUND, self.commit, self.commit, result.passed, failing_ids, full_suite=True)
        record_suite_run(dataclasses.replace(run, omitted=0 if result.passed else _left_out_count(result)))

    def flaky_ids_for(self, head: str) -> tuple[str, ...]:
        return self._result.flaky_ids if self._result is not None and self.measures(head) else ()

    def _run(self) -> None:
        runner = self._suite.runner_type(self._process)
        self._measurement = self._suite.measure(self._checkout, runner=runner, cancelled=self._process.cancelled)

    def measures(self, head: str) -> bool:
        if head not in self._code_states:
            self._code_states[head] = same_code_state(self.repo_dir, self.commit, head)
        return self._code_states[head]

    def result_for(self, head: str) -> BackgroundResult | None:
        if (result := self._consulted_result(head)) is not None:
            self._record_tests(result)
        return result

    def _consulted_result(self, head: str) -> BackgroundResult | None:
        if not self.measures(head):
            self.close()
            return None
        self._consulted = True
        if self._result is not None:
            self._result = dataclasses.replace(self._result, consulted=True)
            return self._result
        if self._thread is None:
            return None
        waiting_since = self._suite.clock()
        remaining = self._suite.wait_seconds - (waiting_since - self._started_at)
        self._thread.join(max(0.0, remaining))
        if self._thread.is_alive():
            self.stop()
            reason = f"the background test measurement did not finish within {self._suite.wait_seconds:g} seconds"
            return self._settle(self._suite.unmeasured(reason), self._suite.clock() - waiting_since)
        return self._settle(self._measurement, self._suite.clock() - waiting_since)

    def finished_result(self) -> BackgroundResult | None:
        if self._result is None and self._thread is not None:
            if self._process.ended():
                # why: the thread still reads the output and frees its slot after the suite ended, and a result lost
                # why: here blocks the resume, which finds a started run without a recorded one
                self._thread.join(_RESULT_GRACE_SECONDS)
            if not self._thread.is_alive():
                return self._settle(self._measurement, 0.0)
        return self._result

    def _settle(self, measurement: Any, waited_seconds: float) -> BackgroundResult:
        measured = measurement if measurement is not None else self._suite.unmeasured(_NO_MEASUREMENT_REASON)
        seconds = getattr(measured, "seconds", None)
        suite_seconds = float(seconds) if seconds is not None else self._suite.clock() - self._started_at
        waited = max(0.0, waited_seconds)
        self._result = self._result_of(measured, suite_seconds, waited)
        if self._on_result is not None and self._on_result(self._result) is False:
            self._result = self._unsaved_result(self._result)
        return self._result

    def stop(self) -> None:
        self._process.kill()
        if self._thread is not None:
            self._thread.join(_KILL_GRACE_SECONDS)

    def close(self) -> None:
        self.stop()
        remove_checkout(self.repo_dir, self._checkout)
        self._checkout = ""
        # why: the record goes last, so a flow killed during the removal still names the checkout.
        self._process.untrack()
