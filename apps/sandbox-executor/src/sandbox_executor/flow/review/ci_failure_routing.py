from __future__ import annotations

import os
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_failure_detail import DetailLookup, parse_run_id
from sandbox_executor.flow.github.ci_head_checks import CANCELLED_CONCLUSIONS, PASSING_CONCLUSIONS, PENDING_STATUSES
from sandbox_executor.flow.review.approval_gates import RED, PipelineGate, pipeline_gate_of, record_pipeline_gate
from sandbox_executor.flow.review.ci_timing_finding import MAX_JOBS_DESCRIBED
from sandbox_executor.ledger import generate_action_id
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.review_accounting import count_accounting, count_ci_noise_churn

NOISE_TIMING, NOISE_INFRA, NOISE_CANCELLED, DEFECT = "noise_timing", "noise_infra", "noise_cancelled", "defect"
_NOISE_OFF_SLICE = "noise_off_slice"
MAIN_BASELINE = "main-baseline-failing"
NOISE_CLASSES = frozenset({NOISE_TIMING, NOISE_INFRA, NOISE_CANCELLED, _NOISE_OFF_SLICE})
RERUN, RESOLVE = "rerun", "resolve"
BLOCK = "block"
INFRA_CONCLUSIONS = frozenset({"startup_failure", "timed_out"})
INFRA_STEP_PREFIXES = ("Set up job", "Checkout", "Install uv", "Set up Python", "Post ", "Complete job")
CI_NOISE_RERUNS = 1
_NOISE_RERUN_LIMITS = {
    NOISE_TIMING: CI_NOISE_RERUNS,
    NOISE_INFRA: 2,
    NOISE_CANCELLED: 3,
    _NOISE_OFF_SLICE: CI_NOISE_RERUNS,
}
CLASS_LABELS = {
    NOISE_TIMING: "timing gate",
    NOISE_INFRA: "runner failure",
    NOISE_CANCELLED: "cancelled run",
    _NOISE_OFF_SLICE: "off-slice flake",
}


@dataclass(frozen=True)
class FailedRun:
    name: str
    run_id: str | None
    conclusion: str


_ClassifiedRun = tuple[FailedRun, str]


@dataclass(frozen=True)
class _RoutedDecision:
    head: str
    cls: str
    decision: str
    reason: str = ""


def _failed_runs_from_status(ci_status: Mapping[str, Any]) -> list[FailedRun]:
    runs = []
    for check in ci_status.get("checks") or []:
        bucket = str(check.get("bucket") or "").lower() if isinstance(check, Mapping) else ""
        if bucket in ("fail", "cancel"):
            conclusion = "cancelled" if bucket == "cancel" else str(check.get("state") or "failure").lower()
            runs.append(FailedRun(str(check.get("name") or ""), parse_run_id(check.get("link")), conclusion))
    return runs


def failed_runs_from_record(record: Mapping[str, Any]) -> list[FailedRun]:
    settled = PASSING_CONCLUSIONS | PENDING_STATUSES
    runs = [run for run in record.get("runs") or [] if str(run.get("conclusion")) not in settled]
    return [
        FailedRun(
            str(run.get("name") or ""), str(run["run_id"]) if run.get("run_id") else None, str(run.get("conclusion"))
        )
        for run in runs
    ]


def _run_class(run: FailedRun, lookup: DetailLookup) -> str:
    if run.conclusion in INFRA_CONCLUSIONS:
        return NOISE_INFRA
    detail = lookup({"name": run.name, "link": f"/actions/runs/{run.run_id}"})
    if not detail:
        return DEFECT
    steps = [str(step) for step in detail.get("failed_steps") or []]
    if detail.get("timing_gate"):
        return NOISE_TIMING
    return NOISE_INFRA if steps and all(step.startswith(INFRA_STEP_PREFIXES) for step in steps) else DEFECT


def classify_ci_failure(runs: Sequence[FailedRun], lookup: DetailLookup) -> str:
    # why: fail safe: an unknown, unreadable or mixed failure is a defect, so noise is never assumed
    if not runs or len(runs) > MAX_JOBS_DESCRIBED or any(run.run_id is None for run in runs):
        return DEFECT
    if all(run.conclusion in CANCELLED_CONCLUSIONS for run in runs):
        return NOISE_CANCELLED
    classes = {_run_class(run, lookup) for run in runs}
    return classes.pop() if len(classes) == 1 else DEFECT


def _classes_by_run(runs: Sequence[FailedRun], lookup: DetailLookup) -> list[_ClassifiedRun]:
    # why: fail safe as classify_ci_failure is: too many or unidentified runs are never assumed noise
    if len(runs) > MAX_JOBS_DESCRIBED or any(run.run_id is None for run in runs):
        return [(run, DEFECT) for run in runs]
    return [(run, classify_ci_failure([run], lookup)) for run in runs]


def _noise_routing_class(classes: Sequence[_ClassifiedRun]) -> str:
    kinds = {cls for _run, cls in classes}
    return min(kinds) if kinds and kinds <= NOISE_CLASSES else DEFECT


