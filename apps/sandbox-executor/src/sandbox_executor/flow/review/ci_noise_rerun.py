from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci import resolve_ci_registration_timeout
from sandbox_executor.flow.github.ci_failure_detail import DetailLookup, gh_detail_lookup, short_sha
from sandbox_executor.flow.github.ci_head_checks import CANCELLED_CONCLUSIONS
from sandbox_executor.flow.github.ci_wait import CiWaitResult
from sandbox_executor.flow.review.ci_budget_label_rerun import _rerun_budget_label_hygiene
from sandbox_executor.flow.review.ci_failure_routing import (
    CLASS_LABELS,
    NOISE_CLASSES,
    RERUN,
    RESOLVE,
    FailedRun,
    _classes_by_run,
    _ClassifiedRun,
    _failed_runs_from_status,
    _noise_routing_class,
    _routing_state,
    note_rerun,
    record_routing,
    retire_baseline_block,
    route_failure,
)
from sandbox_executor.flow.review.ci_inspection import CiInspection, CiInspectionInputs, inspect_ci
from sandbox_executor.flow.review.ci_noise_dispatch_retry import _dispatch_with_retries
from sandbox_executor.flow.review.ci_noise_objection import _without_timing_finding
from sandbox_executor.flow.review.ci_noise_registration import _rerun_registered
from sandbox_executor.flow.review.ci_noise_run_wait import _await_cancelled_runs_end
from sandbox_executor.flow.review.ci_wait_exclusion import _excluded_iteration_ci_wait
from sandbox_executor.flow.review.main_baseline_guard import BaselineSeams, inherited_failure, record_baseline_block
from sandbox_executor.flow.review.off_slice_flake import _off_slice_classes
from sandbox_executor.flow.review.timing_gate_block import _judge_timing_gates, _lookup_twice, _record_timing_stop

logger = logging.getLogger(__name__)

RERUN_START_POLL_SECONDS = 5.0
NOISE_RERUN_KEY = "noise_rerun"


@dataclass(frozen=True)
class _Routing:
    head: str
    cls: str
    runs: list[FailedRun]
    classes: tuple[_ClassifiedRun, ...]
    labels: str
    baseline: BaselineSeams
    lookup: DetailLookup


def _noise_runs(classes: Sequence[_ClassifiedRun]) -> list[_ClassifiedRun]:
    # why: rerunning the failed jobs of a run would also rerun a defect job in it and hide the defect
    defect_run_ids = {run.run_id for run, cls in classes if cls not in NOISE_CLASSES}
    return [(run, cls) for run, cls in classes if cls in NOISE_CLASSES and run.run_id not in defect_run_ids]


def _noise_rerun_allowed(context: FlowContext, head: str, classes: Sequence[_ClassifiedRun]) -> bool:
    if not classes or any(cls not in NOISE_CLASSES for _run, cls in classes):
        return False
    return all(route_failure(context, head, cls, [run]) == RERUN for run, cls in classes)


def _build_routing(
    head: str, classes: Sequence[_ClassifiedRun], baseline: BaselineSeams, lookup: DetailLookup
) -> _Routing:
    cls = _noise_routing_class(classes)
    labels = ", ".join(map(CLASS_LABELS.__getitem__, sorted({kind for _run, kind in classes} & CLASS_LABELS.keys())))
    return _Routing(head, cls, [run for run, _cls in classes], tuple(classes), labels, baseline, lookup)


def _note_noise_rerun(context: FlowContext, head: str, runs: Sequence[FailedRun]) -> None:
    recorded = _recorded_noise_rerun(context) or {}
    noted = recorded.get("names") or [] if recorded.get("head_sha") == head else []
    names = list(dict.fromkeys([*noted, *(run.name for run in runs if run.name)]))
    _routing_state(context)[NOISE_RERUN_KEY] = {"head_sha": head, "names": names}


def _recorded_noise_rerun(context: FlowContext) -> dict[str, Any] | None:
    state = context.review_state.get("ci_routing")
    recorded = state.get(NOISE_RERUN_KEY) if isinstance(state, dict) else None
    return recorded if isinstance(recorded, dict) else None


