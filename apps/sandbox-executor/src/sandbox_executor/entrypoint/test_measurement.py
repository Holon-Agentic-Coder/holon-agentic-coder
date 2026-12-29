from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace

from sandbox_executor.entrypoint.failed_test_names import checkout_identity as checkout_identity
from sandbox_executor.entrypoint.failed_test_names import is_doc_or_record_only as is_doc_or_record_only
from sandbox_executor.entrypoint.failed_test_names import record_finished_run as record_finished_run
from sandbox_executor.entrypoint.failed_test_names import record_measurement
from sandbox_executor.entrypoint.failed_test_names import run_failing_ids as run_failing_ids
from sandbox_executor.entrypoint.review_verification import MISSING_TOOL_EXIT_CODE, missing_tool_result
from sandbox_executor.entrypoint.suite_budget import scaled_suite_timeout
from sandbox_executor.entrypoint.uv_lock import frozen_env
from sandbox_executor.env_resolve import env_value
from sandbox_executor.last_test_run import FailedTests
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.test_slots import full_suite_slot

TEST_COMMAND = ["uv", "run", "task", "test"]
TEST_TIMEOUT_ENV = "HOLON_TEST_MEASUREMENT_TIMEOUT_SECONDS"
DEFAULT_TEST_TIMEOUT_SECONDS = 900.0
TIMEOUT_EXIT_CODE = 124
EXCERPT_MAX_CHARS = 2000
FULL_TEST_MODE = "full"
NO_TESTS_RAN_ERROR = "no tests ran"

_SUMMARY_LINE_RE = re.compile(r"^[=\s]*(?P<counts>(?:\d+ [A-Za-z]+(?:, | and )?)+)\s+in\s+[\d.]+s\b")
_COUNT_RE = re.compile(r"(\d+) (passed|failed|errors?)\b")

Runner = Callable[[list[str], str, float], "subprocess.CompletedProcess[str]"]


@dataclass(frozen=True)
class TestMeasurement:
    __test__ = False

    rate: float | None
    passed: int | None
    failed: int | None
    errored: int | None
    exit_code: int
    run_error: str | None
    output_excerpt: str
    # why: excluded from equality so a measurement still equals one built before these fields existed.
    mode: str = field(default=FULL_TEST_MODE, compare=False)
    seconds: float | None = field(default=None, compare=False)
    failed_names: FailedTests | None = field(default=None, compare=False)


def parse_pytest_counts(output: str) -> tuple[int, int, int] | None:
    for line in reversed(output.splitlines()):
        match = _SUMMARY_LINE_RE.match(line.strip())
        if not match:
            continue
        counts = {"passed": 0, "failed": 0, "error": 0}
        for number, label in _COUNT_RE.findall(match.group("counts")):
            counts[label.rstrip("s")] += int(number)
        return counts["passed"], counts["failed"], counts["error"]
    return None


def _unmeasured(exit_code: int, error: str, output: str = "") -> TestMeasurement:
    excerpt = redact_agent_secrets(output.strip())[-EXCERPT_MAX_CHARS:]
    return TestMeasurement(None, None, None, None, exit_code, redact_agent_secrets(error), excerpt)


def measure_from_result(result: subprocess.CompletedProcess[str]) -> TestMeasurement:
    output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    if result.returncode == MISSING_TOOL_EXIT_CODE and "was not found on PATH" in (result.stderr or ""):
        return _unmeasured(result.returncode, (result.stderr or "").strip(), output)
    counts = parse_pytest_counts(output)
    if counts is None:
        return _unmeasured(result.returncode, "no pytest summary line found in the test output", output)
    passed, failed, errored = counts
    total = passed + failed + errored
    if total == 0:
        return _unmeasured(result.returncode, NO_TESTS_RAN_ERROR, output)
    excerpt = redact_agent_secrets(output.strip())[-EXCERPT_MAX_CHARS:]
    return TestMeasurement(passed / total, passed, failed, errored, result.returncode, None, excerpt)


def configured_timeout() -> float:
    try:
        value = float(env_value(TEST_TIMEOUT_ENV, ""))
    except ValueError:
        return scaled_suite_timeout(DEFAULT_TEST_TIMEOUT_SECONDS)
    return value if value > 0 else scaled_suite_timeout(DEFAULT_TEST_TIMEOUT_SECONDS)


def run_in_process_group(
    argv: list[str],
    cwd: str,
    timeout: float,
    env: Mapping[str, str] | None = None,
    on_spawn: Callable[[subprocess.Popen[str]], None] | None = None,
) -> subprocess.CompletedProcess[str]:
    with subprocess.Popen(
        argv,
        cwd=cwd,
        env=dict(env) if env is not None else frozen_env(cwd=cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        start_new_session=True,
    ) as proc:
        if on_spawn is not None:
            on_spawn(proc)
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise
        return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


class TimedRun:
    def __init__(self, run: Runner) -> None:
        self._run = run
        self.seconds = 0.0

    def __call__(self, argv: list[str], cwd: str, limit: float) -> subprocess.CompletedProcess[str]:
        started = time.monotonic()
        try:
            return self._run(argv, cwd, limit)
        finally:
            self.seconds = time.monotonic() - started


def _selected_test_files(command: Sequence[str]) -> list[str] | None:
    if list(command) == TEST_COMMAND:
        return None
    return [argument for argument in command if ".py" in argument and not argument.startswith("-")]


def measure_command(
    command: Sequence[str],
    workspace: str,
    limit: float,
    run: Runner,
    slot: AbstractContextManager[object] | None = None,
) -> TestMeasurement:
    # why: the seconds cover the test process only, so waiting for a slot does not count as test time.
    timed = TimedRun(run)
    checkout, output = checkout_identity(workspace), ""
    try:
        with slot if slot is not None else nullcontext():
            result = timed(list(command), workspace, limit)
    except subprocess.TimeoutExpired:
        measurement = _unmeasured(TIMEOUT_EXIT_CODE, f"the test task timed out after {limit:g} seconds")
    except OSError as exc:
        failed = missing_tool_result(list(command), exc)
        measurement = _unmeasured(failed.returncode, failed.stderr)
    else:
        measurement = measure_from_result(result)
        output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    measurement = replace(measurement, seconds=timed.seconds)
    return record_measurement(checkout, measurement, output, _selected_test_files(command))


def run_test_task(
    workspace: str,
    runner: Runner | None = None,
    timeout: float | None = None,
    cancelled: threading.Event | None = None,
) -> TestMeasurement:
    limit = timeout if timeout is not None else configured_timeout()
    slot = full_suite_slot(workspace, limit, cancelled=cancelled)
    return measure_command(TEST_COMMAND, workspace, limit, runner or run_in_process_group, slot)
