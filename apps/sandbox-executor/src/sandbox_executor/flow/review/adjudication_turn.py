from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, TypeGuard

from sandbox_executor.flow.review import adjudication as review_adjudication
from sandbox_executor.flow.review import delta_review, records
from sandbox_executor.flow.review.approval_fingerprint import _INTENT_REVISION_KEY, approval_fingerprint_of
from sandbox_executor.flow.review.approval_gates import _is_clean_approved_reviewer
from sandbox_executor.flow.review.approval_revision import (
    _PASS_INTENT_REVISION_KEY,
    _REUSED_INTENT_REVISION_KEY,
    _approval_counts,
    _prompt_intent_revision,
)
from sandbox_executor.flow.review.carried_findings import FindingDisposition, FindingRow, finding_signature
from sandbox_executor.flow.review.verdict import ConsensusVerdict, ReviewerResult, role_objections
from sandbox_executor.review_intent_section import (
    INTENT_TEXT_REVISION_PREFIX,
    intent_section_revision,
    place_intent_section,
    render_intent_section,
)

if TYPE_CHECKING:
    from sandbox_executor.flow.context import FlowContext
    from sandbox_executor.flow.review.loop_runtime import _LoopRuntime
    from sandbox_executor.flow.review.loop_state import _ReviewLoopState

_TURN_KEY = "adjudication_turn"
_ADJUDICATED_KEY = "adjudicated_findings"
_REASON_CHARS = 140
_PRIOR_DISPOSITIONS_HEADING = (
    "### Previous Finding Dispositions (For Context — Still Raise If The Code Still Shows Them)"
)
_CONTAINER_BLOCKERS = frozenset(
    f"reviewer container reported ensemble verdict {verdict}"
    for verdict in (ConsensusVerdict.CHANGES_REQUESTED, ConsensusVerdict.PENDING_CI)
)

_Signature = tuple[str, str, int | None, str]


def _signatures_of(reviewer: ReviewerResult) -> list[_Signature]:
    return [finding_signature(f.severity, f.path, f.line, f.summary) for f in reviewer.findings]


def _context_dispositions(
    dispositions: Sequence[FindingDisposition],
    rejected_nits: Sequence[FindingDisposition],
) -> list[FindingDisposition]:
    rejected_nit_sigs = {
        finding_signature(item.severity, item.path, item.line, item.summary)
        for item in rejected_nits
        if item.severity == review_adjudication.SUPPRESSIBLE_SEVERITY
    }
    latest: dict[_Signature, FindingDisposition] = {}
    for item in dispositions:
        latest[finding_signature(item.severity, item.path, item.line, item.summary)] = item
    return [
        item
        for sig, item in latest.items()
        if not (
            item.severity == review_adjudication.SUPPRESSIBLE_SEVERITY
            and item.disposition == "rejected"
            and sig in rejected_nit_sigs
        )
    ]


def _format_disposition(item: FindingDisposition) -> str:
    loc = item.path if item.line is None else f"{item.path}:{item.line}"
    base = f"- `{item.id}` ({item.severity}, `{loc}`): {item.summary} — {item.disposition}"
    reason = (item.rejection_reason or "").strip()
    return f"{base}: `{reason}`" if reason else base


def _augment_with_prior_dispositions(
    pr_text: tuple[str, str],
    dispositions: Sequence[FindingDisposition],
    rejected_nits: Sequence[FindingDisposition],
) -> tuple[str, str]:
    items = _context_dispositions(dispositions, rejected_nits)
    if not items:
        return pr_text
    lines = [pr_text[1] or "", "", _PRIOR_DISPOSITIONS_HEADING, "", *(_format_disposition(item) for item in items)]
    return pr_text[0], "\n".join(lines).strip()


def _challenged_indices(
    reviewers: Sequence[ReviewerResult], adjudication: review_adjudication.Adjudication
) -> list[int]:
    suppressed = {finding_signature(row.severity, row.path, row.line, row.summary) for row in adjudication.suppressed}
    return sorted(r.index for r in reviewers if r.findings and all(sig in suppressed for sig in _signatures_of(r)))


def _blockers_allow_turn(blockers: Sequence[str], challenged: Sequence[int]) -> bool:
    prefixes = tuple(f"reviewer {index} " for index in challenged)
    return all(
        blocker in _CONTAINER_BLOCKERS or (blocker.startswith(prefixes) and "unreadable" not in blocker)
        for blocker in blockers
    )


def _adjudicated_before(context: FlowContext) -> set[_Signature]:
    raw = context.review_state.get(_ADJUDICATED_KEY)
    rows = raw if isinstance(raw, list) else []
    return {(row[0], row[1], row[2], row[3]) for row in rows if isinstance(row, list) and len(row) == 4}


