from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.dispatch import _stage_failure
from sandbox_executor.flow.github.ci_failure_detail import gh_detail_lookup, short_sha
from sandbox_executor.flow.github.ci_head_checks import (
    FAILED,
    PASSED,
    classify_head_checks,
    gh_head_checks_probe,
    is_pending,
    suite_pending,
)
from sandbox_executor.flow.github.ci_head_reruns import gh_run_rerunner
from sandbox_executor.flow.github.ci_reverify import approved_head_of
from sandbox_executor.flow.github.ci_slowest_tests import gh_slowest_lookup
from sandbox_executor.flow.review import delta_review
from sandbox_executor.flow.review.approval_gates import (
    GREEN,
    PipelineGate,
    diff_gate_holds,
    mark_pipeline_red,
    record_pipeline_gate,
)
from sandbox_executor.flow.review.carried_findings import serialize_open
from sandbox_executor.flow.review.ci_failure_routing import (
    CLASS_LABELS,
    MAIN_BASELINE,
    NOISE_TIMING,
    RERUN,
    RESOLVE,
    FailedRun,
    _classes_by_run,
    _noise_routing_class,
    classify_ci_failure,
    failed_runs_from_record,
    note_rerun,
    record_routing,
    retire_baseline_block,
    route_failure,
)
from sandbox_executor.flow.review.ci_timing_finding import timing_gate_finding
from sandbox_executor.flow.review.consensus_withdrawal import failed_runs_of, withdraw_consensus
from sandbox_executor.flow.review.main_baseline_guard import (
    BASELINE_STATE_KEY,
    BaselineSeams,
    inherited_failure,
    record_baseline_block,
)
from sandbox_executor.flow.review.merged_head_gate import (
    MergedHeadSeams,
    _wait_for_rerun_start,
    format_merged_head_ci,
    gate_merged_head_ci,
    gate_record,
)
from sandbox_executor.flow.review.off_slice_flake import _off_slice_class
from sandbox_executor.flow.review.timing_gate_block import (
    _TIMING_STOP_KEY,
    _judge_timing_gates,
    _lookup_twice,
    _record_timing_stop,
    _TimingDecision,
)
from sandbox_executor.flow.review.timing_gate_touch import _read_twice, _UnreadableError
from sandbox_executor.review_accounting import restart_review_passes
from sandbox_executor.review_report import ci_failure_finding

Decision = tuple[StageResult | None, dict[str, Any]]

_HEAD_CHECKS = "the checks of the head"
_PUSHED_KEY = "calibration_pushed"
_NOTHING_PUSHED = "nothing was calibrated or pushed"
_ALREADY_PUSHED = "the calibration commits are already pushed"
_NOT_PUSHED = "no calibration commit was pushed to the execution branch"


def _recorded_push(context: FlowContext, record: dict[str, Any]) -> bool | None:
    earlier = context.stage_results.get(FlowStage.CALIBRATE.value)
    payload = earlier.payload if earlier is not None else {}
    pushed, head = payload.get(_PUSHED_KEY), (payload.get("merged_head_ci") or {}).get("head_sha")
    return pushed if isinstance(pushed, bool) and head and head == record.get("head_sha") else None


def refuse_calibration(context: FlowContext, start: str, record: dict[str, Any]) -> StageResult:
    pushed = _recorded_push(context, record) is True
    claim = _ALREADY_PUSHED if pushed else _NOTHING_PUSHED
    reason = (
        f"Calibrate stage refused: CI on merged head {record['head_sha']} is {record['state']} ({record['reason']}); "
        f"{claim}."
    )
    extra = {_PUSHED_KEY: True} if pushed else {}
    return _stage_failure(context, FlowStage.CALIBRATE, start, reason, merged_head_ci=record, **extra)


def _withdraw(
    context: FlowContext, start: str, record: dict[str, Any], seams: MergedHeadSeams, withdraw: Any
) -> Decision:
    withdrawal = withdraw(context, record, seams.withdrawal, context.merged_head_restart_allowed)
    if withdrawal.get("withdrawn") is False:
        # why: a kept consensus restarts no review, so the stage stops as it does for a baseline block
        kept = {**record, "blocked_on": withdrawal.get("reason"), "consensus_withdrawal": withdrawal}
        kept["reason"] = record.get("reason") or f"the consensus was kept: {withdrawal.get('reason')}"
        return refuse_calibration(context, start, kept), kept
    restart = {"review_restart": True, "merged_head_ci": record, "consensus_withdrawal": withdrawal}
    return StageResult(
        FlowStage.CALIBRATE,
        StageStatus.SKIPPED,
        start,
        datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        payload=restart,
    ), record