def _clear_noise_rerun(context: FlowContext) -> None:
    if _recorded_noise_rerun(context) is not None:
        del context.review_state["ci_routing"][NOISE_RERUN_KEY]


def defect_check_names(context: FlowContext, head: str | None, names: Sequence[str]) -> list[str]:
    recorded = _recorded_noise_rerun(context)
    if recorded is None or not head or recorded.get("head_sha") != head:
        return list(names)
    rerun = recorded.get("names")
    rerun_names = {str(name) for name in rerun} if isinstance(rerun, list) else set()
    return [name for name in names if name not in rerun_names]


def _only_cancelled_failures(ci_status: Mapping[str, Any]) -> bool:
    runs = _failed_runs_from_status(ci_status)
    return bool(runs) and all(run.conclusion in CANCELLED_CONCLUSIONS for run in runs)


def _eligible(inputs: CiInspectionInputs, ci: CiInspection, head: str | None) -> bool:
    flags = (inputs.is_dirty, inputs.missing_ref, inputs.effective_dry_run)
    if any(flags) or inputs.infra_failed or not head:
        return False
    if not (ci.decides and ci.ci_green is False and not ci.tests_failed):
        return False
    # why: an objection neither reruns nor blocks, so it judges the runs that already failed while others still run
    return inputs.reviewer_objected or not ci.ci_status.get("pending") or _only_cancelled_failures(ci.ci_status)


def _dispatch(inputs: CiInspectionInputs, run_id: str, whole_run: bool) -> bool:
    try:
        if inputs.rerun_failed is not None:
            return bool(inputs.rerun_failed(run_id))
        return bool(inputs.github.rerun_run(run_id, failed_only=not whole_run))
    except Exception as exc:
        logger.warning("CI noise rerun dispatch for run %s failed (%s)", run_id, type(exc).__name__)
        return False


def _dispatch_all(inputs: CiInspectionInputs, runs: Sequence[FailedRun]) -> tuple[bool, list[str]]:
    dispatched: list[str] = []
    for run_id in dict.fromkeys(run.run_id for run in runs if run.run_id):
        whole = all(run.conclusion in CANCELLED_CONCLUSIONS for run in runs if run.run_id == run_id)
        if not _dispatch_with_retries(_dispatch, inputs, run_id, whole):
            return False, dispatched
        dispatched.append(run_id)
    return True, dispatched


def _wait_for_rerun_start(inputs: CiInspectionInputs, names: set[str]) -> tuple[bool, dict[str, Any]]:
    with _excluded_iteration_ci_wait(inputs.iteration_timer, inputs.clock) as start:
        deadline = start + resolve_ci_registration_timeout(inputs.ci_registration_timeout)
        registered, status = False, inputs.probe_ci()
        while not (registered := _rerun_registered(status, names)):
            remaining = deadline - inputs.clock()
            if remaining <= 0:
                break
            inputs.sleep(max(0.0, min(RERUN_START_POLL_SECONDS, remaining)))
            status = inputs.probe_ci()
    return registered, status


def _block_or_finding(
    context: FlowContext, ci: CiInspection, routing: _Routing, judge_timing: bool
) -> tuple[CiInspection | None, _Routing]:
    head, runs, seams = routing.head, routing.runs, routing.baseline
    verdict = inherited_failure(context, head, runs, seams)
    if verdict is not None:
        record_baseline_block(context, head, runs, verdict)
        return ci._replace(ci_finding=False), routing
    timing = _judge_timing_gates(context, head, routing.classes if judge_timing else (), seams.proxy_env, "review")
    if timing.stop_reason:
        _record_timing_stop(context, head, runs, timing.stop_reason)
        return ci._replace(ci_finding=False), routing
    if timing.left_out:
        _note_noise_rerun(context, head, timing.left_out)
        routing = _build_routing(head, timing.handed_over, seams, routing.lookup)
    return None, routing


def _without_cancelled_finding(
    context: FlowContext, ci: CiInspection, head: str, runs: Sequence[FailedRun]
) -> CiInspection:
    names = ", ".join(dict.fromkeys(run.name for run in runs if run.name))
    context.log(
        f"[Review Loop] CI on {short_sha(head)} failed only by cancelled checks ({names}); "
        "the reviewer findings go to the resolver without a CI finding."
    )
    return ci._replace(ci_finding=False)