def _loop_allows_turn(rt: _LoopRuntime, state: _ReviewLoopState, ci_finding: bool) -> bool:
    return all(
        (
            rt.resolver_enabled,
            not rt.effective_dry_run,
            state.resolved_target is not None,
            state.infra_error is None,
            not state.is_dirty,
            not state.blocked_on,
            not ci_finding,
            not state.carried_rows,
            not state.tests_failed,
            rt.ensemble_size > 1,
            len(state.reviewers) == rt.ensemble_size,
        )
    )


def _reviewers_allow_turn(rt: _LoopRuntime, state: _ReviewLoopState, challenged: Sequence[int]) -> bool:
    kept = [r for r in state.reviewers if r.index not in challenged]
    turn_signatures = {sig for r in state.reviewers if r.index in challenged for sig in _signatures_of(r)}
    return all(
        (
            bool(challenged),
            bool(kept),
            all(_is_clean_approved_reviewer(r) for r in kept),
            not role_objections(kept),
            _blockers_allow_turn(state.blockers, challenged),
            not turn_signatures & _adjudicated_before(rt.context),
        )
    )


def _challenged_row(row: FindingRow, state: _ReviewLoopState) -> FindingRow:
    earlier = state.rejected_history.get(finding_signature(row.severity, row.path, row.line, row.summary))
    reason = (earlier.rejection_reason if earlier is not None else "") or ""
    summary = f"rejected by the resolver ({reason[:_REASON_CHARS]}); uphold only if the code still shows it: "
    return dataclasses.replace(row, summary=summary + row.summary)


def _record_turn(rt: _LoopRuntime, state: _ReviewLoopState, challenged: list[int], kept: list[ReviewerResult]) -> None:
    head = state.reviewed_head_sha or ""
    signatures = sorted({sig for r in state.reviewers if r.index in challenged for sig in _signatures_of(r)})
    captured = rt.context.review_state.pop(_PASS_INTENT_REVISION_KEY, None)
    pass_revision = captured if isinstance(captured, str) and captured else None
    # why: recorded before the pass runs, so a finding is adjudicated at most once even if the turn pass then fails.
    rt.context.review_state.setdefault(_ADJUDICATED_KEY, []).extend(list(sig) for sig in signatures)
    rt.context.review_state[_TURN_KEY] = {
        "challenged": challenged,
        "kept": [records._reviewer_summary(r) for r in kept],
        "signatures": [list(sig) for sig in signatures],
        "head": head,
        "fingerprint": approval_fingerprint_of(rt.repo_dir, head, state.effective_base_branch),
        "dispatched": False,
        **_prompt_intent_revision(rt.context, rt.repo_dir, head, pass_revision),
    }


def _begin_turn(
    rt: _LoopRuntime,
    state: _ReviewLoopState,
    adjudication: review_adjudication.Adjudication,
    ci_finding: bool,
) -> bool:
    challenged = _challenged_indices(state.reviewers, adjudication)
    if adjudication.actionable or not _loop_allows_turn(rt, state, ci_finding):
        return False
    if not _reviewers_allow_turn(rt, state, challenged):
        return False
    kept = [r for r in state.reviewers if r.index not in challenged]
    rows = [row for row in adjudication.suppressed if set(row.reviewers) & set(challenged)]
    _record_turn(rt, state, challenged, kept)
    delta_review.record_addressed_findings(rt.context, [_challenged_row(row, state) for row in rows])
    challenged_line, kept_line = ", ".join(map(str, challenged)), ", ".join(str(r.index) for r in kept)
    rt.context.log(
        f"[Review Loop] Adjudication turn after iteration {state.iteration}: reviewer(s) {challenged_line} "
        f"raised only finding(s) the resolver already rejected ({', '.join(sorted({row.id for row in rows}))}); "
        f"re-running only them, keeping the approvals of reviewer(s) {kept_line}."
    )
    return True


def _well_formed(turn: Any) -> TypeGuard[dict[str, Any]]:
    if not isinstance(turn, dict):
        return False
    challenged = turn.get("challenged")
    if not isinstance(challenged, list) or not challenged or not all(type(i) is int for i in challenged):
        return False
    return isinstance(turn.get("kept"), list) and isinstance(turn.get("signatures"), list)


def _pending_turn(context: FlowContext) -> dict[str, Any] | None:
    turn = context.review_state.get(_TURN_KEY)
    return turn if _well_formed(turn) else None


