from __future__ import annotations

import functools
import math
import os
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from sandbox_executor.budgets import StageTimer, load_budgets
from sandbox_executor.entrypoint.conflict_resolver import run_agent_turn
from sandbox_executor.entrypoint.failed_test_names import failed_tests_of, run_failing_ids
from sandbox_executor.entrypoint.suite_budget import (
    PEAK_MEMORY_BUDGET_FRACTION,
    SUITE_DURATION_BUDGET_FRACTION,
    duration_over_budget,
    peak_memory_fraction,
    peak_memory_over_budget,
    suite_budget_fields,
)
from sandbox_executor.entrypoint.targeted_test_mode import TEST_MODE_TARGETED
from sandbox_executor.entrypoint.test_failure_classify import (
    BaseSnapshot,
    ShortSummaryRunner,
    pre_existing_untouched,
)
from sandbox_executor.entrypoint.test_failure_loop import (
    FixRequest,
    FixTurn,
    LoopOutcome,
    LoopPorts,
    TestFailureLoop,
    fix_prompt,
    measure_selection,
    measurement_passed,
)
from sandbox_executor.entrypoint.test_failure_record import LEDGER_RELPATH, STAGE_3, record_test_failure
from sandbox_executor.entrypoint.test_measurement import (
    TestMeasurement,
    TimedRun,
    checkout_identity,
    configured_timeout,
    measure_from_result,
    record_measurement,
    run_in_process_group,
    run_test_task,
)
from sandbox_executor.entrypoint.test_run_entries import mode_and_seconds, printed_test_runs, run_entry
from sandbox_executor.env_resolve import env_value
from sandbox_executor.last_test_run import KIND_STAGE_3, bounded_failed_tests, suite_run_kind
from sandbox_executor.model_tiers import start_tier, tier_ladder
from sandbox_executor.turn_identity import EXECUTOR_TEST_FAILURE_FIX, turn_identity

TEST_SOURCE_STAGE_3 = "stage_3"
_MAX_LOGGED_STRAY_PATHS = 5
_MAX_PRE_EXISTING_FAILURES = 50

FailureLoopFactory = Callable[[str, Any], "TestFailureLoop | None"]


def measurement_fields(measurement: TestMeasurement) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "test_pass_rate": measurement.rate,
        "tests_passed": measurement.passed,
        "tests_failed": measurement.failed,
        "tests_errored": measurement.errored,
        "test_exit_code": measurement.exit_code,
        "test_source": TEST_SOURCE_STAGE_3,
        "test_mode": measurement.mode,
    }
    if measurement.run_error:
        fields["test_run_error"] = measurement.run_error
    if measurement.seconds is not None:
        fields["test_seconds"] = round(measurement.seconds, 3)
    if measurement.failed_names is not None:
        fields["test_failed_names"] = measurement.failed_names.record()
    return fields


def _changed_paths(repo: Any) -> set[str]:
    result = repo.run(["status", "--porcelain"], check=False)
    return set(result.stdout.splitlines()) if result.returncode == 0 else set()


def _git_output(repo: Any, *args: str) -> str:
    result = repo.run(list(args), check=False)
    return (result.stdout or "").strip() if result.returncode == 0 else ""


@dataclass(frozen=True)
class FixRunner:
    runner: str
    model: str
    stage_timer: StageTimer | None = None


class _StageClock:
    def __init__(self, timer: StageTimer | None) -> None:
        self._timer = timer or StageTimer("execute", load_budgets(os.environ).stage_seconds("execute"))
        self.longest_run = 0.0
        self.longest_fix = 0.0

    def remaining(self) -> float:
        left = self._timer.remaining()
        return math.inf if left is None else left - self.longest_run - self.longest_fix

    def timed_run(self, run: Callable[[], tuple[TestMeasurement, str]]) -> tuple[TestMeasurement, str]:
        started = time.monotonic()
        try:
            return run()
        finally:
            self.longest_run = max(self.longest_run, time.monotonic() - started)


def _fix_turn(workspace: str, repo: Any, fixer: FixRunner, branch: str, clock: _StageClock) -> FixTurn:
    def fix(request: FixRequest) -> object:
        started = time.monotonic()
        try:
            with turn_identity(EXECUTOR_TEST_FAILURE_FIX, "execute"):
                verdict = run_agent_turn(workspace, fixer.runner, request.tier or fixer.model, fix_prompt(request))
        finally:
            clock.longest_fix = max(clock.longest_fix, time.monotonic() - started)
        if verdict is not None:
            raise RuntimeError(verdict.reason or verdict.verdict)
        if _git_output(repo, "rev-parse", "--abbrev-ref", "HEAD") != branch:
            raise RuntimeError("fix turn moved HEAD branch")
        return verdict

    return fix


