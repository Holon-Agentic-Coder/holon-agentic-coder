from __future__ import annotations

import functools
import logging
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sandbox_executor.calibration_outcome import latest_summary_row
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.background_measurement_record import (
    BACKGROUND,
    BACKGROUND_PENDING,
    BackgroundResult,
    record_background_result,
    recorded_passing_row,
    worktree_execution_rows,
)
from sandbox_executor.flow.test_evidence import recorded_test_pass_rate
from sandbox_executor.git import run_git
from sandbox_executor.test_slots import SlotSettings

logger = logging.getLogger(__name__)

_ATTACHED_ATTR = "_background_test_measurement"
_KILL_GRACE_SECONDS = 10.0
_UNMEASURED_EXIT_CODE = 1
_CLOSED_REASON = "the background test measurement was closed before the suite started"
_NO_MEASUREMENT_REASON = "the background suite run ended without a measurement"

Session = Callable[[list[str], str, float, Mapping[str, str] | None], "subprocess.CompletedProcess[str]"]


def suite_wait_bound(timeout_seconds: float) -> float:
    # why: the suite may first wait for a host full-suite slot, and its own timeout starts only once it holds one.
    return timeout_seconds + SlotSettings.from_environment().wait_seconds + _KILL_GRACE_SECONDS


@dataclass(frozen=True)
class BackgroundSuite:
    measure: Callable[..., Any]
    runner_type: Callable[[Session], Any]
    measurement_type: Callable[..., Any]
    wait_seconds: float
    spawn: Callable[..., Any] = subprocess.Popen
    kill_group: Callable[[int, int], None] = os.killpg
    clock: Callable[[], float] = time.monotonic

    def unmeasured(self, reason: str) -> Any:
        logger.warning("The background test measurement did not complete: %s", reason)
        return self.measurement_type(None, None, None, None, _UNMEASURED_EXIT_CODE, reason, "")


