from __future__ import annotations

import dataclasses
import functools
from collections.abc import Callable
from typing import Any

from sandbox_executor.flow.git_refs import _append_ledger_row
from sandbox_executor.flow.github.ci import _extract_failed_ci_check_names
from sandbox_executor.flow.review import (
    acceptance_check,
    carried_findings,
    delta_review,
    loop_state,
    records,
    streaming_drops,
    streaming_patches,
)
from sandbox_executor.flow.review import (
    adjudication as review_adjudication,
)
from sandbox_executor.flow.review.carried_findings import merge_findings
from sandbox_executor.flow.review.ci_noise_rerun import defect_check_names
from sandbox_executor.flow.review.ci_timing_finding import gh_timing_seams, timing_gate_finding
from sandbox_executor.flow.review.fixed_run_failures import fixed_run_handover, mark_handed_over, settle_fixed_run
from sandbox_executor.flow.review.local_test_excerpt import local_test_excerpt
from sandbox_executor.flow.review.local_test_finding import local_test_failure_finding
from sandbox_executor.flow.review.loop_runtime import _LoopRuntime
from sandbox_executor.flow.review.loop_state import _ReviewLoopState, rejected_as, undisposed_findings
from sandbox_executor.flow.review.out_of_touch_set_rounds import _widening_limit_refusal
from sandbox_executor.flow.review.out_of_touch_set_widening import (
    _is_block_to_decide_again,
    _mark_out_of_touch_set_block,
    _request_from_block,
    _unpublished_local_tip_refusal,
    _unsynced_local_tip_refusal,
)
from sandbox_executor.flow.review.plan_correction_facts import (
    _effective_touch_set_at,
    _numbered_correction_row,
    _plan_correction_facts,
    _PlanCorrectionFacts,
    _pushed_execution_head,
)
from sandbox_executor.flow.review.pre_resolver_scope_filter import pre_resolver_out_of_scope_request
from sandbox_executor.flow.review.refused_head_rollback import _roll_back_refused_resolver_head
from sandbox_executor.flow.review.rejected_attempt_record import _record_rejected_attempt
from sandbox_executor.flow.review.resolver import (
    ResolverInput,
    ResolverOutcome,
    _invoke_resolver_pass,
    _lookup_introducing_action_id,
)
from sandbox_executor.flow.review.resolver_partial_edits import _preserve_partial_resolver_edits
from sandbox_executor.flow.review.widen_decision import review_widen_decision
from sandbox_executor.ledger import generate_action_id
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.out_of_touch_set_evidence import (
    OutOfTouchSetRequest,
    WidenDecision,
    collect_requests,
    halt_reason,
    prior_expansion_paths,
    widened_plan_row,
)
from sandbox_executor.resolver_evidence import OPEN
from sandbox_executor.review_report import FindingRow, ci_failure_finding, finding_signature
from sandbox_executor.touch_set import entry_matches


def _collect_resolver_findings(
    rt: _LoopRuntime, state: _ReviewLoopState, adjudication: review_adjudication.Adjudication, ci_finding: bool
) -> list[FindingRow]:
    acceptance_check.drop_stale_unmet(state)
    iter_findings = [*adjudication.actionable, *fixed_run_handover(rt.context, state.iteration, state.last_ci_status)]
    iter_findings.extend(acceptance_check.unmet_findings(state.iteration, state.acceptance_unmet))
    all_failed_names = _extract_failed_ci_check_names(state.last_ci_status, state.tests_failed)
    failed_names = defect_check_names(rt.context, state.reviewed_head_sha, all_failed_names)
    if ci_finding and (failed_names or not all_failed_names):
        ci_row = (
            timing_gate_finding(
                state.iteration, state.last_ci_status, failed_names, gh_timing_seams(rt.repo_dir, rt.proxy_env or {})
            )
            or local_test_failure_finding(state.iteration, state.last_ci_status, failed_names)
            or ci_failure_finding(state.iteration, failed_names, excerpt=local_test_excerpt(state.last_ci_status))
        )
        iter_findings.append(ci_row)
        act_id = state.finding_action_ids.get(ci_row.id) or generate_action_id("ACT-FIND")
        state.finding_action_ids[ci_row.id] = act_id
        sig_key = str(finding_signature(ci_row.severity, ci_row.path, ci_row.line, ci_row.summary))
        state.finding_action_ids.setdefault(sig_key, act_id)
    state.iter_findings = iter_findings
    return merge_findings(iter_findings, state.carried_rows)