def default_failure_loop(
    workspace: str,
    repo: Any,
    fixer: FixRunner | None = None,
    first_run_seconds: float = 0.0,
    run_selection: Callable[[], tuple[TestMeasurement, str]] | None = None,
) -> TestFailureLoop:
    branch = _git_output(repo, "rev-parse", "--abbrev-ref", "HEAD")
    execution_id = next((part for part in branch.split("/") if part.startswith("E-")), "")
    ladder = tier_ladder(fixer.runner, fixer.model) if fixer else ()
    clock = _StageClock(fixer.stage_timer if fixer else None)
    clock.longest_run = first_run_seconds
    ports = LoopPorts(
        run_selection=functools.partial(
            clock.timed_run, run_selection or functools.partial(measure_selection, workspace)
        ),
        rerun_ids=functools.partial(run_failing_ids, cwd=workspace),
        base_rerun=BaseSnapshot(workspace, env_value("HOLON_TARGET_BRANCH") or "main"),
        record=functools.partial(
            record_test_failure, os.path.join(workspace, *LEDGER_RELPATH), branch=branch, execution_id=execution_id
        ),
        stage=STAGE_3,
        head_sha=lambda: _git_output(repo, "rev-parse", "HEAD"),
        fix_turn=_fix_turn(workspace, repo, fixer, branch, clock) if fixer else None,
        ladder=ladder,
        start_tier=start_tier(fixer.runner, fixer.model, ladder) if fixer else None,
        remaining_seconds=clock.remaining,
    )
    return TestFailureLoop(ports)


@suite_run_kind(KIND_STAGE_3)
def run_impacted_precheck(
    workspace: str,
    touched_paths: Sequence[str],
    session: Callable[[list[str], str, float], subprocess.CompletedProcess[str]] = run_in_process_group,
    timeout: float | None = None,
    precheck_runs: list[dict[str, Any]] | None = None,
) -> TestMeasurement | None:
    # why: the leaf import stays function-level so importing this module never pulls in the executor package
    from sandbox_executor.entrypoint.executor_impacted_tests import resolve_impacted_tests

    selection = resolve_impacted_tests(workspace, touched_paths)
    if selection.runs_full_suite:
        return None
    limit = timeout if timeout is not None else configured_timeout()
    timed = TimedRun(session)
    checkout = checkout_identity(workspace)
    try:
        result = timed(list(selection.command), workspace, limit)
    except (OSError, subprocess.SubprocessError) as exc:
        print(
            f"Warning: the impacted-test pre-check could not run: {type(exc).__name__}: {exc}; running the full suite.",
            file=sys.stderr,
        )
        # why: an attempt that timed out or could not start still cost its seconds, so the summary row lists it.
        if precheck_runs is not None:
            precheck_runs.append(run_entry("impacted_precheck", TEST_MODE_TARGETED, timed.seconds))
        return None
    output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    measured = replace(measure_from_result(result), mode=TEST_MODE_TARGETED, seconds=timed.seconds)
    measurement = record_measurement(checkout, measured, output, selection.files)
    print(f"Impacted-test pre-check: {mode_and_seconds(measurement)}; exit code {measurement.exit_code}")
    return measurement


def _report_measurement(measurement: TestMeasurement, started: float) -> None:
    run = f"{mode_and_seconds(measurement)}; exit code {measurement.exit_code}; {time.monotonic() - started:.1f} s"
    if measurement.rate is None:
        print(f"Test measurement: not measured ({measurement.run_error}); {run}")
    else:
        print(
            f"Test measurement: rate {measurement.rate:.3f} ({measurement.passed} passed, {measurement.failed} failed, "
            f"{measurement.errored} errored); {run}"
        )


def _pre_existing_failures(workspace: str, target_ref: str, outcome: LoopOutcome) -> list[str]:
    failing_ids = outcome.failing_ids
    if not pre_existing_untouched(workspace, target_ref, outcome.classification, failing_ids, outcome.diagnosis):
        return []
    failed, errored = outcome.measurement.failed, outcome.measurement.errored
    if failed is None or errored is None or (failed + errored) != len(failing_ids):
        return []
    return list(failing_ids[:_MAX_PRE_EXISTING_FAILURES])


