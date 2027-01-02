from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from sandbox_executor.flow.github.ci_wait import CiWaitResult
from sandbox_executor.flow.review import carried_findings, posting, records, verdict
from sandbox_executor.flow.review.resolver_normalize import landed_dispositions
from sandbox_executor.resolver_evidence import OPEN
from sandbox_executor.review_convergence import ci_finding_signature
from sandbox_executor.review_finding_outcomes import answers_not_asked_again, rejected_as, undisposed_findings

__all__ = ["rejected_as", "undisposed_findings"]

_FindingSig = tuple[str, str, int | None, str]


@dataclass
class _ReviewLoopState:
    first_label: int
    last_label: int
    budget: int
    iteration: int
    review_target: str = ""
    target_branch: str = "main"
    consensus_reached: bool = False
    ensemble_verdict: verdict.ConsensusVerdict | None = None
    blockers: list[str] = field(default_factory=list)
    finding_ids: list[str] = field(default_factory=list)
    severity: str = "clean"
    reviewers: list[verdict.ReviewerResult] = field(default_factory=list)
    resolved_target: carried_findings.ReviewTarget | None = None
    last_ci_status: dict[str, Any] = field(default_factory=dict)
    ci_wait: CiWaitResult | None = None
    tests_failed: bool = False
    tests_not_measured: bool = False
    last_mergeability: dict[str, Any] = field(default_factory=dict)
    is_dirty: bool = False
    missing_ref: bool = False
    mergeability_note: str | None = None
    last_trailers_str: str = ""
    last_trailers_dict: dict[str, Any] = field(default_factory=dict)
    pr_res: dict[str, Any] = field(default_factory=dict)
    pr_allowed: bool = True
    pr_refusal_error: str | None = None
    infra_error: str | None = None
    resolver_error: str | None = None
    blocked_on: dict[str, Any] | None = None
    carried_block: str = ""
    carried_head_changed: bool = False
    carried_failed: bool = False
    budget_breach: dict[str, Any] | None = None
    no_convergence: bool = False
    finding_action_ids: dict[str, str] = field(default_factory=dict)
    recorded_disposition_keys: set[_FindingSig] = field(default_factory=set)
    rejected_history: dict[_FindingSig, carried_findings.FindingDisposition] = field(default_factory=dict)
    all_dispositions: list[carried_findings.FindingDisposition] = field(default_factory=list)
    pending_dispositions: tuple[carried_findings.FindingDisposition, ...] = ()
    open_dispositions: dict[_FindingSig, carried_findings.FindingDisposition] = field(default_factory=dict)
    carried_rows: list[carried_findings.FindingRow] = field(default_factory=list)
    iter_findings: list[carried_findings.FindingRow] = field(default_factory=list)
    prev_finding_sigs: frozenset[_FindingSig] = frozenset()
    prev_head_sha: str = ""
    prev_change_key: str = ""
    unchanged_streak: int = 0
    suppressed_ledger_records: int = 0
    iteration_summaries: list[str] = field(default_factory=list)
    acceptance_record: dict[str, Any] | None = None
    acceptance_unmet: tuple[tuple[str, str], ...] = ()
    acceptance_failure: str | None = None

    @classmethod
    def create(
        cls,
        first_iteration: int,
        max_iterations: int,
        tests_failed: bool,
        *,
        review_target: str = "",
        target_branch: str = "main",
    ) -> _ReviewLoopState:
        first_label, budget = max(1, first_iteration), max(1, max_iterations)
        return cls(
            first_label,
            first_label + budget - 1,
            budget,
            first_label - 1,
            review_target,
            target_branch,
            tests_failed=tests_failed,
        )

    @property
    def passes(self) -> int:
        return self.iteration - self.first_label + 1

    @property
    def halted_before_loop(self) -> bool:
        return bool(self.pr_refusal_error or self.infra_error or self.resolver_error or self.blocked_on)

    @property
    def reviewed_head_sha(self) -> str | None:
        return self.resolved_target.head_sha if self.resolved_target else None

    @property
    def effective_base_branch(self) -> str:
        return (self.resolved_target.base_branch if self.resolved_target else None) or self.target_branch


class _DiffVerdictOutcome(NamedTuple):
    immediate_refusal: str | None
    log_message: str


class _IterationFindings(NamedTuple):
    finding_ids: list[str]
    infra_ids: list[str]
    severity: str
    findings_context: str


class _IterationExit(NamedTuple):
    should_break: bool
    log_message: str = ""
    clear_scope_paths: bool = False


class _ResolverTransition(NamedTuple):
    rejected_now: list[carried_findings.FindingDisposition]
    to_record: tuple[carried_findings.FindingDisposition, ...]
    pushed_head: str | None


