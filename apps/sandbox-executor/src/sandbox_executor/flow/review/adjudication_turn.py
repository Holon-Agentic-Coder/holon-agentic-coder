from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review import adjudication, approval_gates, delta_review, records, verdict
from sandbox_executor.flow.review.approval_fingerprint import approval_fingerprint_of, fingerprints_match
from sandbox_executor.flow.review.carried_findings import FindingDisposition, FindingRow, finding_signature
from sandbox_executor.flow.review.delta_review_git import DeltaRepo
from sandbox_executor.flow.review.delta_review_limits import (
    resolve_scoped_review_context_bytes,
    resolve_scoped_review_max_lines,
)
from sandbox_executor.flow.review.delta_review_mode import SCOPED, ReviewMode
from sandbox_executor.flow.review.fixed_run_failures import fixed_run_handover
from sandbox_executor.flow.review.loop_runtime import _LoopRuntime
from sandbox_executor.flow.review.loop_state import _ReviewLoopState

_TURN_KEY = "adjudication_turn"
_ADJUDICATED_KEY = "adjudicated_findings"
_REASON_CHARS = 140
_TURN_REASON_SUFFIX = "adjudication turn"
_CONTAINER_LINES = frozenset(
    f"reviewer container reported ensemble verdict {container_verdict}"
    for container_verdict in (verdict.ConsensusVerdict.CHANGES_REQUESTED, verdict.ConsensusVerdict.PENDING_CI)
)
_GIT_ERRORS = (RuntimeError, OSError, TimeoutError, ValueError)
_SIGNATURE_FIELDS = 4

_Signature = tuple[str, str, int | None, str]


def _signature_of(finding: Any) -> _Signature:
    return finding_signature(finding.severity, finding.path, finding.line, finding.summary)


def _signature_from(value: Any) -> _Signature | None:
    if not isinstance(value, list) or len(value) != _SIGNATURE_FIELDS:
        return None
    severity, path, line, summary = value
    return (str(severity), str(path), line if isinstance(line, int) else None, str(summary))


def _joined(indices: Sequence[int]) -> str:
    return ", ".join(str(index) for index in indices)


def _challenged_indices(reviewers: Sequence[verdict.ReviewerResult], adj: adjudication.Adjudication) -> list[int]:
    suppressed = {_signature_of(row) for row in adj.suppressed}
    return [
        result.index
        for result in reviewers
        if result.status is verdict.ReviewerStatus.COMPLETED
        and result.findings
        and all(_signature_of(finding) in suppressed for finding in result.findings)
    ]


def _blocker_names_challenged(blocker: str, challenged: Sequence[int]) -> bool:
    if blocker in _CONTAINER_LINES:
        return True
    return "unreadable" not in blocker and any(blocker.startswith(f"reviewer {index} ") for index in challenged)


def _loop_can_run_turn(rt: _LoopRuntime, state: _ReviewLoopState) -> bool:
    # why: a turn recorded on the last iteration would end the loop silently instead of halting with the blockers.
    return (
        rt.resolver_enabled
        and not rt.effective_dry_run
        and state.resolved_target is not None
        and not state.is_dirty
        and not state.blocked_on
        and state.iteration < state.last_label
    )


def _no_other_finding(rt: _LoopRuntime, state: _ReviewLoopState, adj: adjudication.Adjudication) -> bool:
    return (
        not adj.actionable
        and not state.carried_rows
        and not state.tests_failed
        and not fixed_run_handover(rt.context, state.iteration, state.last_ci_status)
    )


def _turn_preconditions_hold(
    rt: _LoopRuntime, state: _ReviewLoopState, adj: adjudication.Adjudication, ci_finding: bool
) -> bool:
    every_reviewer_returned = len(state.reviewers) == rt.ensemble_size
    return (
        every_reviewer_returned
        and not ci_finding
        and _loop_can_run_turn(rt, state)
        and _no_other_finding(rt, state, adj)
    )


def _is_clean_kept_reviewer(result: verdict.ReviewerResult) -> bool:
    return approval_gates._is_clean_approved_reviewer(result) and not verdict.role_objections([result])