def _routing_state(context: FlowContext) -> dict[str, Any]:
    # why: the rerun budget lives in the checkpointed review_state, so a resume never reruns twice
    state = context.review_state.get("ci_routing")
    if not isinstance(state, dict):
        state = context.review_state["ci_routing"] = {}
    return state


def _reruns_spent(context: FlowContext, head: str, run_id: str) -> int:
    spent = (_routing_state(context).get("reruns") or {}).get(head) or {}
    count = spent.get(run_id) if isinstance(spent, Mapping) else None
    return count if isinstance(count, int) else 0


def note_rerun(context: FlowContext, head: str, run_ids: Iterable[str]) -> None:
    reruns = _routing_state(context).setdefault("reruns", {})
    spent = reruns.setdefault(head, {})
    for run_id in run_ids:
        count = _reruns_spent(context, head, run_id) + 1
        spent[run_id] = count
        count_accounting(context, "pipeline_reruns", event=f"rerun:{head}:{run_id}:{count}")


def route_failure(context: FlowContext, head: str, cls: str, runs: Sequence[FailedRun]) -> str:
    if cls == MAIN_BASELINE:
        return BLOCK
    run_ids = list(dict.fromkeys(run.run_id for run in runs if run.run_id))
    if cls not in NOISE_CLASSES or not run_ids or not head:
        return RESOLVE
    limit = _NOISE_RERUN_LIMITS.get(cls, CI_NOISE_RERUNS)
    return RERUN if all(_reruns_spent(context, head, run_id) < limit for run_id in run_ids) else RESOLVE


def _last_routing(context: FlowContext) -> dict[str, Any] | None:
    last = _routing_state(context).get("last")
    return last if isinstance(last, dict) else None


def _routing_of_red_head(context: FlowContext, head: str | None) -> tuple[dict[str, Any], PipelineGate] | None:
    last, gate = _last_routing(context), pipeline_gate_of(context)
    if last and gate is not None and gate.state == RED and head and gate.head_sha == head == last.get("head_sha"):
        return last, gate
    return None


def apply_last_classification(context: FlowContext, head: str | None) -> None:
    if routed := _routing_of_red_head(context, head):
        last, gate = routed
        record_pipeline_gate(context, replace(gate, classification=str(last.get("classification"))))


def baseline_block_of(context: FlowContext, head: str | None) -> dict[str, Any] | None:
    routed = _routing_of_red_head(context, head)
    if routed is None or routed[0].get("decision") != BLOCK:
        return None
    # why: checkpoints written before a stop recorded its reason knew only this one
    return {"head_sha": head, "finding_ids": [], "reason": routed[0].get("reason") or MAIN_BASELINE}


def retire_baseline_block(context: FlowContext) -> None:
    # why: a block is judged anew on every pass, so one that was not judged again must not halt a later pass
    last = _last_routing(context)
    if last and last.get("decision") == BLOCK:
        del _routing_state(context)["last"]


def _routing_row(context: FlowContext, last: Mapping[str, Any]) -> dict[str, Any]:
    head, cls, decision = last["head_sha"], last["classification"], last["decision"]
    return {
        "action_id": generate_action_id("ACT-CIROUTE"),
        "execution_id": f"REV-CIROUTE-{int(datetime.now(UTC).timestamp())}",
        "action": f"ci_failure_routing for {context.execution_branch}: {cls} on {head} -> {decision}",
        "category": "code",
        "target": str(context.execution_branch or ""),
        "outcome": "failure",
        "entry_type": "action",
        "action_origin": "pr_review",
        "labels": ["review", "ci-failure-routing", cls],
        "ci_failure_routing": dict(last),
        "created_at": utc_now_z(),
    }


def _record_decision(context: FlowContext, routed: _RoutedDecision, runs: Sequence[FailedRun]) -> dict[str, Any]:
    # why: records imports review_report, so a module-level import would cycle
    from sandbox_executor.flow.review.records import record_review_action

    head, cls, decision = routed.head, routed.cls, routed.decision
    run_ids = list(dict.fromkeys(run.run_id for run in runs if run.run_id))
    spent = max((_reruns_spent(context, head, run_id) for run_id in run_ids), default=0)
    last = {"head_sha": head, "classification": cls, "decision": decision, "run_ids": run_ids, "reruns": spent}
    if routed.reason:
        last["reason"] = routed.reason
    _routing_state(context)["last"] = last
    if decision == RERUN and cls in NOISE_CLASSES:
        count_ci_noise_churn(context, head, f"{','.join(sorted(run_ids))}:{spent}")
    apply_last_classification(context, head)
    ledger_path = os.path.join(context.target_worktree, "holon-knowledge", "ledger", "executions.jsonl")
    row = record_review_action(context, ledger_path, _routing_row(context, last))
    last["action_id"] = (row or {}).get("action_id")
    return last


def record_routing(
    context: FlowContext, head: str, cls: str, decision: str, runs: Sequence[FailedRun]
) -> dict[str, Any]:
    return _record_decision(context, _RoutedDecision(head, cls, decision), runs)
