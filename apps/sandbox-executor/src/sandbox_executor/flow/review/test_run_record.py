from __future__ import annotations

import contextlib
import time
from collections.abc import Generator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.records import record_review_action
from sandbox_executor.flow.test_evidence import _recorded_test_mode, _recorded_test_seconds
from sandbox_executor.ledger import generate_action_id
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.resolver_result import TEST_RUN_ENTRY_SOURCES, TEST_RUNS_KEY

_SOURCE_TEST_GATE = "test_gate"
_SOURCE_RESOLVER_PRE_PUSH = "resolver_pre_push"
_SOURCE_CONSOLIDATED_TREE = "consolidated_tree"
_SOURCE_CONFLICT_VERIFICATION = "conflict_verification"

_WINDOW_ATTR = "_review_test_run_window"
_COUNTED_MEASUREMENTS_ATTR = "_review_test_run_counted_measurements"
_NOT_MEASURED = "not measured"
_SECONDS_DECIMALS = 3


@dataclass(frozen=True)
class _StartedTestRun:
    source: str
    mode: str
    seconds: float
    iteration: int | None = None
    covered_by_action_row: bool = False
    cleared_failures: tuple[str, ...] = ()
    refused_failures: tuple[str, ...] = ()


@dataclass
class _RecordingWindow:
    iteration: int
    runs: list[_StartedTestRun] = field(default_factory=list)
    iteration_row_run: dict[str, Any] = field(default_factory=dict)


class _IterationLedger(Protocol):
    context: FlowContext
    exec_file: str
    review_target: str
    effective_dry_run: bool