def _reviewed_diff_unchanged(rt: _LoopRuntime, state: _ReviewLoopState, turn: Mapping[str, Any], head: str) -> bool:
    stored = turn.get(_INTENT_REVISION_KEY)
    captured = rt.context.review_state.get(_PASS_INTENT_REVISION_KEY)
    if (
        isinstance(stored, str)
        and stored.startswith(INTENT_TEXT_REVISION_PREFIX)
        and isinstance(captured, str)
        and captured.startswith(INTENT_TEXT_REVISION_PREFIX)
        and stored != captured
    ):
        return False
    reviewed = {
        "reviewed_head": turn.get("head"),
        "fingerprint": turn.get("fingerprint"),
        "base_branch": state.effective_base_branch,
        _INTENT_REVISION_KEY: stored,
    }
    return _approval_counts(rt.context, rt.repo_dir, head, reviewed, approval_fingerprint_of).counts


def _dispatch_turn(rt: _LoopRuntime, turn: dict[str, Any], head: str) -> int:
    turn["dispatched"], turn["dispatched_head"] = True, head
    decision = delta_review.decide_review_mode(rt.context, rt.repo_dir, head, adjudication_turn=True)
    if decision.scoped:
        delta_review.set_forwarded(rt.context, decision)
    return len(turn["challenged"])


def _begin_pass(rt: _LoopRuntime, state: _ReviewLoopState) -> tuple[int, tuple[str, str]]:
    rejected_nits = tuple(state.rejected_history.values())
    pr_text = review_adjudication._augment_pr_text_with_rejected(rt.pr_text, rejected_nits)
    pr_text = _augment_with_prior_dispositions(pr_text, state.all_dispositions, rejected_nits)
    # why: the frozen loop hands this text to every reviewer of the pass, so the effective intent rides in its body
    section = render_intent_section(rt.context.intent_data, rt.context.target_worktree)
    pr_text = (pr_text[0], place_intent_section(pr_text[1], section))
    rt.context.review_state[_PASS_INTENT_REVISION_KEY] = intent_section_revision(section)
    rt.context.review_state.pop(_REUSED_INTENT_REVISION_KEY, None)
    head = state.reviewed_head_sha or ""
    size = rt.ensemble_size
    turn = _pending_turn(rt.context)
    if turn is not None and _reviewed_diff_unchanged(rt, state, turn, head):
        size = _dispatch_turn(rt, turn, head)
    elif rt.context.review_state.pop(_TURN_KEY, None) is not None:
        rt.context.log("[Review Loop] Adjudication turn dropped: the reviewed diff moved; the full ensemble runs.")
    delta_review.begin_review_pass(rt.context, rt.repo_dir, head, state.iteration)
    return size, pr_text


def _restored_kept(turn: Mapping[str, Any]) -> list[ReviewerResult] | None:
    restored = [records.reviewer_from_summary(s) if isinstance(s, Mapping) else None for s in turn["kept"]]
    kept = [r for r in restored if r is not None]
    return kept if len(kept) == len(restored) else None


def _merge_turn_pass(context: FlowContext, state: _ReviewLoopState, turn: Mapping[str, Any]) -> None:
    challenged: list[int] = turn["challenged"]
    rerun_results = sorted(state.reviewers, key=lambda r: r.index)
    rerun = [dataclasses.replace(r, index=index) for r, index in zip(rerun_results, challenged, strict=True)]
    kept = _restored_kept(turn)
    if kept is None:
        state.reviewers = rerun
        return
    state.reviewers = sorted([*rerun, *kept], key=lambda r: r.index)
    turn_signatures = {tuple(sig) for sig in turn["signatures"] if isinstance(sig, list)}
    upheld = {sig for r in rerun for sig in _signatures_of(r) if sig in turn_signatures}
    for sig in upheld:
        state.rejected_history.pop(sig, None)
    kept_line = ", ".join(str(r.index) for r in kept)
    outcome = (
        f"upheld {len(upheld)} finding(s), sent to the resolver; the approvals of reviewer(s) {kept_line} are kept."
        if upheld
        else f"closed the finding(s); consensus is recomputed with the kept approvals of reviewer(s) {kept_line}."
    )
    context.log(f"[Review Loop] Adjudication turn at iteration {state.iteration} {outcome}")


def _settle_and_adjudicate(context: FlowContext, state: _ReviewLoopState) -> review_adjudication.Adjudication:
    turn = context.review_state.pop(_TURN_KEY, None)
    head = state.reviewed_head_sha
    if not _well_formed(turn) or turn.get("dispatched") is not True or turn.get("dispatched_head") != head:
        return review_adjudication._filter_adjudicated_findings(state.reviewers, state.rejected_history)
    if len(state.reviewers) == len(turn["challenged"]):
        _merge_turn_pass(context, state, turn)
    return review_adjudication._filter_adjudicated_findings(state.reviewers, state.rejected_history)