def _turn_shape(
    state: _ReviewLoopState, adj: adjudication.Adjudication
) -> tuple[list[int], list[verdict.ReviewerResult]] | None:
    challenged = _challenged_indices(state.reviewers, adj)
    kept = [result for result in state.reviewers if result.index not in challenged]
    if not challenged or not kept or not all(_is_clean_kept_reviewer(result) for result in kept):
        return None
    if not all(_blocker_names_challenged(blocker, challenged) for blocker in state.blockers):
        return None
    return challenged, kept


def _challenged_rows(adj: adjudication.Adjudication, challenged: Sequence[int]) -> list[FindingRow]:
    return [row for row in adj.suppressed if set(row.reviewers).intersection(challenged)]


def _adjudicated_signatures(context: FlowContext) -> list[Any]:
    adjudicated = context.review_state.get(_ADJUDICATED_KEY)
    if not isinstance(adjudicated, list):
        adjudicated = context.review_state[_ADJUDICATED_KEY] = []
    return adjudicated


def _addressed_row(row: FindingRow, rejected_history: Mapping[_Signature, FindingDisposition]) -> dict[str, Any]:
    disposition = rejected_history.get(_signature_of(row))
    reason = ((disposition.rejection_reason if disposition else None) or "no reason recorded")[:_REASON_CHARS]
    summary = f"rejected by the resolver ({reason}); uphold only if the code still shows it: {row.summary}"
    return {"id": row.id, "severity": row.severity, "path": row.path, "line": row.line, "summary": summary}


def _record_turn(
    rt: _LoopRuntime,
    state: _ReviewLoopState,
    adj: adjudication.Adjudication,
    challenged: list[int],
    kept: Sequence[verdict.ReviewerResult],
) -> list[FindingRow] | None:
    rows = _challenged_rows(adj, challenged)
    signatures = [list(_signature_of(row)) for row in rows]
    adjudicated = _adjudicated_signatures(rt.context)
    if not rows or any(signature in adjudicated for signature in signatures):
        return None
    # why: recorded at turn start, so a finding is adjudicated at most once even when the turn is dropped later.
    adjudicated.extend(signatures)
    head = state.reviewed_head_sha
    rt.context.review_state[_TURN_KEY] = {
        "challenged": challenged,
        "kept": [records._reviewer_summary(result) for result in kept],
        "signatures": signatures,
        "head": head,
        "fingerprint": approval_fingerprint_of(rt.repo_dir, head, state.effective_base_branch),
        "dispatched_head": None,
    }
    return rows


def _begin_turn(rt: _LoopRuntime, state: _ReviewLoopState, adj: adjudication.Adjudication, ci_finding: bool) -> bool:
    shape = _turn_shape(state, adj) if _turn_preconditions_hold(rt, state, adj, ci_finding) else None
    rows = _record_turn(rt, state, adj, *shape) if shape else None
    if not shape or not rows:
        return False
    challenged, kept = shape
    delta_review.record_addressed_findings(rt.context, [_addressed_row(row, state.rejected_history) for row in rows])
    ids = ", ".join(dict.fromkeys(row.id for row in rows))
    rt.context.log(
        f"[Review Loop] Adjudication turn after iteration {state.iteration}: reviewer(s) {_joined(challenged)} raised "
        f"only finding(s) the resolver already rejected ({ids}); re-running only them, keeping the approvals of "
        f"reviewer(s) {_joined([result.index for result in kept])}."
    )
    return True


def _pending_turn(context: FlowContext) -> dict[str, Any] | None:
    turn = context.review_state.get(_TURN_KEY)
    challenged = turn.get("challenged") if isinstance(turn, dict) else None
    if isinstance(challenged, list) and challenged and all(type(index) is int for index in challenged):
        return turn if isinstance(turn, dict) else None
    context.review_state.pop(_TURN_KEY, None)
    return None


def _turn_diff_unchanged(rt: _LoopRuntime, state: _ReviewLoopState, turn: Mapping[str, Any]) -> bool:
    head = state.reviewed_head_sha
    if head and head == turn.get("head"):
        return True
    recorded = turn.get("fingerprint")
    current = approval_fingerprint_of(rt.repo_dir, head, state.effective_base_branch)
    return isinstance(recorded, str) and fingerprints_match(recorded, current)