def _recorded_failure_names(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    names = (redact_agent_secrets(item.strip()) for item in raw if isinstance(item, str) and item.strip())
    return tuple(dict.fromkeys(name for name in names if name))


def _started_test_run(
    source: str, reported: Mapping[str, Any], iteration: int | None = None, *, covered_by_action_row: bool = False
) -> _StartedTestRun | None:
    mode = _recorded_test_mode(reported.get("test_mode"))
    seconds = _recorded_test_seconds(reported.get("test_seconds"))
    if mode is None or seconds is None:
        return None
    # why: a targeted pass that selected no test started no process, so it is not a run.
    if reported.get("test_run_error") and seconds <= 0:
        return None
    return _StartedTestRun(
        source,
        mode,
        round(seconds, _SECONDS_DECIMALS),
        iteration,
        covered_by_action_row,
        cleared_failures=_recorded_failure_names(reported.get("cleared_failures")),
        refused_failures=_recorded_failure_names(reported.get("refused_failures")),
    )


def _run_ledger_fields(run: _StartedTestRun | None) -> dict[str, Any]:
    return {} if run is None else {"test_mode": run.mode, "test_seconds": run.seconds}


def _mode_and_seconds_text(reported: Mapping[str, Any]) -> str:
    seconds = _recorded_test_seconds(reported.get("test_seconds"))
    measured = _NOT_MEASURED if seconds is None else f"{seconds:.{_SECONDS_DECIMALS}f}"
    return f"test_mode={reported.get('test_mode')}, test_seconds={measured}"


def _started_test_run_line(run: _StartedTestRun, iteration: int | None) -> str:
    measured = _mode_and_seconds_text(_run_ledger_fields(run))
    if iteration is None:
        return f"[Test Run] source {run.source}, {measured}."
    return f"[Review Loop] Test run: iteration {iteration}, source {run.source}, {measured}."


def _additive_test_run_row(review_target: str, iteration: int, run: _StartedTestRun) -> dict[str, Any]:
    # why: the row records that a run happened and what it cost; whether the tests passed stays on the rows
    # why: that already say so.
    row: dict[str, Any] = {
        "action_id": generate_action_id("ACT-TESTRUN"),
        "execution_id": f"REV-TESTRUN-{iteration}-{int(time.time())}",
        "action": f"Review Loop iteration {iteration} test run ({run.source})",
        "category": "code",
        "target": review_target,
        "outcome": "success",
        "entry_type": "action",
        "action_origin": "pr_review",
        "review_iteration": iteration,
        "test_run_source": run.source,
        **_run_ledger_fields(run),
        "labels": ["review", "test-run", f"iteration-{iteration}"],
        "created_at": utc_now_z(),
    }
    if run.cleared_failures:
        row["cleared_failures"] = list(run.cleared_failures)
    if run.refused_failures:
        row["refused_failures"] = list(run.refused_failures)
    return row


def _open_window(context: FlowContext) -> _RecordingWindow | None:
    window = getattr(context, _WINDOW_ATTR, None)
    return window if isinstance(window, _RecordingWindow) else None


def _record_collected_runs(rt: _IterationLedger, window: _RecordingWindow) -> None:
    for run in window.runs:
        iteration = window.iteration if run.iteration is None else run.iteration
        rt.context.log(_started_test_run_line(run, iteration))
        # why: the iteration row is built from the last evidence read of the iteration, so it covers a run only
        # why: when it carries that run's own mode and seconds; any other started run gets a row of its own.
        covered = run.covered_by_action_row and _run_ledger_fields(run) == window.iteration_row_run
        if covered or rt.effective_dry_run:
            continue
        record_review_action(rt.context, rt.exec_file, _additive_test_run_row(rt.review_target, iteration, run))


@contextlib.contextmanager
def _recording_test_runs(rt: _IterationLedger, iteration: int) -> Generator[None]:
    context = rt.context
    previous = getattr(context, _WINDOW_ATTR, None)
    window = _RecordingWindow(iteration)
    setattr(context, _WINDOW_ATTR, window)
    try:
        yield
    finally:
        setattr(context, _WINDOW_ATTR, previous)
        _record_collected_runs(rt, window)


def _note_test_run(context: FlowContext, run: _StartedTestRun | None) -> None:
    if run is None:
        return
    window = _open_window(context)
    if window is None:
        context.log(_started_test_run_line(run, run.iteration))
        return
    # why: the gate attaches its evidence more than once per iteration, and that is still one run.
    if run.covered_by_action_row and run in window.runs:
        return
    window.runs.append(run)


def _reported_entry_runs(
    owner_source: str, reported: Mapping[str, Any], iteration: int | None
) -> list[_StartedTestRun]:
    entries = reported.get(TEST_RUNS_KEY)
    # why: an older container reports no entries, and anything it does report is checked against the closed list.
    valid = [
        entry
        for entry in (entries if isinstance(entries, (list, tuple)) else ())
        if isinstance(entry, Mapping) and entry.get("source") in TEST_RUN_ENTRY_SOURCES
    ]
    runs = (_started_test_run(f"{owner_source}.{entry['source']}", entry, iteration) for entry in valid)
    return [run for run in runs if run is not None]


def _with_names_of_no_run(owner: _StartedTestRun | None, reported: Mapping[str, Any]) -> _StartedTestRun | None:
    entries = reported.get(TEST_RUNS_KEY)
    # why: a verdict reached before any re-run arrives on an entry with no source, and it adds no run: the owner's
    # why: own run is the one that failed, so its row names what was let through and what was refused.
    unattached = [
        entry
        for entry in (entries if isinstance(entries, (list, tuple)) else ())
        if isinstance(entry, Mapping) and "source" not in entry
    ]
    if owner is None or not unattached:
        return owner
    cleared = (name for entry in unattached for name in _recorded_failure_names(entry.get("cleared_failures")))
    refused = (name for entry in unattached for name in _recorded_failure_names(entry.get("refused_failures")))
    return replace(
        owner,
        cleared_failures=tuple(dict.fromkeys((*owner.cleared_failures, *cleared))),
        refused_failures=tuple(dict.fromkeys((*owner.refused_failures, *refused))),
    )


def _note_reported_test_runs(
    context: FlowContext, owner_source: str, reported: Mapping[str, Any], iteration: int | None = None
) -> None:
    _note_test_run(context, _with_names_of_no_run(_started_test_run(owner_source, reported, iteration), reported))
    for run in _reported_entry_runs(owner_source, reported, iteration):
        _note_test_run(context, run)


def _row_fields_outside_a_window(context: FlowContext, runs: Sequence[_StartedTestRun]) -> dict[str, Any]:
    # why: a run noted in an open window gets an additive row of its own, so the caller's row must not count it again.
    if not runs or _open_window(context) is not None:
        return {}
    # why: the pair is the deciding run's own process; each earlier run is an entry, so no seconds are summed.
    *earlier, last = runs
    entries = tuple({"source": run.source, **_run_ledger_fields(run)} for run in earlier)
    return {**_run_ledger_fields(last), TEST_RUNS_KEY: entries}


def _join_recording_window(loop_context: FlowContext, worker_context: FlowContext) -> None:
    # why: the worker context is a copy, and a copy drops attributes set after construction; the window is read
    # why: only after the worker pool has finished, so appending from worker threads is safe.
    window = _open_window(loop_context)
    if window is not None:
        setattr(worker_context, _WINDOW_ATTR, window)


def _counts_measurement_once(context: FlowContext, measured: object) -> bool:
    window = _open_window(context)
    if window is None:
        return True
    counted = getattr(context, _COUNTED_MEASUREMENTS_ATTR, None)
    if not isinstance(counted, list):
        counted = []
        setattr(context, _COUNTED_MEASUREMENTS_ATTR, counted)
    # why: holding the measured object itself keeps the identity comparison valid for the whole flow.
    owner = next((window_of for known, window_of in counted if known is measured), None)
    if owner is None:
        counted.append((measured, window))
        return True
    return owner is window


def _is_counted_measurement(context: FlowContext, measured: object) -> bool:
    counted = getattr(context, _COUNTED_MEASUREMENTS_ATTR, None)
    return isinstance(counted, list) and any(known is measured for known, _window in counted)