class _SuiteProcess:
    def __init__(self, suite: BackgroundSuite) -> None:
        self._suite = suite
        self._lock = threading.Lock()
        self._process: Any = None
        self._closed = False

    def __call__(
        self, argv: list[str], cwd: str, timeout: float, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        with self._lock:
            if self._closed:
                raise OSError(_CLOSED_REASON)
            # why: a new session puts uv, pytest and the xdist workers in one process group that close() can kill.
            self._process = self._suite.spawn(
                argv,
                cwd=cwd,
                env=dict(env) if env is not None else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                start_new_session=True,
            )
        try:
            stdout, stderr = self._process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.kill()
            self._process.communicate()
            raise
        return subprocess.CompletedProcess(argv, self._process.returncode, stdout, stderr)

    def kill(self) -> None:
        with self._lock:
            self._closed = True
            process = self._process
        if process is None or process.poll() is not None:
            return
        try:
            self._suite.kill_group(process.pid, signal.SIGKILL)
        except OSError as exc:
            logger.warning("Could not kill the background test process group %s: %s", process.pid, exc)


class BackgroundTestMeasurement:
    def __init__(
        self, commit: str, suite: BackgroundSuite, on_result: Callable[[BackgroundResult], None] | None = None
    ) -> None:
        self.commit = commit
        self._suite = suite
        self._on_result = on_result
        self._heads = {commit}
        self._process = _SuiteProcess(suite)
        self._started_at = suite.clock()
        self._repo_dir = ""
        self._temp_dir: str | None = None
        self._checkout = ""
        self._thread: threading.Thread | None = None
        self._measurement: Any = None
        self._result: BackgroundResult | None = None

    def start(self, repo_dir: str, temp_root: str | None = None) -> None:
        self._repo_dir = repo_dir
        try:
            self._temp_dir = tempfile.mkdtemp(prefix="holon-background-tests-", dir=temp_root)
            checkout = os.path.join(self._temp_dir, "checkout")
            # why: the checkout lives outside the flow worktree because the resolver edits that worktree meanwhile.
            added = run_git(["worktree", "add", "--detach", checkout, self.commit], cwd=repo_dir, check=False)
        except OSError as exc:
            self._settle(self._suite.unmeasured(f"the background test checkout could not be created: {exc}"), 0.0)
            return
        if added.returncode != 0:
            detail = (added.stderr or added.stdout or "").strip()
            self._settle(self._suite.unmeasured(f"the background test checkout could not be created: {detail}"), 0.0)
            return
        self._checkout = checkout
        self._thread = threading.Thread(target=self._run, name=f"background-tests-{self.commit[:7]}", daemon=True)
        self._thread.start()

    def adopt(self, measurement: Any) -> None:
        self._result = BackgroundResult(self.commit, measurement, float(measurement.seconds or 0.0), 0.0)

    def _run(self) -> None:
        self._measurement = self._suite.measure(self._checkout, runner=self._suite.runner_type(self._process))

    @property
    def heads(self) -> frozenset[str]:
        return frozenset(self._heads)

    def advance(self, old_head: str, new_head: str) -> None:
        if old_head and new_head and old_head in self._heads:
            self._heads.add(new_head)

    def result_for(self, head: str) -> BackgroundResult | None:
        if not head or head not in self._heads:
            return None
        if self._result is not None or self._thread is None:
            return self._result
        waiting_since = self._suite.clock()
        remaining = self._suite.wait_seconds - (waiting_since - self._started_at)
        self._thread.join(max(0.0, remaining))
        if self._thread.is_alive():
            self._stop_run()
            reason = f"the background test measurement did not finish within {self._suite.wait_seconds:g} seconds"
            return self._settle(self._suite.unmeasured(reason), self._suite.clock() - waiting_since)
        return self._settle(self._measurement, self._suite.clock() - waiting_since)

    def finished_result(self) -> BackgroundResult | None:
        if self._result is None and self._thread is not None and not self._thread.is_alive():
            return self._settle(self._measurement, 0.0)
        return self._result

    def _settle(self, measurement: Any, waited_seconds: float) -> BackgroundResult:
        measured = measurement if measurement is not None else self._suite.unmeasured(_NO_MEASUREMENT_REASON)
        seconds = getattr(measured, "seconds", None)
        suite_seconds = float(seconds) if seconds is not None else self._suite.clock() - self._started_at
        self._result = BackgroundResult(self.commit, measured, suite_seconds, max(0.0, waited_seconds))
        if self._on_result is not None:
            self._on_result(self._result)
        return self._result

    def _stop_run(self) -> None:
        self._process.kill()
        if self._thread is not None:
            self._thread.join(_KILL_GRACE_SECONDS)

    def close(self) -> None:
        self._stop_run()
        removed = self._remove_checkout()
        if self._temp_dir is not None:
            shutil.rmtree(self._temp_dir, ignore_errors=True)
            self._temp_dir = None
        if not removed:
            # why: a failed remove leaves a registration whose directory is now gone; prune drops only such entries.
            run_git(["worktree", "prune"], cwd=self._repo_dir, check=False)

    def _remove_checkout(self) -> bool:
        if not self._checkout:
            return True
        removed = run_git(["worktree", "remove", "--force", self._checkout], cwd=self._repo_dir, check=False)
        if removed.returncode != 0:
            logger.warning("Could not remove the background test checkout %s: %s", self._checkout, removed.stderr)
        self._checkout = ""
        return removed.returncode == 0


def attached_measurement(context: Any) -> BackgroundTestMeasurement | None:
    attached = getattr(context, _ATTACHED_ATTR, None)
    return attached if isinstance(attached, BackgroundTestMeasurement) else None


def _pending_commit(context: FlowContext) -> str:
    switched_on = getattr(context, "background_test_measurement", False) is True
    if not switched_on or not context.background_measurement_active():
        return ""
    stage_3 = context.stage_results.get("execute")
    payload = (stage_3.payload if stage_3 else None) or {}
    commit = str(payload.get("head_sha") or "").strip()
    if not commit or recorded_test_pass_rate(payload.get("test_pass_rate")) is not None:
        return ""
    latest_row = latest_summary_row(worktree_execution_rows(context)) or {}
    marker = latest_row.get("test_measurement")
    # why: once a result is recorded its row is the latest one, and a resume must still reuse it, not re-measure.
    awaiting = marker == BACKGROUND_PENDING or (marker == BACKGROUND and latest_row.get("head_sha") == commit)
    return commit if awaiting else ""


def _recorded_measurement(suite: BackgroundSuite, row: Mapping[str, Any]) -> Any:
    return suite.measurement_type(
        row.get("test_pass_rate"),
        row.get("tests_passed"),
        row.get("tests_failed"),
        row.get("tests_errored"),
        row.get("test_exit_code", 0),
        None,
        "",
        seconds=row.get("test_seconds"),
    )


def run_with_background_measurement[T](context: FlowContext, run: Callable[[], T], suite: Callable[[], Any]) -> T:
    commit = _pending_commit(context)
    if not commit:
        return run()
    background_suite = suite()
    measurement = BackgroundTestMeasurement(
        commit, background_suite, functools.partial(record_background_result, context)
    )
    if (recorded := recorded_passing_row(context, commit)) is not None:
        context.log(f"[Review Loop] Reusing the recorded background test measurement of {commit[:7]}.")
        measurement.adopt(_recorded_measurement(background_suite, recorded))
    else:
        context.log(f"[Review Loop] Starting the background test measurement of {commit[:7]}.")
        measurement.start(context.target_worktree)
    setattr(context, _ATTACHED_ATTR, measurement)
    try:
        return run()
    finally:
        measurement.finished_result()
        measurement.close()
        setattr(context, _ATTACHED_ATTR, None)
