from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.head_test_evidence import (
    TEST_SOURCE_CI_HEAD,
    TEST_SOURCE_RESOLVER_EVIDENCE,
    TEST_SOURCE_REVIEW_LOCAL,
    TEST_SOURCE_STAGE_3,
    _LocalTestOutcome,
)
from sandbox_executor.flow.review.test_run_record import (
    SOURCE_TEST_GATE,
    counts_measurement_once,
    note_test_run,
    run_ledger_fields,
    started_test_run,
)
from sandbox_executor.flow.test_evidence import _TEST_MODES, _recorded_test_mode, _recorded_test_seconds

_TARGETED, _FULL = _TEST_MODES

_TargetedRequest = dict[str, tuple[list[str], list[str]]]
_ChangedPathsSince = Callable[[str, str], Iterable[str] | None]


def _review_test_request(
    context: FlowContext, repo_dir: str, named_paths: Iterable[str] = (), *, changed_paths_since: _ChangedPathsSince
) -> _TargetedRequest:
    if not context.targeted_review_tests:
        return {}
    # why: the reader of the branch's changed paths lives in the container entrypoints, so the caller that already
    # why: imports it hands it in; a new import from here would grow the flow -> entrypoint import-cycle edge.
    changed = changed_paths_since(repo_dir, str(context.intent_data.get("target_branch") or "main"))
    # why: only the plain pair crosses to the measurement seam, where the one selection rule lives.
    return {"targeted": (sorted(changed or ()), list(named_paths))}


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


def _gate_started_run(cache: Mapping[str, _LocalTestOutcome], source: str, head: str) -> _LocalTestOutcome | None:
    if source == TEST_SOURCE_REVIEW_LOCAL:
        return _started_run(cache, head)
    # why: the gate measures a head itself before it accepts the resolver's evidence for it, and the ledger commit
    # why: that follows carries that result to a new head, so the first iteration that reads it counts it.
    return cache.get(head) if source == TEST_SOURCE_RESOLVER_EVIDENCE else None


def _attach_test_run(
    ci_status: dict[str, Any], context: FlowContext, stage_3: Mapping[str, Any], cache: Mapping[str, _LocalTestOutcome]
) -> None:
    source, head = ci_status["test_source"], ci_status["test_head_sha"]
    ci_status["test_mode"] = _evidence_test_mode(context, source, stage_3, cache.get(head))
    # why: evidence taken from CI, from Stage 3 or on the resolver's word started no test run in this stage, so it
    # why: costs no seconds.
    started = _gate_started_run(cache, source, head)
    seconds = 0.0
    # why: a later iteration that rests on the cached result of an earlier one started no run of its own.
    if started is not None and counts_measurement_once(context, started):
        seconds = round(started.measurement.seconds or 0.0, 3)
    ci_status["test_seconds"] = seconds
    if seconds > 0:
        note_test_run(context, started_test_run(SOURCE_TEST_GATE, ci_status, covered_by_action_row=True))


def _iteration_test_run(ci_status: Mapping[str, Any]) -> dict[str, Any]:
    mode = _recorded_test_mode(ci_status.get("test_mode"))
    seconds = _recorded_test_seconds(ci_status.get("test_seconds")) or 0.0
    if mode == _TARGETED:
        return {"test_mode": _TARGETED, "test_seconds": seconds}
    # why: a full-suite iteration that started no run keeps its historical key list, which readers outside this
    # why: module pin; a row without the two fields reads as "no run started here".
    if mode is None or seconds <= 0:
        return {}
    return run_ledger_fields(started_test_run(SOURCE_TEST_GATE, ci_status))


def _resolver_test_summary(
    context: FlowContext, iteration: int, test_run: Mapping[str, Any], test_summary: str | None
) -> str | None:
    mode = _recorded_test_mode(test_run.get("test_mode"))
    if mode != _TARGETED:
        return test_summary
    seconds = _recorded_test_seconds(test_run.get("test_seconds"))
    reason = test_run.get("test_run_error")
    if not (isinstance(reason, str) and reason):
        # why: a targeted pass that stopped before its tests (lint failure, resolver error) records no seconds.
        if seconds is not None:
            context.log(f"[Review Loop] Resolver iteration {iteration} ran the targeted tests only ({seconds:.1f}s).")
        return test_summary
    context.log(f"[Review Loop] Resolver iteration {iteration} tests not measured: {reason}.")
    # why: reuse of a resolver-verified head needs a test summary, so an unmeasured targeted run never counts as a pass.
    return None