def _apply_diff_verdict(
    state: _ReviewLoopState, diff_verdict: str, diff_detail: str, review_target: str
) -> _DiffVerdictOutcome:
    if str(diff_verdict) == "empty":
        err = f"Refusing to create or update a PR for '{review_target}': {diff_detail}."
        return _DiffVerdictOutcome(err, f"[Review Loop] {err}")
    if str(diff_verdict) == "unverified":
        reason = f"could not verify the execution diff ({diff_detail})"
        state.pr_refusal_error = f"Refusing to create or update a PR for '{review_target}': {reason}."
        state.pr_res, state.pr_allowed = {"success": False, "skipped": True, "reason": "diff_unverified"}, False
        return _DiffVerdictOutcome(None, f"[Review Loop] Skipping PR creation: {reason}.")
    return _DiffVerdictOutcome(None, f"[Review Loop] Empty-diff guard passed for '{review_target}': {diff_detail}.")


def _format_missing_ref_note(mergeability: Mapping[str, Any], review_target: str, target_branch: str) -> str:
    ref = (mergeability.get("diagnostics") or {}).get("missing_ref") or review_target
    return f"cannot evaluate mergeability for ref {ref} against {target_branch}: ref could not be resolved to a commit."


def _apply_mergeability(
    state: _ReviewLoopState,
    resolved_target: carried_findings.ReviewTarget | None,
    mergeability: dict[str, Any],
    is_dirty: bool,
    sync_err: str | None,
) -> None:
    state.resolved_target, state.last_mergeability, state.is_dirty = resolved_target, mergeability, is_dirty
    state.infra_error = state.infra_error or sync_err
    state.missing_ref = mergeability.get("merge_state_status") == "MISSING_REF"
    state.mergeability_note = (
        _format_missing_ref_note(mergeability, state.review_target, state.target_branch) if state.missing_ref else None
    )


def _collect_iteration_findings(state: _ReviewLoopState, ci_finding: bool) -> _IterationFindings:
    infra_flags = [
        (f"FIND-{k}-{state.iteration:03d}", v)
        for k, v in (("DIRTY", state.is_dirty), ("REF", state.missing_ref), ("CI", ci_finding))
    ]
    finding_ids = [fid for fid, present in infra_flags if present]
    infra_ids = list(finding_ids)
    severity = max(
        ["critical" if state.is_dirty else "clean", "important" if (state.missing_ref or ci_finding) else "clean"]
        + [f.severity for r in state.reviewers for f in r.findings],
        key=lambda value: records._SEVERITY_RANK.get(value, 0),
    )
    for result in state.reviewers:
        finding_ids.extend(records._reviewer_finding_ids(result, state.iteration))
    parts = [p for p in (f"Findings detected: {finding_ids}", state.mergeability_note, state.infra_error) if p]
    state.finding_ids, state.severity = finding_ids, severity
    return _IterationFindings(finding_ids, infra_ids, severity, "; ".join(parts))


def _pre_verdict_exit(state: _ReviewLoopState) -> _IterationExit | None:
    if state.missing_ref:
        return _IterationExit(
            True, "[Review Loop] Halting review loop without consensus: mergeability could not be evaluated."
        )
    if state.tests_not_measured:
        return _IterationExit(True, "[Review Loop] Halting review loop without consensus: test results not measured.")
    if state.ensemble_verdict is verdict.ConsensusVerdict.APPROVED:
        return _evaluate_approved_exit(state)
    return None


def _budget_breach_exit(state: _ReviewLoopState, iteration_timer: Any) -> _IterationExit:
    breach = iteration_timer.breach()
    state.budget_breach = {
        "stage": "review",
        "budget_name": "review_iteration",
        "budget_seconds": breach.budget_seconds,
        "elapsed_seconds": round(breach.elapsed_seconds, 3),
        "iteration": state.iteration,
    }
    return _IterationExit(
        True, f"[Review Loop] Stopping: iteration {state.iteration} exceeded its {breach.describe()}."
    )


def _evaluate_iteration_exit(
    state: _ReviewLoopState, iteration_breached: bool, iteration_timer: Any, effective_dry_run: bool
) -> _IterationExit:
    pre_exit = _pre_verdict_exit(state)
    if pre_exit is not None:
        return pre_exit
    if iteration_breached:
        return _budget_breach_exit(state, iteration_timer)
    if effective_dry_run:
        return _IterationExit(True, "[Review Loop] Dry run: no reviewer was dispatched; stopping after one iteration.")
    continuable = (verdict.ConsensusVerdict.CHANGES_REQUESTED, verdict.ConsensusVerdict.PENDING_CI)
    if state.ensemble_verdict not in continuable:
        v = state.ensemble_verdict or verdict.ConsensusVerdict.FAILED
        return _IterationExit(True, f"[Review Loop] Halting review loop at iteration {state.iteration}: verdict {v}.")
    return _IterationExit(False)


def _evaluate_approved_exit(state: _ReviewLoopState) -> _IterationExit:
    open_carried = carried_findings.undisposed(state.carried_rows, state.pending_dispositions)
    if open_carried:
        state.carried_block = carried_findings.carried_blocker(open_carried)
        state.blockers.append(state.carried_block)
        state.ensemble_verdict = verdict.ConsensusVerdict.CHANGES_REQUESTED
        return _IterationExit(
            True, f"[Review Loop] Consensus blocked at iteration {state.iteration}: {state.carried_block}."
        )
    state.consensus_reached = True
    return _IterationExit(True, f"[Review Loop] Consensus approval reached at iteration {state.iteration}.", True)