def _turn_recheck(rt: _LoopRuntime, head: str) -> ReviewMode | None:
    finding_paths = delta_review._finding_paths(delta_review.delta_state_of(rt.context))
    limit = resolve_scoped_review_max_lines()
    if not finding_paths or limit == 0:
        return None
    target_branch = str(rt.context.intent_data.get("target_branch") or "main")
    try:
        base = delta_review._pull_request_base(rt.repo_dir, target_branch, head)
        git = DeltaRepo(rt.repo_dir)
        paths = git.changed_paths(base, head, finding_paths)
        lines = git.changed_line_count(base, head, paths) if paths else None
    except _GIT_ERRORS:
        return None
    if lines is None or lines > limit:
        return None
    reason = f"unchanged diff; recheck {len(paths)} finding file(s), {lines} lines; {_TURN_REASON_SUFFIX}"
    context_bytes = resolve_scoped_review_context_bytes()
    return ReviewMode(SCOPED, reason, head, base, tuple(paths), lines, context_bytes)


def _turn_pass_size(rt: _LoopRuntime, state: _ReviewLoopState, head: str) -> int:
    turn = _pending_turn(rt.context)
    if turn is None:
        return rt.ensemble_size
    if not _turn_diff_unchanged(rt, state, turn):
        rt.context.review_state.pop(_TURN_KEY, None)
        rt.context.log("[Review Loop] Adjudication turn dropped: the reviewed diff moved; the full ensemble runs.")
        return rt.ensemble_size
    # why: the turn bypasses SCOPED_CHAIN_LIMIT; it rechecks only the finding files from the merge base, once.
    recheck = _turn_recheck(rt, head)
    if recheck is not None:
        delta_review.set_forwarded(rt.context, recheck)
    turn["dispatched_head"] = head
    return len(turn["challenged"])


def _begin_pass(rt: _LoopRuntime, state: _ReviewLoopState) -> tuple[int, tuple[str, str]]:
    head = state.reviewed_head_sha or ""
    size = _turn_pass_size(rt, state, head)
    delta_review.begin_review_pass(rt.context, rt.repo_dir, head, state.iteration)
    return size, adjudication._augment_pr_text_with_rejected(rt.pr_text, tuple(state.rejected_history.values()))


def _merge_turn_reviewers(
    turn: Mapping[str, Any], rerun: Sequence[verdict.ReviewerResult]
) -> list[verdict.ReviewerResult]:
    challenged = turn["challenged"]
    raw = turn.get("kept")
    summaries = raw if isinstance(raw, list) else []
    restored = [records.reviewer_from_summary(item) if isinstance(item, Mapping) else None for item in summaries]
    kept = [result for result in restored if result is not None]
    # why: a partial merge returns the re-run list alone, so the verdict count blocker halts instead of approving.
    if len(rerun) != len(challenged) or not kept or len(kept) != len(summaries):
        return list(rerun)
    ordered = sorted(rerun, key=lambda result: result.index)
    mapped = [dataclasses.replace(result, index=index) for index, result in zip(challenged, ordered, strict=True)]
    return sorted([*kept, *mapped], key=lambda result: result.index)


def _settle_turn(context: FlowContext, state: _ReviewLoopState, turn: Mapping[str, Any]) -> None:
    rerun = state.reviewers
    state.reviewers = _merge_turn_reviewers(turn, rerun)
    raw = turn.get("signatures")
    signatures = [sig for sig in map(_signature_from, raw if isinstance(raw, list) else []) if sig is not None]
    raised = {_signature_of(finding) for result in rerun for finding in result.findings}
    upheld = [signature for signature in signatures if signature in raised]
    for signature in upheld:
        state.rejected_history.pop(signature, None)
    kept = _joined([result.index for result in state.reviewers if result.index not in turn["challenged"]])
    outcome = (
        f"upheld {len(upheld)} finding(s), sent to the resolver; closed {len(signatures) - len(upheld)} finding(s)."
        if upheld
        else f"closed the finding(s); consensus is recomputed with the kept approvals of reviewer(s) {kept}."
    )
    context.log(f"[Review Loop] Adjudication turn at iteration {state.iteration} {outcome}")


def _settle_and_adjudicate(context: FlowContext, state: _ReviewLoopState) -> adjudication.Adjudication:
    turn = context.review_state.pop(_TURN_KEY, None)
    head = state.reviewed_head_sha
    if isinstance(turn, dict) and head and turn.get("dispatched_head") == head:
        _settle_turn(context, state, turn)
    return adjudication._filter_adjudicated_findings(state.reviewers, state.rejected_history)