def _without_inherited_finding(
    context: FlowContext, ci: CiInspection, head: str, classes: Sequence[_ClassifiedRun], seams: BaselineSeams
) -> CiInspection:
    runs = [run for run, _cls in classes]
    if _only_cancelled_failures(ci.ci_status):
        return _without_cancelled_finding(context, ci, head, runs)
    verdict = inherited_failure(context, head, runs, seams)
    if verdict is None:
        if left_out := _judge_timing_gates(context, head, classes, seams.proxy_env, "review").left_out:
            _note_noise_rerun(context, head, left_out)
        return ci
    # why: the reviewer findings still need the resolver, so no block is recorded; only the CI finding is dropped
    context.log(
        f"[Review Loop] CI failure on {short_sha(head)} is inherited: {verdict.reason()}; "
        "the reviewer findings go to the resolver without a CI finding."
    )
    return ci._replace(ci_finding=False)


def _record_beside_defects(context: FlowContext, head: str, cls: str, runs: Sequence[FailedRun]) -> None:
    # why: the defect's routing stays the last one, so the gate and the resolver still judge the defect
    state = _routing_state(context)
    prior = state.get("last")
    record_routing(context, head, cls, RERUN, runs)
    if prior is None:
        del state["last"]
    else:
        state["last"] = prior


def _rerun_noise_beside_defects(
    context: FlowContext, inputs: CiInspectionInputs, head: str, noise: Sequence[_ClassifiedRun]
) -> bool:
    runs, cls = [run for run, _cls in noise], _noise_routing_class(noise)
    if not _noise_rerun_allowed(context, head, noise):
        return False
    ok, dispatched = _dispatch_all(inputs, runs)
    if not ok:
        note_rerun(context, head, dispatched)
        context.log(f"[Review Loop] CI noise rerun on {short_sha(head)} could not be dispatched; resolving.")
        return False
    note_rerun(context, head, dispatched)
    _record_beside_defects(context, head, cls, runs)
    _note_noise_rerun(context, head, runs)
    labels = ", ".join(CLASS_LABELS[kind] for kind in sorted({kind for _run, kind in noise} & CLASS_LABELS.keys()))
    context.log(
        f"[Review Loop] CI noise ({labels}) on {short_sha(head)}: rerunning run "
        f"{', '.join(dispatched)} once; only the defect checks go to the resolver."
    )
    return True


def _inspect_rerun(
    context: FlowContext, inputs: CiInspectionInputs, routing: _Routing
) -> tuple[CiInspection, _Routing | None]:
    head, runs = routing.head, routing.runs
    names = {run.name for run in runs}
    registered, observed = _wait_for_rerun_start(inputs, names)
    after = inspect_ci(inputs, context, initial_status=observed if registered else None, reset_ci_wait=True)
    after = _await_cancelled_runs_end(context, inputs, after, head)
    if not registered and after.ci_green is True and not _rerun_registered(after.ci_status, names):
        _clear_noise_rerun(context)
        timeout = resolve_ci_registration_timeout(inputs.ci_registration_timeout)
        context.log(
            f"[Review Loop] CI noise rerun on {short_sha(head)} did not register within {timeout:g}s; "
            "not approving on pre-rerun checks."
        )
        wait = CiWaitResult(True, timeout, timeout, tuple(sorted(names)))
        return after._replace(ci_green=None, ci_finding=False, ci_wait=wait), None
    if after.ci_green is not False:
        return after, None
    _clear_noise_rerun(context)
    red_runs = _failed_runs_from_status(after.ci_status) or runs
    still_red = _build_routing(head, _classes_by_run(red_runs, routing.lookup), routing.baseline, routing.lookup)
    rerun_allowed = _noise_rerun_allowed(context, head, still_red.classes)
    blocked, still_red = _block_or_finding(context, after, still_red, judge_timing=not rerun_allowed)
    if blocked is not None or rerun_allowed:
        return blocked or after, None if blocked else still_red
    # why: the ledger records the hand-off to the resolver, as Stage 5 does
    record_routing(context, head, still_red.cls, RESOLVE, still_red.runs)
    context.log(f"[Review Loop] CI noise on {short_sha(head)} still red after its rerun: sent to the resolver.")
    return after, None


