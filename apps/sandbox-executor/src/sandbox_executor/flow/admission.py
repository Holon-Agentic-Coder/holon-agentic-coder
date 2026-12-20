from __future__ import annotations

from datetime import datetime
from typing import Any

from sandbox_executor.flow import admission_state
from sandbox_executor.flow.admission_decision import AdmissionConflict, AdmissionDecision, decide_admission
from sandbox_executor.flow.admission_lock import AdmissionLockError, admission_lock
from sandbox_executor.flow.admission_record import ADMISSION_OVERRIDE_KIND, override_already_recorded
from sandbox_executor.flow.admission_state import AdmissionRecord, admitted_record, blocked_record
from sandbox_executor.flow.checkpoint import save_admission
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult
from sandbox_executor.flow.dispatch import _stage_failure
from sandbox_executor.flow.git_refs import _append_ledger_row
from sandbox_executor.flow.github.merge import GhRunner
from sandbox_executor.flow.in_flight import GitRunner
from sandbox_executor.flow.in_flight_liveness import ProcessCommands
from sandbox_executor.flow.telemetry import record_step_timing
from sandbox_executor.ledger.order import utc_now_z

_OVERLAP_WAIT_STEP = "overlap_wait"


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _elapsed_seconds(start: str | None, end: str | None) -> float | None:
    started = _parse_iso_utc(start)
    ended = _parse_iso_utc(end)
    if started is None or ended is None:
        return None
    try:
        return max(0.0, (ended - started).total_seconds())
    except TypeError:
        return None


def _record_overlap_wait(context: FlowContext, record: AdmissionRecord) -> tuple[bool, Any, float | None]:
    wall_seconds = _elapsed_seconds(record.waited_since, record.waited_until)
    had_previous = _OVERLAP_WAIT_STEP in context.step_timings
    previous_timing = context.step_timings.get(_OVERLAP_WAIT_STEP)
    if wall_seconds is not None:
        record_step_timing(
            context,
            _OVERLAP_WAIT_STEP,
            wall_seconds,
            stage=FlowStage.EXECUTE.value,
            metadata={"start_time": record.waited_since, "end_time": record.waited_until},
        )
    return had_previous, previous_timing, wall_seconds


def _restore_overlap_wait(context: FlowContext, had_previous: bool, previous_timing: Any) -> None:
    if had_previous:
        context.step_timings[_OVERLAP_WAIT_STEP] = previous_timing
    else:
        context.step_timings.pop(_OVERLAP_WAIT_STEP, None)


def _save_admission_record(
    context: FlowContext, record: AdmissionRecord, decision: AdmissionDecision, wait_ended: bool
) -> AdmissionDecision:
    wait_state = _record_overlap_wait(context, record) if wait_ended else None
    if (error := save_admission(context, record.to_dict())) is None:
        if wait_state is not None and wait_state[2] is not None:
            context.log(
                f"Stage 3 admission: overlap wait ended "
                f"({record.waited_since} -> {record.waited_until}, elapsed={wait_state[2]:.2f}s)"
            )
        return decision
    if wait_state is not None:
        _restore_overlap_wait(context, wait_state[0], wait_state[1])
    # why: an admission other worktrees' discovery cannot read would let an overlapping flow through
    return AdmissionDecision(False, reason=f"the admission state could not be recorded: {error}")


def record_admission(context: FlowContext, decision: AdmissionDecision) -> AdmissionDecision:
    previous = AdmissionRecord.from_dict(context.admission)
    if decision.admitted:
        overridden = [conflict.to_dict() for conflict in decision.conflicts] if decision.overridden else None
        wait_ended = previous is not None and previous.blocked and bool(previous.blocked_since)
        now = admission_state.utc_now() if wait_ended else None
        record = admitted_record(overridden, previous, now=now)
        return _save_admission_record(context, record, decision, wait_ended)
    if decision.blocked_by:
        record = blocked_record(previous, decision.blocked_by, admission_state.utc_now())
        return _save_admission_record(context, record, decision, False)
    return decision


def check_admission(
    context: FlowContext,
    run_gh: GhRunner | None = None,
    run_git: GitRunner | None = None,
    process_commands: ProcessCommands | None = None,
) -> AdmissionDecision:
    if context.dry_run:
        return decide_admission(context, run_gh, run_git, process_commands)
    try:
        with admission_lock(context.target_worktree, run_git, report=context.log):
            return record_admission(context, decide_admission(context, run_gh, run_git, process_commands))
    # why: even under --allow-overlap an admission must be recorded under the lock, or discovery could miss it
    except AdmissionLockError as exc:
        return AdmissionDecision(False, reason=f"the admission lock could not be taken: {exc}", refusal_kind=exc.kind)


# why: only the refusal message truncates; the payload and blocked_by keep every overlapping file
MAX_REFUSAL_FILES = 20


def _file_list(files: tuple[str, ...]) -> str:
    shown = ", ".join(files[:MAX_REFUSAL_FILES])
    return f"{shown} and {len(files) - MAX_REFUSAL_FILES} more" if len(files) > MAX_REFUSAL_FILES else shown


def _format_ratchet_collision(conflict: AdmissionConflict) -> str:
    ratchets = _file_list(conflict.ratchet_files)
    if conflict.guarded_files:
        return f"whole-tree ratchet {ratchets} (guarded: {_file_list(conflict.guarded_files)})"
    return f"whole-tree ratchet {ratchets}"


