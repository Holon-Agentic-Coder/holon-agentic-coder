from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_failure_detail import parse_run_id
from sandbox_executor.flow.review import records
from sandbox_executor.flow.review.acceptance_gate import acceptance_gate_blockers
from sandbox_executor.flow.review.approval_coverage import approval_covers
from sandbox_executor.flow.review.approval_fingerprint import _INTENT_REVISION_KEY, approval_fingerprint_of
from sandbox_executor.flow.review.approval_revision import (
    _PASS_INTENT_REVISION_KEY,
    _REUSED_INTENT_REVISION_KEY,
    _approval_counts,
    _prompt_intent_revision,
)
from sandbox_executor.flow.review.recorded_test_blockers import recorded_test_blockers
from sandbox_executor.flow.review.scope_gate import scope_gate_blockers
from sandbox_executor.flow.review.verdict import decide_returned_consensus
from sandbox_executor.review_ensemble import ConsensusVerdict, ReviewerResult, ReviewerStatus, ReviewerVerdict

GREEN, RED, PENDING, UNKNOWN = "green", "red", "pending", "unknown"
PIPELINE_STATES = frozenset({GREEN, RED, PENDING, UNKNOWN})
DIFF, PIPELINE = "diff", "pipeline"
APPROVED_REVIEWERS = "approved_reviewers"


@dataclass(frozen=True)
class DiffGate:
    approved: bool
    reviewed_head: str
    fingerprint: str | None = None
    base_branch: str | None = None
    iteration: int = 0
    mode: str = "full"
    verdicts: tuple[str, ...] = ()
    intent_revision: str | None = None

    def to_dict(self) -> dict[str, Any]:
        record = {**asdict(self), "verdicts": list(self.verdicts)}
        # why: a gate that saw no amendment row keeps the record shape it had before revisions were stored
        if self.intent_revision is None:
            del record[_INTENT_REVISION_KEY]
        return record

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DiffGate:
        return cls(
            approved=data.get("approved") is True,
            reviewed_head=str(data.get("reviewed_head") or ""),
            fingerprint=data.get("fingerprint") or None,
            base_branch=data.get("base_branch") or None,
            iteration=int(data.get("iteration") or 0),
            mode=str(data.get("mode") or "full"),
            verdicts=tuple(str(v) for v in data.get("verdicts") or ()),
            intent_revision=data.get(_INTENT_REVISION_KEY) or None,
        )


@dataclass(frozen=True)
class PipelineGate:
    head_sha: str
    state: str = UNKNOWN
    run_ids: tuple[str, ...] = ()
    classification: str | None = None
    source: str = "stage4"

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "run_ids": list(self.run_ids)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PipelineGate:
        state = str(data.get("state") or UNKNOWN)
        return cls(
            head_sha=str(data.get("head_sha") or ""),
            state=state if state in PIPELINE_STATES else UNKNOWN,
            run_ids=tuple(str(r) for r in data.get("run_ids") or ()),
            classification=data.get("classification") or None,
            source=str(data.get("source") or "stage4"),
        )


@dataclass(frozen=True)
class IterationGates:
    head: str
    iteration: int
    reviewers: Sequence[ReviewerResult]
    ensemble_size: int
    mergeable: bool | None
    blockers: Sequence[str]
    ci_green: bool | None
    ci_status: Mapping[str, Any] = field(default_factory=dict)
    base_branch: str | None = None
    fingerprint_of: Callable[[str], str | None] | None = None
    mode: str = "full"


def pipeline_state_of(ci_green: bool | None, ci_status: Mapping[str, Any]) -> str:
    if ci_green is not None:
        return GREEN if ci_green else RED
    # why: the fast probe leaves ci_green None unless CI failed, so the pipeline gate never waits on the reviewers
    if ci_status.get("pending", 0):
        return PENDING
    return GREEN if ci_status.get("all_passed") is True else UNKNOWN


def _gates(context: FlowContext) -> dict[str, Any]:
    gates = context.review_state.get("gates")
    if not isinstance(gates, dict):
        gates = context.review_state["gates"] = {}
    return gates


def record_diff_gate(context: FlowContext, gate: DiffGate) -> None:
    _gates(context)[DIFF] = gate.to_dict()
    if not gate.approved:
        context.review_state.pop(APPROVED_REVIEWERS, None)


def record_pipeline_gate(context: FlowContext, gate: PipelineGate) -> None:
    _gates(context)[PIPELINE] = gate.to_dict()


def _gate_record(context: FlowContext, name: str) -> Mapping[str, Any] | None:
    gates = context.review_state.get("gates")
    record = gates.get(name) if isinstance(gates, dict) else None
    return record if isinstance(record, Mapping) else None


def diff_gate_of(context: FlowContext) -> DiffGate | None:
    record = _gate_record(context, DIFF)
    return DiffGate.from_dict(record) if record is not None and record.get("reviewed_head") else None


def pipeline_gate_of(context: FlowContext) -> PipelineGate | None:
    record = _gate_record(context, PIPELINE)
    return PipelineGate.from_dict(record) if record is not None and record.get("head_sha") else None


def diff_gate_holds(context: FlowContext, repo_dir: str, head: str | None) -> bool:
    gate = diff_gate_of(context)
    if gate is None or not gate.approved or not head:
        return False
    if _approval_counts(context, repo_dir, head, gate.to_dict(), approval_fingerprint_of).counts:
        return True
    return approval_covers(context, repo_dir, head).covers


