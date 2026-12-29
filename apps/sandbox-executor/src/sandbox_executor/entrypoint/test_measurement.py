from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath

from sandbox_executor.entrypoint.failure_records import RunRecords, extract_failing_ids
from sandbox_executor.entrypoint.resolver_doc_only import _is_documentation, _is_read_by_tests
from sandbox_executor.entrypoint.review_verification import MISSING_TOOL_EXIT_CODE, missing_tool_result
from sandbox_executor.entrypoint.suite_budget import scaled_suite_timeout
from sandbox_executor.entrypoint.uv_lock import frozen_env
from sandbox_executor.env_resolve import env_value
from sandbox_executor.git_paths import is_metadata_path
from sandbox_executor.git_repository import run_git
from sandbox_executor.last_test_run import (
    KIND_CONSOLIDATED,
    KIND_LOCAL,
    KIND_TRIAL,
    FailedTests,
    SuiteRun,
    bounded_failed_tests,
    declared_suite_run_kind,
    record_suite_run,
)
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.test_slots import full_suite_slot

TEST_COMMAND = ["uv", "run", "task", "test"]
TEST_TIMEOUT_ENV = "HOLON_TEST_MEASUREMENT_TIMEOUT_SECONDS"
DEFAULT_TEST_TIMEOUT_SECONDS = 900.0
TIMEOUT_EXIT_CODE = 124
EXCERPT_MAX_CHARS = 2000
FULL_TEST_MODE = "full"
NO_TESTS_RAN_ERROR = "no tests ran"
NO_COMMIT = "no commit"
_NO_TESTS_COLLECTED_EXIT_CODE = 5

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


@dataclass(frozen=True)
class CheckoutIdentity:
    kind: str
    target: str
    base: str


def _git_answer(workspace: str, *args: str) -> str | None:
    try:
        result = run_git(list(args), cwd=workspace, check=False)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _staged_tree(workspace: str) -> str | None:
    if _git_answer(workspace, "diff", "--cached", "--quiet", "HEAD") is not None:
        return None
    return _git_answer(workspace, "write-tree")


def _undeclared_kind(workspace: str, has_own_commit: bool) -> str:
    if _git_answer(workspace, "symbolic-ref", "--quiet", "HEAD") is not None:
        return KIND_LOCAL
    moves = (_git_answer(workspace, "reflog", "show", "--format=%gs", "HEAD") or "").splitlines()
    # why: the merged fixes are the first commit of a new detached work tree; each later try starts with a reset.
    is_first_commit = has_own_commit and not any(move.startswith("reset:") for move in moves)
    return KIND_CONSOLIDATED if is_first_commit else KIND_TRIAL


def checkout_identity(workspace: str) -> CheckoutIdentity:
    declared = declared_suite_run_kind()
    commit = _git_answer(workspace, "rev-parse", "--verify", "HEAD^{commit}")
    if commit is None:
        return CheckoutIdentity(declared or KIND_LOCAL, NO_COMMIT, NO_COMMIT)
    staged = _staged_tree(workspace)
    unlisted = ("rev-list", "--first-parent", "--boundary", "HEAD", "--not", "--branches", "--remotes")
    # why: a commit that no branch holds was made for the run, so the branch was at the commit below it.
    own_commits = (_git_answer(workspace, *unlisted) or "").split()
    base = next((line.removeprefix("-") for line in own_commits if line.startswith("-")), commit)
    kind = declared or _undeclared_kind(workspace, bool(own_commits) and staged is None)
    return CheckoutIdentity(kind, staged or commit, base)


def measurement_passed(measurement: TestMeasurement) -> bool:
    return measurement.run_error is None and measurement.exit_code == 0 and (measurement.rate or 0.0) >= 1.0


def _selected_no_test(measurement: TestMeasurement) -> bool:
    nothing_ran = measurement.run_error == NO_TESTS_RAN_ERROR or measurement.exit_code == _NO_TESTS_COLLECTED_EXIT_CODE
    return measurement.rate is None and nothing_ran


def failing_ids_of(output: str, records: RunRecords | None = None) -> tuple[str, ...]:
    return records.failing_ids if records is not None and records.readable else extract_failing_ids(output)


def record_finished_run(
    checkout: CheckoutIdentity,
    passed: bool,
    output: str,
    selected_tests: Sequence[str] | None = None,
    records: RunRecords | None = None,
) -> FailedTests | None:
    failing_ids = () if passed else failing_ids_of(output, records)
    record_suite_run(
        SuiteRun(
            checkout.kind,
            checkout.target,
            checkout.base,
            passed,
            failing_ids,
            selected_tests=tuple(selected_tests or ()),
            full_suite=selected_tests is None,
        )
    )
    return None if passed else bounded_failed_tests(failing_ids)


def record_measurement(
    checkout: CheckoutIdentity, measurement: TestMeasurement, output: str, selected_tests: Sequence[str] | None
) -> TestMeasurement:
    if selected_tests is not None and _selected_no_test(measurement):
        return measurement
    passed = measurement_passed(measurement)
    return replace(measurement, failed_names=record_finished_run(checkout, passed, output, selected_tests))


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


def paths_needing_a_test(paths: Iterable[str]) -> tuple[str, ...]:
    return tuple(
        path
        for path in paths
        if not _is_documentation(path) and not (is_metadata_path(path) and not _is_read_by_tests(PurePosixPath(path)))
    )