def _format_conflict(conflict: AdmissionConflict) -> str:
    if not conflict.ratchet_files:
        return f"{conflict.label} on {_file_list(conflict.direct_files or conflict.files)}"
    ratchet_part = _format_ratchet_collision(conflict)
    if not conflict.direct_files:
        return f"{conflict.label} via {ratchet_part}"
    return f"{conflict.label} on {_file_list(conflict.direct_files)} and via {ratchet_part}"


def _overlap_class_sentence(conflicts: tuple[AdmissionConflict, ...]) -> str:
    classes = "; ".join(f"{conflict.label} is {conflict.overlap_class}" for conflict in conflicts)
    return f" Overlap class: {classes}."


def _format_overlap_refusal(conflicts: tuple[AdmissionConflict, ...]) -> str:
    overlaps = "; ".join(_format_conflict(conflict) for conflict in conflicts)
    if all(conflict.ratchet_files and not conflict.direct_files for conflict in conflicts):
        return (
            f"Stage 3 refused: blocked by {overlaps}; finish or merge that flow first, or rerun with --allow-overlap."
        )
    return (
        f"Stage 3 refused: the touch set overlaps {overlaps}; finish or merge that flow first, "
        "or rerun with --allow-overlap."
    )


def format_refusal(decision: AdmissionDecision) -> str:
    if decision.conflicts:
        return _format_overlap_refusal(decision.conflicts) + _overlap_class_sentence(decision.conflicts)
    # why: --allow-overlap cannot bypass lock contention, so suggesting it would mislead
    if decision.refusal_kind is not None:
        return (
            f"Stage 3 refused (retryable {decision.refusal_kind}): {decision.reason}; "
            "rerun the flow once the lock holder finishes."
        )
    return f"Stage 3 refused: {decision.reason}; or rerun with --allow-overlap to admit it anyway."


def format_blocker_provenance(decision: AdmissionDecision) -> list[str]:
    return [
        f"Stage 3 admission: blocker {conflict.label}: {conflict.provenance.describe()}."
        for conflict in decision.conflicts
        if conflict.provenance is not None
    ]


def _record_admission_override(context: FlowContext, decision: AdmissionDecision) -> str | None:
    plan_branch = str(context.plan_branch)
    plan_id = plan_branch.removesuffix("/_").rsplit("/", 1)[-1]
    row = {
        "entry_type": ADMISSION_OVERRIDE_KIND,
        "kind": ADMISSION_OVERRIDE_KIND,
        "plan_id": plan_id,
        "plan_branch": plan_branch,
        "intent_id": context.intent_branch or context.intent_data.get("branch"),
        # why: the override row keeps its existing conflict shape for its ledger readers, so classes sit beside it
        "conflicts": [{"flow": conflict.label, "files": list(conflict.files)} for conflict in decision.conflicts],
        "overlap_classes": {conflict.label: conflict.overlap_class for conflict in decision.conflicts},
        "reason": decision.reason,
        "recorded_by": "flow",
        "created_at": utc_now_z(),
    }
    message = f"execute: record the --allow-overlap admission override of {plan_id}"
    return _append_ledger_row(context, plan_branch, "executions.jsonl", row, message)


def _log_superseded(context: FlowContext, decision: AdmissionDecision) -> None:
    for number in decision.superseded_pull_requests:
        context.log(
            f"Stage 3 admission: pull request #{number} is superseded by this flow (--supersedes); "
            "its overlap is ignored."
        )
    # why: a refusal with a reason never saw the open pull requests, so it cannot say a number matched nothing
    if decision.reason is not None:
        return
    for number in sorted(set(context.superseded_pull_requests) - set(decision.superseded_pull_requests)):
        context.log(f"Stage 3 admission: --supersedes #{number} matches no open flow pull request; nothing exempted.")


def _log_admitted(context: FlowContext, decision: AdmissionDecision) -> None:
    if not decision.deferred_overlaps:
        context.log("Stage 3 admission: the touch set overlaps no flow in flight.")
        return
    for line in decision.deferred_overlap_lines():
        context.log(f"Stage 3 admission: {line}.")
    context.log("Stage 3 admission: the deferred overlaps are left to the end-of-flow conflict gate.")


def admission_stage_failure(context: FlowContext, start_time: str) -> StageResult | None:
    previous = context.admission
    decision = check_admission(context)
    _log_superseded(context, decision)
    if decision.admitted and not decision.overridden:
        _log_admitted(context, decision)
        return None
    message = format_refusal(decision)
    for line in format_blocker_provenance(decision):
        context.log(line)
    if context.dry_run:
        context.log(f"Stage 3 (dry run) admission: {message}")
        return None
    if not decision.overridden:
        return _stage_failure(
            context,
            FlowStage.EXECUTE,
            start_time,
            message,
            admission_refused=True,
            dispatched=False,
            **decision.to_payload(),
        )
    if override_already_recorded(context.target_worktree, str(context.plan_branch)):
        context.log(
            f"Stage 3 admitted by --allow-overlap (override already recorded on '{context.plan_branch}'): {message}"
        )
        return None
    write_error = _record_admission_override(context, decision)
    if write_error is not None:
        # why: check_admission already recorded this refused run as admitted
        if save_admission(context, previous) is not None:
            context.log("Stage 3 admission: could not restore the checkpoint's previous admission state.")
        error = f"Stage 3 refused: the --allow-overlap override could not be recorded: {write_error}"
        return _stage_failure(context, FlowStage.EXECUTE, start_time, error, dispatched=False, **decision.to_payload())
    context.log(f"Stage 3 admitted by --allow-overlap (recorded on '{context.plan_branch}'): {message}")
    return None
