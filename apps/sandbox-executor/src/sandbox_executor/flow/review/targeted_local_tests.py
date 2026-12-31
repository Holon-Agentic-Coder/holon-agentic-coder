from __future__ import annotations

import contextlib
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from typing import Any, Protocol, runtime_checkable

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review import records
from sandbox_executor.flow.review.background_measurement_record import background_suite_deferred
from sandbox_executor.flow.review.consolidated_verification import _committed_fix_files
from sandbox_executor.flow.review.head_test_evidence import (
    TEST_SOURCE_CI_HEAD,
    TEST_SOURCE_REVIEW_LOCAL,
    TEST_SOURCE_STAGE_3,
    TestMeasurement,
    _LocalTestOutcome,
)
from sandbox_executor.flow.review.test_run_record import (
    _SOURCE_TEST_GATE,
    _counts_measurement_once,
    _is_counted_measurement,
    _IterationLedger,
    _note_reported_test_runs,
    _note_test_run,
    _open_window,
    _recording_test_runs,
    _run_ledger_fields,
    _started_test_run,
)
from sandbox_executor.flow.test_evidence import _TEST_MODES, _recorded_test_mode, _recorded_test_seconds
from sandbox_executor.resolver_result import TEST_RUNS_KEY

_TARGETED, _FULL = _TEST_MODES

_TargetedRequest = dict[str, tuple[list[str], list[str]]]
_ChangedPathsSince = Callable[[str, str], Iterable[str] | None]
_SelectTests = Callable[[str, list[str], list[str]], Sequence[str]]
_EMPTY_SELECTION: tuple[list[str], list[str]] = ([], [])


class _GatedIterationLedger(_IterationLedger, Protocol):
    test_gate: Any


@runtime_checkable
class _RunReportingGate(Protocol):
    def started_runs(self) -> tuple[tuple[_LocalTestOutcome, ...], tuple[Any, ...]]: ...


def _review_test_request(
    context: FlowContext,
    repo_dir: str,
    named_paths: Iterable[str] = (),
    *,
    changed_paths_since: _ChangedPathsSince,
    select: _SelectTests | None = None,
) -> _TargetedRequest:
    if not context.targeted_review_tests:
        return {}
    # why: the reader of the branch's changed paths lives in the container entrypoints, so the caller that already
    # why: imports it hands it in; a new import from here would grow the flow -> entrypoint import-cycle edge.
    # why: branch paths that cannot be read count as none, so the files of the fix and the named paths still select.
    branch = changed_paths_since(repo_dir, str(context.intent_data.get("target_branch") or "main")) or ()
    named = list(named_paths)
    # why: only the plain pair crosses to the measurement seam, where the one selection rule lives.
    if select is None:
        return {"targeted": (sorted(branch), named)}
    fix = _committed_fix_files(repo_dir) or []
    union = sorted({*branch, *fix, *named})
    # why: asked without named paths, the shared rule selects nothing for a union over the limit, so the request
    # why: narrows to the fix and the findings instead of to a named test file that leaves the fix untested.
    if select(repo_dir, union, []):
        return {"targeted": (union, [])}
    return {"targeted": (sorted({*fix, *named}), [])}


def _measured_fix(
    measure: Callable[..., TestMeasurement], select: _SelectTests, tree: str, changed: list[str], named: list[str]
) -> TestMeasurement:
    fix = sorted({*(_committed_fix_files(tree) or ()), *named})
    union = sorted({*changed, *fix})
    # why: a branch over the impacted-test limit narrows the plain pair to a named test file, and branch paths that
    # why: cannot be read leave the fix out of it; a pass of such a run says nothing about the tests of the fix.
    leaves_fix_out = list(select(tree, changed, named)) != list(select(tree, union, []))
    measurement = measure(tree, targeted=(union, []) if leaves_fix_out else (changed, named))
    if measurement.rate is not None or measurement.exit_code != 0:
        return measurement
    # why: a branch over the impacted-test limit selects nothing, although the files of the fix alone may select tests.
    return measure(tree, targeted=(fix, []))


def _gate_test_request(
    request: Callable[..., _TargetedRequest],
    context: FlowContext,
    repo_dir: str,
    *,
    deferred_shortcut: bool,
) -> _TargetedRequest:
    # why: the review test gate never falls back to the full suite, even when Stage 3 deferred its background suite;
    # why: a fix on its way to a push asks without the shortcut, so its tests are selected all the same.
    if deferred_shortcut and context.targeted_review_tests and background_suite_deferred(context):
        return {"targeted": _EMPTY_SELECTION}
    # why: the head the gate tests may be a sync merge, whose last commit holds the files of the target branch and
    # why: no fix, so the gate asks the plain pair of branch paths and reads no fix files.
    return request(context, repo_dir, select=None)


def _stage_3_head(context: FlowContext, stage_3: Mapping[str, Any]) -> str:
    # why: without a tested commit, Stage 3 evidence applies to no head and the gate measures locally; a targeted
    # why: Stage 3 run counts as such evidence only while the review switch is on, so a full-suite review never
    # why: rests on a run that left most of the suite out.
    if _recorded_test_mode(stage_3.get("test_mode")) == _TARGETED and not context.targeted_review_tests:
        return ""
    return str(stage_3.get("head_sha") or "").strip()