def _run_resolver_step(
    rt: _LoopRuntime,
    state: _ReviewLoopState,
    adjudication: review_adjudication.Adjudication,
    ci_finding: bool,
    fingerprint_of: Callable[[str, str | None, str | None], str | None],
) -> bool:
    if state.resolver_error:
        return False
    to_resolve = _collect_resolver_findings(rt, state, adjudication, ci_finding)
    if not rt.resolver_enabled or not to_resolve or state.is_dirty or not state.resolved_target or state.blocked_on:
        suffix = f": {'; '.join(state.blockers)})." if state.blockers else ")."
        rt.context.log(
            f"[Review Loop] Halting review loop at iteration {state.iteration}: verdict "
            f"{state.ensemble_verdict} (no resolver pass applicable{suffix}"
        )
        return False
    change_key = ""
    if not rt.effective_dry_run and state.reviewed_head_sha:
        change_key = fingerprint_of(rt.repo_dir, state.reviewed_head_sha, state.effective_base_branch) or ""
    if loop_state._advance_convergence_streak(state, to_resolve, change_key):
        introduced_by = functools.partial(_lookup_introducing_action_id, action_ids=state.finding_action_ids)
        nc_dispositions = rejected_as(to_resolve, "no-convergence", introduced_by)
        state.suppressed_ledger_records += rt.recorder.record(state.iteration, nc_dispositions)
        rt.context.log(
            f"[Review Loop] Halting review loop at iteration {state.iteration}: finding set unchanged across 3 "
            "consecutive iterations with no diff change (rejected: no-convergence)."
        )
        return False
    short_circuit = _pre_resolver_short_circuit(rt, state, to_resolve)
    if short_circuit is not None:
        return short_circuit
    outcome = _dispatch_and_apply(rt, state, to_resolve)
    if outcome is None:
        return False
    request = collect_requests(outcome.dispositions)
    return request is None or _act_on_out_of_touch_set(rt, state, request)


def _pre_resolver_short_circuit(rt: _LoopRuntime, state: _ReviewLoopState, to_resolve: list[FindingRow]) -> bool | None:
    try:
        effective = _effective_touch_set_at(rt, state.reviewed_head_sha or "")
    except (AttributeError, RuntimeError, OSError):
        # why: a partial runtime context or a transient ledger read must not short-circuit the resolver pass.
        return None
    if effective is None or not effective.entries:
        return None
    request = pre_resolver_out_of_scope_request(to_resolve, effective)
    if request is None:
        return None
    # why: prior expansions stay empty here so an already-tried widening falls through to the post-dispatch path.
    decision = review_widen_decision(rt.context.intent_data or {}, request, effective, frozenset())
    if decision.action != "halt":
        return None
    return _halt_on_out_of_touch_set(rt, state, request, decision.reason, state.reviewed_head_sha or "")


def _proceed_on_pushed_head(
    rt: _LoopRuntime, state: _ReviewLoopState, resolver_outcome: ResolverOutcome, pushed_head: str
) -> None:
    streaming_drops._clear_no_code_rounds(rt.context)
    acceptance_check.clear_unmet_on_new_head(state)
    rt.context.log(
        f"[Review Loop] Resolver pushed new head '{pushed_head}' at iteration {state.iteration}; "
        "proceeding to re-review."
    )
    # why: tests_passed defaults to True when the container omits it, so reuse needs explicit test evidence.
    if resolver_outcome.tests_passed and str(resolver_outcome.test_summary or "").strip():
        rt.test_gate.record_resolver_passed_head(
            resolver_outcome.head_sha, pushed=resolver_outcome.pushed, tests_passed=resolver_outcome.tests_passed
        )


def _rerun_held_back(
    rt: _LoopRuntime, state: _ReviewLoopState, first: ResolverOutcome, held: list[FindingRow], reason: str | None
) -> ResolverOutcome | None:
    rt.held_back_rerun_iteration = state.iteration
    held_ids, before = [row.id for row in held], state.carried_rows
    rt.context.log(
        f"[Review Loop] Rerunning the resolver at iteration {state.iteration} for held-back {', '.join(held_ids)}."
    )
    second = _dispatch_and_apply(rt, state, held, reason)
    still_open = undisposed_findings(before, state.all_dispositions)
    state.carried_rows = streaming_patches._merge_dropped_carried(still_open, state.carried_rows)
    if second is None:
        return None
    others = tuple(d for d in first.dispositions if d.disposition == OPEN and d.id not in held_ids)
    return dataclasses.replace(second, dispositions=(*others, *second.dispositions))