def _suite_budget_record(first_run_seconds: float) -> dict[str, Any]:
    timeout = configured_timeout()
    peak = peak_memory_fraction()
    if duration_over_budget(first_run_seconds, timeout):
        print(
            f"Warning: the full test suite took {first_run_seconds:.0f} s, "
            f"above {SUITE_DURATION_BUDGET_FRACTION:.0%} of its {timeout:.0f} s timeout",
            file=sys.stderr,
        )
    if peak is not None and peak_memory_over_budget(peak):
        print(
            f"Warning: the container peaked at {peak:.0%} of its memory limit by the end of the full test suite, "
            f"above {PEAK_MEMORY_BUDGET_FRACTION:.0%}",
            file=sys.stderr,
        )
    return suite_budget_fields(first_run_seconds, timeout, peak)


def loop_fields(outcome: LoopOutcome, pre_existing: list[str] | None = None) -> dict[str, Any]:
    return {
        "test_failure_classification": outcome.classification,
        "test_failure_status": outcome.status,
        "test_failure_blocked_reason": outcome.blocked_reason,
        "test_failure_rows": [row.get("action_id") for row in outcome.rows],
        "test_fix_tier": outcome.final_tier,
        "test_pre_existing_failures": list(pre_existing) if pre_existing else [],
    }


def _run_failure_loop(
    workspace: str, repo: Any, first: tuple[TestMeasurement, str], factory: FailureLoopFactory
) -> tuple[LoopOutcome, list[str]] | None:
    if measurement_passed(first[0]):
        return None
    outcome: LoopOutcome | None = None
    marked: list[str] = []
    try:
        loop = factory(workspace, repo)
        outcome = loop.run(*first) if loop is not None else None
        if outcome is not None:
            ports = getattr(loop, "ports", None)
            target_ref = getattr(getattr(ports, "base_rerun", None), "target_ref", None) or "main"
            marked = _pre_existing_failures(workspace, target_ref, outcome)
    except Exception as exc:
        step = "test failure loop could not run" if outcome is None else "pre-existing marker could not be computed"
        print(f"Warning: the {step}: {type(exc).__name__}: {exc}", file=sys.stderr)
    if outcome is None:
        return None
    if outcome.status in ("blocked", "exhausted"):
        print(f"Test failure {outcome.status}: {outcome.evidence_text}", file=sys.stderr)
    return outcome, marked


def failed_names_fields(
    measurement: TestMeasurement, first: tuple[TestMeasurement, str], outcome: LoopOutcome | None
) -> dict[str, Any]:
    output = first[1]
    # why: once the loop ends on a later run, the first run's names are stale even when that run named no test.
    if outcome is not None and outcome.measurement is not first[0]:
        output = outcome.selection_output or ""
    if (printed := failed_tests_of(measurement, output)) is None:
        return {}
    failed = printed
    if outcome is not None and outcome.failing_ids:
        # why: the loop caps its ids, so the output of the run it ended on tells how many tests failed.
        named = bounded_failed_tests(outcome.failing_ids)
        left_out = len(printed.names) + printed.omitted - len(named.names)
        failed = replace(named, omitted=max(named.omitted, left_out))
    return {"test_failed_names": failed.record()}


@suite_run_kind(KIND_STAGE_3)
def measure_executor_tests(
    workspace: str,
    repo: Any,
    exec_status: str,
    *,
    fixer: FixRunner | None = None,
    failure_loop: FailureLoopFactory | None = None,
) -> dict[str, Any]:
    if exec_status != "success":
        return {}
    before = _changed_paths(repo)
    started = time.monotonic()
    summary_runner = ShortSummaryRunner()
    measurement = run_test_task(workspace, runner=summary_runner)
    first_run_seconds = time.monotonic() - started
    # why: the container peak is a lifetime high-water mark, so it is read before the failure loop reruns tests
    budget = _suite_budget_record(first_run_seconds)
    stray = sorted(_changed_paths(repo) - before)
    first = (measurement, summary_runner.last_output or measurement.output_excerpt)
    factory = failure_loop or functools.partial(default_failure_loop, fixer=fixer, first_run_seconds=first_run_seconds)
    loop_result = _run_failure_loop(workspace, repo, first, factory)
    outcome, marked = loop_result if loop_result is not None else (None, [])
    measurement = outcome.measurement if outcome is not None else measurement
    _report_measurement(measurement, started)
    if stray:
        logged_paths = "; ".join(stray[:_MAX_LOGGED_STRAY_PATHS])
        print(f"Warning: the test run changed {len(stray)} path(s) in the worktree: {logged_paths}")
    extra = {**loop_fields(outcome, marked), **printed_test_runs(outcome.test_runs)} if outcome is not None else {}
    failed_names = failed_names_fields(measurement, first, outcome)
    return {**measurement_fields(measurement), **extra, **failed_names, **budget}
