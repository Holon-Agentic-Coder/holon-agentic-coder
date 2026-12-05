from __future__ import annotations

import functools

from sandbox_executor.flow.github.ci import _extract_failed_ci_check_names
from sandbox_executor.flow.review import (
    adjudication as review_adjudication,
)
from sandbox_executor.flow.review import delta_review, loop_state, records
from sandbox_executor.flow.review.carried_findings import merge_findings
from sandbox_executor.flow.review.ci_noise_rerun import defect_check_names
from sandbox_executor.flow.review.ci_timing_finding import gh_timing_seams, timing_gate_finding
from sandbox_executor.flow.review.fixed_run_failures import fixed_run_handover, mark_handed_over, settle_fixed_run
from sandbox_executor.flow.review.local_test_finding import local_test_failure_finding
from sandbox_executor.flow.review.loop_runtime import _LoopRuntime
from sandbox_executor.flow.review.loop_state import _ReviewLoopState, rejected_as, undisposed_findings
from sandbox_executor.flow.review.rejected_attempt_record import _record_rejected_attempt
from sandbox_executor.flow.review.resolver import ResolverInput, _invoke_resolver_pass, _lookup_introducing_action_id
from sandbox_executor.ledger import generate_action_id
from sandbox_executor.review_report import FindingRow, ci_failure_finding, finding_signature


def _collect_resolver_findings(
    rt: _LoopRuntime, state: _ReviewLoopState, adjudication: review_adjudication.Adjudication, ci_finding: bool
) -> list[FindingRow]:
    iter_findings = [*adjudication.actionable, *fixed_run_handover(rt.context, state.iteration, state.last_ci_status)]
    all_failed_names = _extract_failed_ci_check_names(state.last_ci_status, state.tests_failed)
    failed_names = defect_check_names(rt.context, state.reviewed_head_sha, all_failed_names)
    if ci_finding and (failed_names or not all_failed_names):
        ci_row = (
            timing_gate_finding(
                state.iteration, state.last_ci_status, failed_names, gh_timing_seams(rt.repo_dir, rt.proxy_env or {})
            )
            or local_test_failure_finding(state.iteration, state.last_ci_status, failed_names)
            or ci_failure_finding(state.iteration, failed_names)
        )
        iter_findings.append(ci_row)
        act_id = state.finding_action_ids.get(ci_row.id) or generate_action_id("ACT-FIND")
        state.finding_action_ids[ci_row.id] = act_id
        sig_key = str(finding_signature(ci_row.severity, ci_row.path, ci_row.line, ci_row.summary))
        state.finding_action_ids.setdefault(sig_key, act_id)
    state.iter_findings = iter_findings
    return merge_findings(iter_findings, state.carried_rows)


def _run_resolver_step(
    rt: _LoopRuntime, state: _ReviewLoopState, adjudication: review_adjudication.Adjudication, ci_finding: bool
) -> bool:
    to_resolve = _collect_resolver_findings(rt, state, adjudication, ci_finding)
    if not rt.resolver_enabled or not to_resolve or state.is_dirty or not state.resolved_target or state.blocked_on:
        suffix = f": {'; '.join(state.blockers)})." if state.blockers else ")."
        rt.context.log(
            f"[Review Loop] Halting review loop at iteration {state.iteration}: verdict "
            f"{state.ensemble_verdict} (no resolver pass applicable{suffix}"
        )
        return False
    if loop_state._advance_convergence_streak(state, to_resolve):
        introduced_by = functools.partial(_lookup_introducing_action_id, action_ids=state.finding_action_ids)
        nc_dispositions = rejected_as(to_resolve, "no-convergence", introduced_by)
        state.suppressed_ledger_records += rt.recorder.record(state.iteration, nc_dispositions)
        rt.context.log(
            f"[Review Loop] Halting review loop at iteration {state.iteration}: finding set unchanged across 3 "
            "consecutive iterations with no diff change (rejected: no-convergence)."
        )
        return False
    current_sha = state.reviewed_head_sha or ""
    delta_review.record_addressed_findings(rt.context, to_resolve)
    resolver_outcome = _invoke_resolver_pass(
        rt.context,
        state.resolved_target,
        state.iteration,
        ResolverInput(
            findings=to_resolve,
            action_ids=state.finding_action_ids,
            rejected_findings=tuple(state.rejected_history.values()),
            before_push=functools.partial(settle_fixed_run, rt.context, rt.ci_seams, state.last_ci_status),
        ),
        rt.run_resolver_fn,
    )
    if resolver_outcome.error:
        state.resolver_error = records._bounded_error_context(resolver_outcome.error)
        if not rt.effective_dry_run:
            _record_rejected_attempt(rt.context, rt.exec_file, rt.review_target, state.iteration, resolver_outcome)
        state.pending_dispositions = ()
        rt.context.log(
            f"[Review Loop] Halting review loop at iteration {state.iteration}: resolver failed: {state.resolver_error}"
        )
        return False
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
    if transition.pushed_head:
        rt.context.log(
            f"[Review Loop] Resolver pushed new head '{transition.pushed_head}' at iteration {state.iteration}; "
            "proceeding to re-review."
        )
    return True