def _dispatch_and_apply(
    rt: _LoopRuntime, state: _ReviewLoopState, to_resolve: list[FindingRow], first_reason: str | None = None
) -> ResolverOutcome | None:
    target = state.resolved_target
    if target is None:
        return None
    current_sha = target.head_sha or ""
    delta_review.record_addressed_findings(rt.context, to_resolve)
    resolver_outcome = _invoke_resolver_pass(
        rt.context,
        target,
        state.iteration,
        ResolverInput(
            findings=to_resolve,
            action_ids=state.finding_action_ids,
            rejected_findings=tuple(state.rejected_history.values()),
            before_push=functools.partial(settle_fixed_run, rt.context, rt.ci_seams, state.last_ci_status),
        ),
        rt.run_resolver_fn,
    )
    if resolver_outcome.error and not rt.effective_dry_run:
        resolver_outcome = _roll_back_refused_resolver_head(rt.context, target, state.iteration, resolver_outcome)
        resolver_outcome = _preserve_partial_resolver_edits(rt.context, state.iteration, resolver_outcome)
    if resolver_outcome.error:
        state.resolver_error = records._bounded_error_context(resolver_outcome.error)
        if not rt.effective_dry_run:
            _record_rejected_attempt(rt.context, rt.exec_file, rt.review_target, state.iteration, resolver_outcome)
        state.pending_dispositions = ()
        rt.context.log(
            f"[Review Loop] Halting review loop at iteration {state.iteration}: resolver failed: {state.resolver_error}"
        )
        return None
    mark_handed_over(rt.context)
    transition = loop_state._apply_resolver_outcome(state, resolver_outcome, to_resolve, current_sha)
    if transition.rejected_now:
        state.suppressed_ledger_records += rt.recorder.record(state.iteration, transition.rejected_now)
        review_adjudication.record_nit_rejections(state.rejected_history, transition.rejected_now)
        rt.test_gate.accept_resolver_evidence(current_sha, transition.rejected_now)
    if transition.to_record:
        state.suppressed_ledger_records += rt.recorder.record(state.iteration, transition.to_record)
    # why: recompute carried_rows against recorder-accepted dispositions in case a rejection lacked evidence.
    state.carried_rows = undisposed_findings(to_resolve, state.all_dispositions)
    mixed_reason = streaming_drops._record_single_resolver_mixed_drop(rt, state, resolver_outcome, state.iteration)
    if transition.pushed_head:
        _proceed_on_pushed_head(rt, state, resolver_outcome, transition.pushed_head)
        return resolver_outcome
    held = streaming_patches._held_back_rows(state.carried_rows, resolver_outcome.dispositions)
    if held and rt.held_back_rerun_iteration != state.iteration:
        return _rerun_held_back(rt, state, resolver_outcome, held, mixed_reason)
    reasons = "; ".join(dict.fromkeys(filter(None, (first_reason, mixed_reason)))) or None
    halted = streaming_drops._halt_on_single_resolver_no_code(
        rt.context, state, current_sha, resolver_outcome, extra_reason=reasons
    )
    return None if halted else resolver_outcome


def _widening_unavailable(rt: _LoopRuntime, facts: _PlanCorrectionFacts) -> str | None:
    if rt.effective_dry_run or rt.context.skip_push:
        return "touch-set widening unavailable: this run neither writes nor pushes ledger rows"
    if not rt.context.execution_branch or not facts.rows:
        return "touch-set widening unavailable: no plan row on the execution branch to correct"
    return None


def _widen_or_halt(rt: _LoopRuntime, state: _ReviewLoopState, request: OutOfTouchSetRequest, head_sha: str) -> bool:
    facts = _plan_correction_facts(rt, head_sha)
    decision = review_widen_decision(
        rt.context.intent_data or {}, request, facts.effective, prior_expansion_paths(facts.rows)
    )
    refusal = decision.reason if decision.action == "halt" else _widening_unavailable(rt, facts)
    refusal = refusal or _widen_touch_set(rt, state, request, decision, facts)
    return not refusal or _halt_on_out_of_touch_set(rt, state, request, refusal, head_sha)