def _route(context: FlowContext, inputs: CiInspectionInputs, ci: CiInspection, routing: _Routing) -> CiInspection:
    current = ci
    while True:
        head, cls, runs = routing.head, routing.cls, routing.runs
        decision = (
            (RERUN if _noise_rerun_allowed(context, head, routing.classes) else RESOLVE)
            if cls in NOISE_CLASSES
            else route_failure(context, head, cls, runs)
        )
        dispatched: list[str] = []
        rerun_due = decision == RERUN
        if rerun_due:
            ok, dispatched = _dispatch_all(inputs, runs)
            if ok:
                note_rerun(context, head, dispatched)
                _note_noise_rerun(context, head, runs)
            else:
                context.log(f"[Review Loop] CI noise rerun on {short_sha(head)} could not be dispatched; resolving.")
                decision = RESOLVE
        if decision != RERUN:
            blocked, routing = _block_or_finding(context, current, routing, judge_timing=not rerun_due)
            if blocked is not None:
                note_rerun(context, head, dispatched)
                return blocked
            record_routing(context, head, routing.cls, decision, routing.runs)
            # why: a partial dispatch is counted only after recording, so the record names only inspected reruns
            note_rerun(context, head, dispatched)
            context.log(
                f"[Review Loop] CI failure on {short_sha(head)} classified {routing.cls}: sent to the resolver."
            )
            return current
        last = record_routing(context, head, cls, decision, runs)
        context.log(
            f"[Review Loop] CI noise ({routing.labels}) on {short_sha(head)}: rerunning failed jobs of run "
            f"{', '.join(last['run_ids'])} once; the diff approval stands."
        )
        current, next_routing = _inspect_rerun(context, inputs, routing)
        if next_routing is None:
            return current
        routing = next_routing


def _route_approved(
    context: FlowContext, inputs: CiInspectionInputs, ci: CiInspection, head: str, baseline: BaselineSeams
) -> CiInspection:
    runs = _failed_runs_from_status(ci.ci_status) if _eligible(inputs, ci, head) else []
    if not runs:
        retire_baseline_block(context)
        return ci
    lookup = _lookup_twice(context, head, inputs.detail_lookup or gh_detail_lookup(inputs.repo_dir, inputs.proxy_env))
    if (recovered := _rerun_budget_label_hygiene(context, inputs, head, runs, lookup)) is not None:
        if recovered.ci_green is not False:
            return recovered
        ci, runs = recovered, _failed_runs_from_status(recovered.ci_status) or runs
    classes = _off_slice_classes(context, head, _classes_by_run(runs, lookup), baseline)
    noise = _noise_runs(classes)
    if noise and len(noise) < len(classes) and _rerun_noise_beside_defects(context, inputs, head, noise):
        classes = [entry for entry in classes if entry not in noise]
    return _route(context, inputs, ci, _build_routing(head, classes, baseline, lookup))


def rerun_noise_once(
    context: FlowContext,
    inputs: CiInspectionInputs,
    ci: CiInspection,
    head: str | None,
    *,
    baseline: BaselineSeams | None = None,
) -> CiInspection:
    _clear_noise_rerun(context)
    runs = _failed_runs_from_status(ci.ci_status) if _eligible(inputs, ci, head) else []
    if not head or not runs:
        retire_baseline_block(context)
        return ci
    baseline = baseline or BaselineSeams(proxy_env=inputs.proxy_env)
    if inputs.reviewer_objected:
        lookup = inputs.detail_lookup or gh_detail_lookup(inputs.repo_dir, inputs.proxy_env)
        classes = _classes_by_run(runs, _lookup_twice(context, head, lookup))
        dropped = _without_timing_finding(
            context, ci, head, classes, rerun=lambda: _rerun_noise_beside_defects(context, inputs, head, classes)
        )
        retire_baseline_block(context)
        return dropped if dropped is not ci else _without_inherited_finding(context, ci, head, classes, baseline)
    return _route_approved(context, inputs, _await_cancelled_runs_end(context, inputs, ci, head), head, baseline)