def _advance_convergence_streak(
    state: _ReviewLoopState, to_resolve: Sequence[carried_findings.FindingRow], change_key: str = ""
) -> bool:
    sigs = frozenset(ci_finding_signature(f.severity, f.path, f.line, f.summary) for f in to_resolve)
    sha = state.reviewed_head_sha or ""
    head_unchanged = change_key == state.prev_change_key if change_key else sha == state.prev_head_sha
    if sigs and sigs == state.prev_finding_sigs and head_unchanged:
        state.unchanged_streak += 1
    else:
        state.unchanged_streak, state.prev_finding_sigs, state.prev_head_sha = 1, sigs, sha
        state.prev_change_key = change_key
    if state.unchanged_streak >= 3:
        state.no_convergence, state.pending_dispositions = True, ()
        return True
    return False


def _partition_dispositions(state: _ReviewLoopState, decided: Sequence[Any]) -> tuple[list[Any], list[Any]]:
    sig = carried_findings.finding_signature
    state.open_dispositions.update(
        (sig(d.severity, d.path, d.line, d.summary), d) for d in decided if d.disposition == OPEN
    )
    return [d for d in decided if d.disposition == "rejected"], [d for d in decided if d.disposition == "applied"]


def _apply_resolver_outcome(
    state: _ReviewLoopState,
    resolver_outcome: Any,
    to_resolve: Sequence[carried_findings.FindingRow],
    current_sha: str,
) -> _ResolverTransition:
    rejected_now, applied_now = _partition_dispositions(state, landed_dispositions(resolver_outcome))
    head_changed, to_record = bool(resolver_outcome.pushed), tuple[carried_findings.FindingDisposition, ...]()
    # why: an earlier answer is no answer to a finding handed over again, and a push belongs only to its own answers
    waiting = answers_not_asked_again(state.pending_dispositions, to_resolve)
    if head_changed:
        to_record = tuple(
            dataclasses.replace(d, commit_sha=d.commit_sha or resolver_outcome.head_sha or None) for d in applied_now
        )
    elif applied_now and state.iteration >= state.last_label:
        to_record, waiting = (*waiting, *applied_now), ()
    else:
        waiting = (*waiting, *applied_now)
    state.pending_dispositions = waiting
    state.carried_rows = undisposed_findings(to_resolve, (*state.all_dispositions, *rejected_now, *to_record))
    pushed_head: str | None = None
    if head_changed and state.resolved_target is not None:
        pushed_head = resolver_outcome.head_sha or f"{current_sha or '0' * 32}-iter{state.iteration}"
        state.resolved_target, state.ci_wait = dataclasses.replace(state.resolved_target, head_sha=pushed_head), None
    return _ResolverTransition(rejected_now, to_record, pushed_head)


def _build_post_facts(state: _ReviewLoopState, effective_dry_run: bool, skip_post: bool) -> posting.PostFacts:
    halted = (
        state.resolver_error,
        state.blocked_on,
        state.no_convergence,
        state.budget_breach,
        state.missing_ref,
        state.tests_not_measured,
        state.carried_block,
    )
    return posting.PostFacts(
        dry_run=effective_dry_run,
        skip_post=skip_post,
        failed=bool(state.pr_refusal_error or state.infra_error),
        reviewer_completed=any(r.status is verdict.ReviewerStatus.COMPLETED for r in state.reviewers),
        consensus_reached=state.consensus_reached,
        halted_early=any(halted),
        iteration=state.iteration,
        last_label=state.last_label,
        verdict_terminal=posting.is_terminal_verdict(state.ensemble_verdict, state.reviewers),
        pending_ci=state.ensemble_verdict is verdict.ConsensusVerdict.PENDING_CI,
    )


def _apply_post_error(
    state: _ReviewLoopState,
    post_error: str | None,
    posting_res: Mapping[str, Any],
    consensus_status: str,
) -> tuple[bool, str, float]:
    if post_error:
        state.consensus_reached = False
        return False, "conflict_gate" if "conflict_gate" in posting_res else "post_failed", 0.0
    return state.consensus_reached, consensus_status, 1.0 if state.consensus_reached else 0.0


def _build_halt_reasons(state: _ReviewLoopState, post_error: str | None, consensus_status: str) -> list[str]:
    reasons: list[str] = []
    if state.pr_refusal_error or state.infra_error:
        reasons.append(records._bounded_error_context(str(state.pr_refusal_error or state.infra_error)))
    if state.resolver_error:
        reasons.append(f"resolver failed: {state.resolver_error}")
    if state.blocked_on:
        reasons.append(f"blocked on: {state.blocked_on['reason']}")
    if state.carried_block:
        reasons.append(state.carried_block)
    if post_error:
        reasons.append(post_error if consensus_status == "conflict_gate" else "consensus post failed")
    if state.tests_not_measured:
        reasons.append("test results not measured")
    if not_approved := verdict.not_approved_verdicts(state.reviewers):
        reasons.append(f"not approved: {', '.join(not_approved)}")
    return reasons