def _rerun(
    context: FlowContext, head: str, cls: str, runs: Sequence[FailedRun], seams: MergedHeadSeams
) -> tuple[dict[str, Any], list[str], bool]:
    repo_dir = context.target_worktree
    dispatch = seams.rerun_dispatcher or gh_run_rerunner(repo_dir, seams.proxy_env)
    dispatched: list[str] = []
    for run_id in dict.fromkeys(run.run_id for run in runs if run.run_id):
        if not dispatch(run_id):
            reason = f"the rerun of run {run_id} could not be dispatched"
            return {"state": FAILED, "head_sha": head, "reason": reason}, dispatched, False
        dispatched.append(run_id)
    # why: counted before the routing is recorded, so ``reruns`` means the same in Stage 4 and Stage 5.
    note_rerun(context, head, dispatched)
    record_routing(context, head, cls, RERUN, runs)
    _wait_for_rerun_start(context, head, {run.name for run in runs}, seams)
    retried = gate_merged_head_ci(context, repo_dir, head, seams)
    context.log(f"After the noise rerun: {format_merged_head_ci(retried)}")
    return retried, [], True


def _ci_finding(cls: str, runs: Sequence[FailedRun], seams: MergedHeadSeams, context: FlowContext) -> Any:
    names = list(dict.fromkeys(run.name for run in runs))
    status = {"pending": 0, "checks": [{"name": r.name, "link": f"/actions/runs/{r.run_id}"} for r in runs]}
    if cls == NOISE_TIMING:
        repo_dir, proxy_env = context.target_worktree, seams.proxy_env
        lookups = (
            seams.detail_lookup or gh_detail_lookup(repo_dir, proxy_env),
            seams.slowest_lookup or gh_slowest_lookup(repo_dir, proxy_env),
        )
        return timing_gate_finding(0, status, names, lookups) or ci_failure_finding(0, names)
    return ci_failure_finding(0, names)


def _scoped_restart(
    context: FlowContext,
    start: str,
    record: dict[str, Any],
    failure: tuple[str, list[FailedRun]],
    seams: MergedHeadSeams,
) -> Any:
    head, (cls, runs), approved = str(record["head_sha"]), failure, approved_head_of(context)
    mark_pipeline_red(context, head, failed_runs_of(record))
    routing = record_routing(context, head, cls, RESOLVE, runs)
    restart_review_passes(context)
    context.carried_review_findings = serialize_open([_ci_finding(cls, runs, seams, context)], {})
    defect = {"head_sha": head, "classification": cls, "action_id": routing.get("action_id"), "merged_head_ci": record}
    # why: the consensus stops naming the approved head below; a rejected fix review withdraws it from here.
    defect["approved_head"] = approved
    review = context.stage_results.get(FlowStage.REVIEW.value)
    if review is not None:
        consensus = {**(review.payload.get("consensus") or {}), "approved": False, "pipeline_defect": defect}
        review.payload = {**review.payload, "consensus": consensus}
    delta_review.adopt_reviewed_head(context, head)
    payload = {"review_restart": True, "scoped_restart": True, "merged_head_ci": record, "ci_routing": routing}
    return StageResult(
        FlowStage.CALIBRATE,
        StageStatus.SKIPPED,
        start,
        datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        payload={**payload, "approved_head": approved},
    )


def _baseline_block(context: FlowContext, failed: dict[str, Any], baseline: BaselineSeams) -> dict[str, Any] | None:
    head, runs = str(failed["head_sha"]), failed_runs_from_record(failed)
    verdict = inherited_failure(context, head, runs, baseline)
    if verdict is None:
        retire_baseline_block(context)
        return None
    mark_pipeline_red(context, head, failed_runs_of(failed))
    record_baseline_block(context, head, runs, verdict)
    blocked = {"blocked_on": MAIN_BASELINE, BASELINE_STATE_KEY: verdict.as_record(), "reason": verdict.reason()}
    return {**failed, **blocked}