def _evidence_test_mode(
    context: FlowContext, source: str, stage_3: Mapping[str, Any], measured: _LocalTestOutcome | None
) -> str:
    if source == TEST_SOURCE_CI_HEAD:
        return _FULL
    if source == TEST_SOURCE_STAGE_3:
        return _recorded_test_mode(stage_3.get("test_mode")) or _FULL
    if measured is not None:
        return _recorded_test_mode(measured.measurement.mode) or _FULL
    # why: a head taken on the resolver's word was tested by the resolver, which follows the review switch.
    return _TARGETED if context.targeted_review_tests else _FULL


def _started_run(cache: Mapping[str, _LocalTestOutcome], head: str) -> _LocalTestOutcome | None:
    # why: the first head that holds a result is the one its run measured; a later head only carries that result.
    measured = cache.get(head)
    first_holder = next((tested for tested, outcome in cache.items() if outcome is measured), None)
    return measured if first_holder == head else None


def _attach_test_run(
    ci_status: dict[str, Any], context: FlowContext, stage_3: Mapping[str, Any], cache: Mapping[str, _LocalTestOutcome]
) -> None:
    source, head = ci_status["test_source"], ci_status["test_head_sha"]
    ci_status["test_mode"] = _evidence_test_mode(context, source, stage_3, cache.get(head))
    # why: evidence taken from CI, from Stage 3 or on the resolver's word started no test run when it was read, so
    # why: it costs no seconds; the run the gate starts before it accepts the resolver's evidence is recorded by the
    # why: iteration in which it started.
    started = _started_run(cache, head) if source == TEST_SOURCE_REVIEW_LOCAL else None
    seconds = 0.0
    # why: a later iteration that rests on the cached result of an earlier one started no run of its own.
    if started is not None and _counts_measurement_once(context, started):
        seconds = round(started.measurement.seconds or 0.0, 3)
    ci_status["test_seconds"] = seconds
    if seconds > 0:
        _note_test_run(context, _started_test_run(_SOURCE_TEST_GATE, ci_status, covered_by_action_row=True))


def _record_iteration_row(rt: _IterationLedger, row: dict[str, Any]) -> None:
    stored = records.record_review_action(rt.context, rt.exec_file, row)
    window = _open_window(rt.context)
    # why: only a row that reached the ledger can stand for the test run of its iteration.
    if stored is not None and window is not None:
        window.iteration_row_run = {key: row[key] for key in ("test_mode", "test_seconds") if key in row}


def _note_gate_rerun_entries(context: FlowContext, loop_outcomes: Iterable[Any]) -> None:
    for outcome in loop_outcomes:
        # why: the first window that sees a failure loop's outcome owns its re-runs; a cached head adds nothing later.
        if _counts_measurement_once(context, outcome):
            _note_reported_test_runs(context, _SOURCE_TEST_GATE, {TEST_RUNS_KEY: outcome.test_runs})


def _note_unread_gate_runs(context: FlowContext, test_gate: object) -> None:
    # why: a stand-in gate that reports no runs started none, so there is nothing to look through.
    if not isinstance(test_gate, _RunReportingGate):
        return
    measured_runs, loop_outcomes = test_gate.started_runs()
    _note_gate_rerun_entries(context, loop_outcomes)
    for measured in measured_runs:
        # why: the gate measures a head itself before it accepts the resolver's evidence for it; no evidence read
        # why: counts that run when its check fails or no iteration follows, so the iteration in which it started
        # why: records it and a later iteration that rests on its result adds nothing.
        if _is_counted_measurement(context, measured) or not _counts_measurement_once(context, measured):
            continue
        mode = _recorded_test_mode(measured.measurement.mode) or _FULL
        seconds = measured.measurement.seconds or 0.0
        if seconds > 0:
            _note_test_run(context, _started_test_run(_SOURCE_TEST_GATE, {"test_mode": mode, "test_seconds": seconds}))


@contextlib.contextmanager
def _recording_gate_runs(rt: _GatedIterationLedger, iteration: int) -> Generator[None]:
    with _recording_test_runs(rt, iteration):
        try:
            yield
        finally:
            _note_unread_gate_runs(rt.context, rt.test_gate)


def _iteration_test_run(ci_status: Mapping[str, Any]) -> dict[str, Any]:
    mode = _recorded_test_mode(ci_status.get("test_mode"))
    seconds = _recorded_test_seconds(ci_status.get("test_seconds")) or 0.0
    if mode == _TARGETED:
        return {"test_mode": _TARGETED, "test_seconds": seconds}
    # why: a full-suite iteration that started no run keeps its historical key list, which readers outside this
    # why: module pin; a row without the two fields reads as "no run started here".
    if mode is None or seconds <= 0:
        return {}
    return _run_ledger_fields(_started_test_run(_SOURCE_TEST_GATE, ci_status))


def _resolver_test_summary(
    context: FlowContext, iteration: int, test_run: Mapping[str, Any], test_summary: str | None
) -> str | None:
    mode = _recorded_test_mode(test_run.get("test_mode"))
    if mode != _TARGETED:
        return test_summary
    reason = test_run.get("test_run_error")
    if not (isinstance(reason, str) and reason):
        return test_summary
    context.log(f"[Review Loop] Resolver iteration {iteration} tests not measured: {reason}.")
    # why: reuse of a resolver-verified head needs a test summary, so an unmeasured targeted run never counts as a pass.
    return None