def _carried_pass_after_redecision(
    rt: _LoopRuntime, state: _ReviewLoopState, target: carried_findings.ReviewTarget
) -> carried_findings.CarriedPass:
    record = rt.context.review_state.get(carried_findings._BLOCKED_ON_KEY)
    head_sha = target.head_sha
    if _is_block_to_decide_again(record, rt.context.target_worktree, head_sha):
        rt.context.review_state.pop(carried_findings._BLOCKED_ON_KEY, None)
        rt.context.log(f"[Review Loop] Deciding the recorded out-of-touch-set block for head {head_sha[:8]} again.")
        _widen_or_halt(rt, state, _request_from_block(record), head_sha)
    # why: a widening pushes a plans correction row, so the carried pass must run on the advanced head.
    return carried_findings.CarriedPass(
        rt.context, state.resolved_target or target, max(1, state.first_label - 1), rt.run_resolver_fn, rt.recorder
    )


def _act_on_out_of_touch_set(rt: _LoopRuntime, state: _ReviewLoopState, request: OutOfTouchSetRequest) -> bool:
    pending: OutOfTouchSetRequest | None = request
    widenings_made = 0
    while pending is not None:
        # why: a correction row or a resolver push moves the head, and an older head hides the paths widened before.
        head_sha = state.reviewed_head_sha or ""
        if limit_refusal := _widening_limit_refusal(widenings_made):
            return _halt_on_out_of_touch_set(rt, state, pending, limit_refusal, head_sha)
        if not _widen_or_halt(rt, state, pending, head_sha):
            return False
        widenings_made += 1
        carried_before = state.carried_rows
        still_open = [row for row in carried_before if row.id in pending.finding_ids]
        if not still_open:
            return True
        outcome = _dispatch_and_apply(rt, state, still_open)
        undecided = undisposed_findings(carried_before, state.all_dispositions)
        state.carried_rows = streaming_patches._merge_dropped_carried(undecided, state.carried_rows)
        if outcome is None:
            return False
        pending = collect_requests(outcome.dispositions)
    return True


def _widen_touch_set(
    rt: _LoopRuntime,
    state: _ReviewLoopState,
    request: OutOfTouchSetRequest,
    decision: WidenDecision,
    facts: _PlanCorrectionFacts,
) -> str | None:
    row = widened_plan_row(facts.rows, facts.effective, decision, request, utc_now_z())
    if row is None or state.resolved_target is None:
        return "touch-set widening unavailable: no plan row on the execution branch to correct"
    row = _numbered_correction_row(row, facts.next_revision)
    exec_branch, finding_ids = str(rt.context.execution_branch), ", ".join(request.finding_ids)
    if refusal := _push_correction_row(rt, exec_branch, row, finding_ids):
        return refusal
    new_head = _pushed_execution_head(rt, exec_branch)
    if not new_head:
        return "the plans correction row was pushed but the execution head could not be read"
    if unsynced := _unsynced_local_tip_refusal(rt.context.target_worktree, exec_branch, new_head):
        return unsynced
    rt.test_gate.advance_ledger_head(state.resolved_target.head_sha, new_head)
    state.resolved_target, state.ci_wait = dataclasses.replace(state.resolved_target, head_sha=new_head), None
    rt.context.log(
        f"[Review Loop] Widened the touch set with {', '.join(decision.paths_to_add)} for finding(s) {finding_ids} "
        f"(plans correction revision {row['ledger_revision']}); re-dispatching the resolver."
    )
    widened = _effective_touch_set_at(rt, new_head)
    entries = widened.entries if widened is not None else ()
    if not all(any(entry_matches(entry, path) for entry in entries) for path in decision.paths_to_add):
        return "the widened touch set is not visible at the new execution head"
    return None


def _push_correction_row(rt: _LoopRuntime, exec_branch: str, row: dict[str, Any], finding_ids: str) -> str | None:
    if unpublished := _unpublished_local_tip_refusal(rt.context, exec_branch):
        return unpublished
    message = f"review: widen touch set for {finding_ids}"
    error = _append_ledger_row(rt.context, exec_branch, "plans.jsonl", row, message)
    return f"recording the plans correction row failed: {error}" if error else None


def _halt_on_out_of_touch_set(
    rt: _LoopRuntime, state: _ReviewLoopState, request: OutOfTouchSetRequest, reason: str, head_sha: str
) -> bool:
    blocked = [row for row in state.carried_rows if row.id in request.finding_ids]
    record = carried_findings._set_blocked_on(rt.context, head_sha, blocked, halt_reason(request, reason))
    _mark_out_of_touch_set_block(record)
    record["finding_ids"] = list(request.finding_ids)
    record["paths"] = [*request.paths, *request.rejected_tokens]
    rt.context.review_state[carried_findings._BLOCKED_ON_KEY] = dict(record)
    state.blocked_on = record
    rt.context.log(f"[Review Loop] Halting review loop at iteration {state.iteration}: {record['reason']}.")
    return False