def _block_or_timing(
    context: FlowContext, failed: dict[str, Any], seams: MergedHeadSeams, baseline: BaselineSeams, judge_timing: bool
) -> tuple[dict[str, Any] | None, _TimingDecision]:
    blocked = _baseline_block(context, failed, baseline)
    if blocked is not None or not judge_timing:
        return blocked, _TimingDecision()
    head, runs = str(failed["head_sha"]), failed_runs_from_record(failed)
    lookup = seams.detail_lookup or gh_detail_lookup(context.target_worktree, seams.proxy_env)
    timing = _judge_timing_gates(context, head, _classes_by_run(runs, lookup), seams.proxy_env, "calibrate")
    if not timing.stop_reason:
        return None, timing
    mark_pipeline_red(context, head, failed_runs_of(failed))
    _record_timing_stop(context, head, runs, timing.stop_reason)
    # why: the refused calibration keeps the reason, and a green resume would not retire a block left here
    retire_baseline_block(context)
    stop = {"blocked_on": timing.stop_reason, "reason": timing.stop_reason, _TIMING_STOP_KEY: True}
    return {**failed, **stop}, timing


def route_merged_head_failure(
    context: FlowContext,
    start: str,
    record: dict[str, Any],
    seams: MergedHeadSeams,
    # why: the caller passes ``withdraw`` so its module-level binding stays patchable.
    withdraw: Callable[..., dict[str, Any]] = withdraw_consensus,
) -> Decision:
    head = str(record.get("head_sha") or "")
    if record.get("withdrawal_reason") or not diff_gate_holds(context, context.target_worktree, head):
        return _withdraw(context, start, record, seams, withdraw)
    runs = failed_runs_from_record(record)
    baseline = seams.baseline or BaselineSeams(proxy_env=seams.proxy_env)
    lookup = seams.detail_lookup or gh_detail_lookup(context.target_worktree, seams.proxy_env)
    lookup = _lookup_twice(context, head, lookup)
    seams = replace(seams, detail_lookup=lookup)

    def restart_or_withdraw(failed: dict[str, Any], timing: _TimingDecision) -> Decision:
        # why: at the restart cap Stage 5 must not stop on a standing approval, so the consensus is withdrawn.
        if not context.merged_head_restart_allowed:
            return _withdraw(context, start, failed, seams, withdraw)
        failure = cls, failed_runs_from_record(failed)
        if timing.left_out:
            failure = _noise_routing_class(timing.handed_over), [run for run, _cls in timing.handed_over]
        return _scoped_restart(context, start, failed, failure, seams), failed

    def resolve(failed: dict[str, Any], judge_timing: bool = True) -> Decision:
        blocked, timing = _block_or_timing(context, failed, seams, baseline, judge_timing)
        if blocked is not None:
            return refuse_calibration(context, start, blocked), blocked
        return restart_or_withdraw(failed, timing)

    cls = classify_ci_failure(runs, lookup)
    cls = _off_slice_class(context, head, runs, cls, baseline)
    if route_failure(context, head, cls, runs) != RERUN:
        return resolve(record)
    context.log(
        f"CI noise ({CLASS_LABELS[cls]}) on merged head {short_sha(head)}: rerunning once; the diff approval stands."
    )
    rerun, partial, sent = _rerun(context, head, cls, runs, seams)
    retried = {**record, **rerun}
    if retried["state"] == PASSED:
        record_pipeline_gate(context, PipelineGate(head, GREEN, source="merged_head"))
        return None, retried
    if retried["state"] == FAILED:
        restart, retried = resolve(retried, judge_timing=sent)
        # why: partial reruns were never inspected, so they are counted after the resolve routing, as Stage 4 does.
        note_rerun(context, head, partial)
        return restart, retried
    return refuse_calibration(context, start, retried), retried


def _judge_red_timing_gate(context: FlowContext, gated: Decision) -> Decision:
    record = gated[1]
    if record is None or record.get("state") != "deferred":
        return gated
    head, repo_dir, seams = str(record["head_sha"]), context.target_worktree, MergedHeadSeams()
    probe = gh_head_checks_probe(repo_dir, seams.proxy_env)
    try:
        checks = _read_twice(_HEAD_CHECKS, lambda: probe(head))
    except _UnreadableError as missing:
        context.log(
            f"Merged head {short_sha(head)}: {missing} could not be read, so its timing gates are not judged before "
            "the calibration."
        )
        return gated
    if classify_head_checks(checks) != FAILED or any(is_pending(c) or suite_pending(c) for c in checks):
        return gated
    red = {**record, **gate_record(FAILED, head, checks)}
    lookup = _lookup_twice(context, head, gh_detail_lookup(repo_dir, seams.proxy_env))
    if classify_ci_failure(failed_runs_from_record(red), lookup) != NOISE_TIMING:
        return gated
    context.log(f"Merged head {short_sha(head)} already has only red timing gates: judged before the calibration.")
    start = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    stopped, judged = route_merged_head_failure(context, start, red, seams)
    # why: the calibration push makes a new head, so a green rerun here leaves the deferred wait for that head in place
    return (stopped, judged) if stopped is not None else gated