def pipeline_gate_holds(context: FlowContext, head: str | None) -> bool:
    gate = pipeline_gate_of(context)
    return gate is not None and bool(head) and gate.state == GREEN and gate.head_sha == head


def mark_pipeline_red(context: FlowContext, head_sha: str, failed_runs: Sequence[Mapping[str, Any]]) -> None:
    run_ids = tuple(str(run.get("run_id")) for run in failed_runs if run.get("run_id"))
    record_pipeline_gate(context, PipelineGate(head_sha, RED, run_ids, source="merged_head"))


def gates_summary(context: FlowContext) -> dict[str, Any]:
    diff, pipeline = diff_gate_of(context), pipeline_gate_of(context)
    return {DIFF: diff.to_dict() if diff else None, PIPELINE: pipeline.to_dict() if pipeline else None}


def _run_ids(ci_status: Mapping[str, Any], state: str) -> tuple[str, ...]:
    checks = [c for c in ci_status.get("checks") or [] if isinstance(c, Mapping)]
    ids = (parse_run_id(c.get("link")) for c in checks if state != RED or c.get("bucket") == "fail")
    return tuple(dict.fromkeys(i for i in ids if i))


def _is_clean_approved_reviewer(reviewer: ReviewerResult) -> bool:
    return (
        reviewer.status is ReviewerStatus.COMPLETED
        and reviewer.verdict is ReviewerVerdict.APPROVED
        and reviewer.counts.total == 0
        and not reviewer.findings
    )


def reusable_approved_reviewers(
    context: FlowContext, repo_dir: str, head: str | None, ensemble_size: int
) -> list[ReviewerResult] | None:
    if ensemble_size < 1 or not diff_gate_holds(context, repo_dir, head):
        return None
    raw = context.review_state.get(APPROVED_REVIEWERS)
    if not isinstance(raw, list) or len(raw) != ensemble_size:
        return None
    restored: list[ReviewerResult] = []
    for item in raw:
        reviewer = records.reviewer_from_summary(item)
        if reviewer is None or not _is_clean_approved_reviewer(reviewer):
            return None
        restored.append(reviewer)
    if len({r.index for r in restored}) != ensemble_size:
        return None
    if decide_returned_consensus(restored, ensemble_size, True, True, ()) is not ConsensusVerdict.APPROVED:
        return None
    gate = diff_gate_of(context)
    context.review_state[_REUSED_INTENT_REVISION_KEY] = {"stored": gate.intent_revision if gate else None}
    context.review_state.pop(_PASS_INTENT_REVISION_KEY, None)
    return restored


def _iteration_blockers(facts: IterationGates, context: FlowContext) -> list[str]:
    acceptance = [
        *acceptance_gate_blockers(context, context.target_worktree),
        *recorded_test_blockers(context, facts.head, facts.ci_green, facts.ci_status),
    ]
    for blocker in acceptance:
        context.log(f"[Review Loop] Acceptance gate blocker: {blocker}")
    scope = scope_gate_blockers(context, context.target_worktree, facts.head, base_branch=facts.base_branch)
    for blocker in scope:
        context.log(f"[Review Loop] Scope gate blocker: {blocker}")
    return list(dict.fromkeys([*facts.blockers, *acceptance, *scope]))


def _gate_intent_revision(context: FlowContext, head: str, reused: Any, captured: Any) -> dict[str, str]:
    if isinstance(reused, Mapping) and "stored" in reused:
        stored = reused["stored"]
        return {_INTENT_REVISION_KEY: stored} if isinstance(stored, str) and stored else {}
    pass_revision = captured if isinstance(captured, str) and captured else None
    return _prompt_intent_revision(context, context.target_worktree, head, pass_revision)


def record_iteration_gates(context: FlowContext, facts: IterationGates, verdict: ConsensusVerdict | None) -> None:
    # why: decide_consensus treats any ci_green but True as not approved, so True judges the reviewers alone
    diff_verdict = decide_returned_consensus(
        facts.reviewers, facts.ensemble_size, facts.mergeable, True, _iteration_blockers(facts, context)
    )
    diff_ok = diff_verdict is ConsensusVerdict.APPROVED
    reused = context.review_state.pop(_REUSED_INTENT_REVISION_KEY, None)
    captured = context.review_state.pop(_PASS_INTENT_REVISION_KEY, None) if diff_ok else None
    fingerprint = facts.fingerprint_of(facts.head) if diff_ok and facts.fingerprint_of else None
    verdicts = tuple(str(r.verdict) for r in facts.reviewers)
    gate = DiffGate(diff_ok, facts.head, fingerprint, facts.base_branch, facts.iteration, facts.mode, verdicts)
    if diff_ok:
        gate = replace(gate, **_gate_intent_revision(context, facts.head, reused, captured))
    record_diff_gate(context, gate)
    if diff_ok:
        context.review_state[APPROVED_REVIEWERS] = [records._reviewer_summary(r) for r in facts.reviewers]
    else:
        context.review_state.pop(APPROVED_REVIEWERS, None)
    state = pipeline_state_of(facts.ci_green, facts.ci_status)
    record_pipeline_gate(context, PipelineGate(facts.head, state, _run_ids(facts.ci_status, state)))
    if diff_ok and state == GREEN and verdict is not ConsensusVerdict.APPROVED:
        context.log(
            f"[Review Loop] Gate drift at iteration {facts.iteration}: both gates hold but verdict is {verdict}."
        )
