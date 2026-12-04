from __future__ import annotations

import dataclasses
import functools
import logging
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, NamedTuple

from sandbox_executor.agent_defaults import FALLBACK_AGENT
from sandbox_executor.budgets import StageTimer, load_budgets, resolve_review_ci_wait_seconds
from sandbox_executor.entrypoint.execution_workspace import workspace_mounted
from sandbox_executor.flow.calibrate_rerun import review_calibration_freshness
from sandbox_executor.flow.constants import CI_REGISTRATION_POLL_SECONDS
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.git_refs import _resolve_review_commit
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.ci import _extract_failed_ci_check_names, _wait_for_ci_registration, probe_ci_checks
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.github.forge import GitForge
from sandbox_executor.flow.github.pr import check_pr_mergeability, create_or_update_pr, format_review_git_trailers
from sandbox_executor.flow.github.pr_head import PR_HEAD_TIMEOUT_SECONDS
from sandbox_executor.flow.github.review_post import post_pr_review_consensus
from sandbox_executor.flow.ledger_warning import _warn_ledger_failure
from sandbox_executor.flow.review import (
    adjudication as review_adjudication,
)
from sandbox_executor.flow.review import (
    carried_findings,
    delta_review,
    ledger_commit,
    loop_state,
    records,
)
from sandbox_executor.flow.review.approval_fingerprint import approval_fingerprint_of, approval_record
from sandbox_executor.flow.review.approval_gates import IterationGates, gates_summary, record_iteration_gates
from sandbox_executor.flow.review.carried_findings import CarriedPass, merge_findings
from sandbox_executor.flow.review.ci_failure_routing import apply_last_classification, baseline_block_of
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs, inspect_ci
from sandbox_executor.flow.review.ci_noise_rerun import defect_check_names, rerun_noise_once
from sandbox_executor.flow.review.ci_timing_finding import gh_timing_seams, timing_gate_finding
from sandbox_executor.flow.review.ensemble import (
    _dispatch_review_ensemble,
    _ensemble_iteration,
    _resolve_reviewed_target,
    _semantic_pr_text,
)
from sandbox_executor.flow.review.fixed_run_failures import fixed_run_handover, mark_handed_over, settle_fixed_run
from sandbox_executor.flow.review.ids import build_review_id
from sandbox_executor.flow.review.ledger_commit import _advance_past_ledger_commit, _commit_pending_ledger_rows
from sandbox_executor.flow.review.local_test_finding import local_test_failure_finding
from sandbox_executor.flow.review.local_tests import _ReviewTestGate
from sandbox_executor.flow.review.loop_state import _ReviewLoopState, rejected_as, undisposed_findings
from sandbox_executor.flow.review.posting import PostRequest, decide_post, log_skipped_post, post_review_consensus
from sandbox_executor.flow.review.proxy_env import review_proxy_env
from sandbox_executor.flow.review.rejected_attempt_record import _record_rejected_attempt
from sandbox_executor.flow.review.resolver import (
    DispositionRecorder,
    ResolverInput,
    _invoke_resolver_pass,
    _lookup_introducing_action_id,
)
from sandbox_executor.flow.review.sync_points import sync_after_resolver_turn, sync_iteration_mergeability
from sandbox_executor.flow.review.verdict import (
    _finding_outcome_blockers,
    _loop_status,
    consensus_blockers,
    decide_returned_consensus,
    render_final_verdicts,
)
from sandbox_executor.flow.review.workspace import reviewers_sandboxed
from sandbox_executor.knowledge import append_action_event, compute_context_fingerprint
from sandbox_executor.ledger import (
    LedgerRewriteError,
    generate_action_id,
    parse_commit_trailers,
    try_append_ledger_line,
)
from sandbox_executor.review_accounting import accounting_of
from sandbox_executor.review_ensemble import (
    ConsensusVerdict,
    ReviewerResult,
    ReviewerStatus,
    _any_reviewer_objects,
    run_ensemble,
)
from sandbox_executor.review_report import (
    FindingRow,
    ci_failure_finding,
    collect_review_data,
    deserialize_finding_dispositions,
    finding_signature,
    resolve_report_title,
    review_data_summary,
    serialize_finding_disposition,
)
from sandbox_executor.review_target import classify_review_diff

logger = logging.getLogger(__name__)


_CONSENSUS_PASSTHROUGH_KEYS = (
    "mergeability",
    "ci_checks",
    "ci_wait",
    "trailers",
    "findings",
    "severity",
    "ensemble_verdict",
    "reviewers",
    "review_data",
    "dispositions",
    "no_convergence",
)


class _ConsensusMetadata(NamedTuple):
    agent: str
    model: str
    ensemble_size: int
    base_branch: str
    intent_data: dict[str, Any]
    target_commit: str
    approval_fingerprint: str | None
    consensus_status: str


class _LoopResultInputs(NamedTuple):
    review_target: str
    consensus_status: str
    approval_score: float
    consensus_data: dict[str, Any]
    gates: dict[str, Any]
    posting_res: dict[str, Any]
    post_error: str | None
    calibration_freshness: Any
    effective_dry_run: bool
    remaining_findings: list[FindingRow]


@dataclasses.dataclass
class _LoopRuntime:
    context: FlowContext
    repo_dir: str
    review_target: str
    target_branch: str
    effective_dry_run: bool
    github: GitForge
    proxy_env: dict[str, str]
    test_gate: _ReviewTestGate
    ci_seams: CiInspectionInputs
    recorder: DispositionRecorder
    exec_file: str
    run_ensemble_fn: Callable[..., list[ReviewerResult]] | None
    run_resolver_fn: Callable[..., Any] | None
    ensemble_size: int
    resolver_enabled: bool
    noise_rerun_enabled: bool
    iteration_budget_seconds: float
    clock: Callable[[], float]
    pr_text: tuple[str, str]
    skip_post: bool
    auto_pr: bool


def _build_iteration_action_record(
    state: _ReviewLoopState,
    review_target: str,
    findings_context: str,
    action_id: str,
    execution_id: str,
) -> dict[str, Any]:
    return {
        "action_id": action_id,
        "execution_id": execution_id,
        "action": f"Review Loop iteration {state.iteration} evaluation for {review_target}",
        "category": "code",
        "target": review_target,
        "outcome": "success" if state.ensemble_verdict is ConsensusVerdict.APPROVED else "failure",
        "entry_type": "action",
        "action_origin": "pr_review",
        "review_severity": state.severity if state.severity in ("critical", "important", "nit") else None,
        "review_iteration": state.iteration,
        "review_finding_ids": state.finding_ids if state.finding_ids else None,
        "labels": ["review", "review-loop", f"iteration-{state.iteration}"],
        "error_context": (
            records._bounded_error_context(findings_context) if (state.finding_ids or state.infra_error) else None
        ),
        "created_at": datetime.now(UTC).isoformat(),
    }


def _build_consensus_data(state: _ReviewLoopState, metadata: _ConsensusMetadata) -> dict[str, Any]:
    review_data = dataclasses.replace(collect_review_data(state.reviewers), dispositions=tuple(state.all_dispositions))
    return {
        "approved": state.consensus_reached,
        "status": metadata.consensus_status,
        "iterations": state.iteration,
        "max_review_iterations": state.last_label,
        "ci_checks": state.last_ci_status,
        "ci_wait": state.ci_wait.as_record() if state.ci_wait else None,
        "mergeability": state.last_mergeability,
        "mergeability_note": state.mergeability_note,
        "trailers": state.last_trailers_str,
        "findings": state.finding_ids,
        "severity": state.severity,
        "agent": metadata.agent,
        "model": metadata.model,
        "ensemble_size": metadata.ensemble_size,
        "ensemble_verdict": str(state.ensemble_verdict) if state.ensemble_verdict else None,
        "reviewers": [records._reviewer_summary(result) for result in state.reviewers],
        "review_data": review_data_summary(review_data, state.all_dispositions),
        "dispositions": [serialize_finding_disposition(d) for d in state.all_dispositions],
        "no_convergence": state.no_convergence,
        "base_branch": metadata.base_branch,
        "intent_data": metadata.intent_data,
        "target_commit": metadata.target_commit,
        "approval_fingerprint": metadata.approval_fingerprint,
        "pr_url": state.pr_res.get("pr_url"),
        "pr_number": state.pr_res.get("pr_number"),
    }


def _build_loop_result(state: _ReviewLoopState, inputs: _LoopResultInputs) -> dict[str, Any]:
    consensus = {
        "approved": state.consensus_reached,
        "score": inputs.approval_score,
        "iterations": state.iteration,
        "passes": state.passes,
        "max_review_iterations": state.last_label,
        "status": inputs.consensus_status,
        **approval_record(inputs.consensus_data),
        "gates": inputs.gates,
    }
    loop_result: dict[str, Any] = {
        "target": inputs.review_target,
        "approved": state.consensus_reached,
        "ready_for_maintainer_merge": state.consensus_reached,
        "consensus": consensus,
        "halted_for_human": False,
        "human_merge_gate_enforced": state.consensus_reached,
        "human_approval_command": f"holon review approve {inputs.review_target}",
        **{key: inputs.consensus_data[key] for key in _CONSENSUS_PASSTHROUGH_KEYS},
        "tests_failed": state.tests_failed,
        "total_iterations": state.iteration,
        "max_iterations": state.last_label,
        "posting": inputs.posting_res,
        "pr": state.pr_res,
        "iteration_summaries": state.iteration_summaries,
        "budget_breach": state.budget_breach,
        "consensus_blockers": list(state.blockers),
        "resolver_error": state.resolver_error,
        "blocked_on": state.blocked_on,
        "calibration_freshness": inputs.calibration_freshness,
    }
    if not inputs.effective_dry_run:
        loop_result["open_findings"] = carried_findings.serialize_open(
            inputs.remaining_findings, state.finding_action_ids
        )
    fallback_err = (
        f"resolver failed: {state.resolver_error}" if state.resolver_error else (state.blocked_on or {}).get("reason")
    )
    if state.pr_refusal_error or state.infra_error or inputs.post_error or fallback_err:
        loop_result["error"] = state.pr_refusal_error or state.infra_error or inputs.post_error or fallback_err
    return loop_result


def _build_ci_seams(
    rt_args: tuple[str, str, dict[str, str], GitForge, _ReviewTestGate],
    timing: tuple[float | None, float, float | None, Callable[[], float], Callable[[float], None]],
    defer_ci_settle: bool,
) -> CiInspectionInputs:
    repo_dir, review_target, proxy_env, github, test_gate = rt_args
    ci_reg_timeout, ci_poll_interval, ci_wait_budget, clock, sleep = timing
    wait_budget = resolve_review_ci_wait_seconds(os.environ) if ci_wait_budget is None else ci_wait_budget
    probe_ci = functools.partial(probe_ci_checks, repo_dir, review_target, proxy_env=proxy_env, github=github)
    ci_policy = CiWaitPolicy(wait_budget, ci_poll_interval, clock=clock, sleep=sleep)
    return CiInspectionInputs(
        repo_dir,
        review_target,
        proxy_env,
        github,
        test_gate,
        ci_policy,
        probe_ci,
        _wait_for_ci_registration,
        True,
        ci_reg_timeout,
        ci_poll_interval,
        clock,
        sleep,
        defer_ci_settle=defer_ci_settle,
    )


def _prepare_target_and_pr(rt: _LoopRuntime, state: _ReviewLoopState) -> dict[str, Any] | None:
    if rt.effective_dry_run:
        rt.context.log(f"[Review Loop] Dry run: the diff of '{rt.review_target}' is not measured.")
    else:
        diff_verdict, diff_detail = classify_review_diff(rt.repo_dir, rt.review_target, rt.target_branch)
        outcome = loop_state._apply_diff_verdict(state, diff_verdict, diff_detail, rt.review_target)
        rt.context.log(outcome.log_message)
        if outcome.immediate_refusal is not None:
            return records._refused_review_result(
                rt.review_target, state.first_label - 1, state.last_label, outcome.immediate_refusal
            )
        if state.pr_refusal_error is None:
            state.resolved_target, state.infra_error = _resolve_reviewed_target(rt.repo_dir, rt.review_target)
        if state.infra_error:
            rt.context.log(f"[Review Loop] {state.infra_error}.")
            state.pr_allowed, state.pr_res = False, {"success": False, "skipped": True, "reason": "review_refused"}
    rt.ci_seams = dataclasses.replace(rt.ci_seams, pr_allowed=state.pr_allowed)
    rt.pr_text = _semantic_pr_text(rt.context)
    if state.pr_allowed and rt.auto_pr and not rt.effective_dry_run and rt.github.available:
        try:
            state.pr_res = create_or_update_pr(
                repo_dir=rt.repo_dir,
                branch=rt.review_target,
                target_branch=rt.target_branch,
                title=rt.pr_text[0],
                body=rt.pr_text[1],
                proxy_env=rt.proxy_env,
                github=rt.github,
            )
            if state.pr_res.get("success"):
                rt.context.log(f"[Review Loop] PR {state.pr_res.get('action')} successful for '{rt.review_target}'.")
        except Exception as exc:
            logger.debug("Non-fatal PR create/update in review loop: %s", exc)
    return None


def _run_carried_pre_pass(rt: _LoopRuntime, state: _ReviewLoopState) -> None:
    if not (
        state.carried_rows and rt.resolver_enabled and state.resolved_target is not None and not rt.effective_dry_run
    ):
        return
    carried_pass = CarriedPass(
        rt.context, state.resolved_target, max(1, state.first_label - 1), rt.run_resolver_fn, rt.recorder
    )
    deps = carried_findings._CarriedPrePassDeps(
        probe_ci=rt.ci_seams.probe_ci,
        sync_target=lambda tgt: sync_after_resolver_turn(rt.context, tgt, rt.target_branch, carried_pass.iteration),
        record_rejected=lambda it, out: _record_rejected_attempt(rt.context, rt.exec_file, rt.review_target, it, out),
    )
    pre = carried_findings._run_pre_iteration_carried_pass(
        state.carried_rows, state.finding_action_ids, carried_pass, deps
    )
    state.carried_rows, state.pending_dispositions, state.blocked_on = (
        pre.carried_rows,
        pre.pending_dispositions,
        pre.blocked_on,
    )
    state.carried_head_changed, state.carried_failed = pre.head_changed, bool(pre.resolver_error)
    state.resolver_error = records._bounded_error_context(pre.resolver_error) if pre.resolver_error else None
    if pre.head_changed and pre.head_sha:
        state.resolved_target = dataclasses.replace(state.resolved_target, head_sha=pre.head_sha)


def _sync_and_review_iteration(
    rt: _LoopRuntime, state: _ReviewLoopState
) -> tuple[review_adjudication.Adjudication, bool]:
    mp = functools.partial(
        check_pr_mergeability, rt.repo_dir, rt.review_target, rt.target_branch, rt.proxy_env, github=rt.github
    )
    resolved_target, mergeability, is_dirty, sync_err = sync_iteration_mergeability(
        rt.context, state.resolved_target, rt.target_branch, state.iteration, mp
    )
    loop_state._apply_mergeability(state, resolved_target, mergeability, is_dirty, sync_err)
    if state.mergeability_note:
        rt.context.log(f"[Review Loop] {state.mergeability_note}")
    state.reviewers, state.ensemble_verdict, container_verdict = [], None, None
    if not rt.effective_dry_run and state.resolved_target is not None and state.infra_error is None:
        iter_pr_text = review_adjudication._augment_pr_text_with_rejected(
            rt.pr_text, tuple(state.rejected_history.values())
        )
        delta_review.begin_review_pass(rt.context, rt.repo_dir, state.resolved_target.head_sha, state.iteration)
        if rt.run_ensemble_fn is not None or reviewers_sandboxed():
            ensemble_fn = rt.run_ensemble_fn or run_ensemble
            state.reviewers, state.infra_error = _ensemble_iteration(
                rt.context,
                state.resolved_target,
                rt.target_branch,
                state.iteration,
                iter_pr_text,
                ensemble_fn,
                rt.ensemble_size,
            )
        else:
            state.reviewers, container_verdict, state.infra_error = _dispatch_review_ensemble(
                rt.context, state.resolved_target, state.iteration, rt.ensemble_size
            )
    adjudication = review_adjudication._filter_adjudicated_findings(state.reviewers, state.rejected_history)
    state.blockers = consensus_blockers(state.reviewers, container_verdict, adjudication)
    for blocker in state.blockers:
        rt.context.log(f"[Review Loop] Consensus blocked at iteration {state.iteration}: {blocker}.")
    reviewer_objected = (
        _any_reviewer_objects(state.reviewers)
        or bool(collect_review_data(state.reviewers).findings)
        or bool(state.blockers)
    )
    return adjudication, reviewer_objected


def _inspect_ci_and_record_gates(
    rt: _LoopRuntime, state: _ReviewLoopState, iteration_timer: StageTimer, reviewer_objected: bool
) -> bool:
    ci_inputs = dataclasses.replace(
        rt.ci_seams,
        iteration_timer=iteration_timer,
        reviewer_objected=reviewer_objected,
        is_dirty=state.is_dirty,
        missing_ref=state.missing_ref,
        effective_dry_run=rt.effective_dry_run,
        infra_failed=state.infra_error is not None,
        ci_wait=state.ci_wait,
    )
    ci = inspect_ci(ci_inputs, rt.context)
    if rt.noise_rerun_enabled:
        ci = rerun_noise_once(rt.context, ci_inputs, ci, state.reviewed_head_sha)
    state.last_ci_status, state.ci_wait, state.tests_failed = ci.ci_status, ci.ci_wait, ci.tests_failed
    state.tests_not_measured |= ci.tests_not_measured
    mergeable = None if state.missing_ref else not state.is_dirty
    carried_findings._clear_stale_ci_in_loop(rt.context, state, ci.ci_finding)
    # why: added after reviewer_objected and stale CI clearing so CI fast path, dry runs, and green CI never see them.
    recorded = (*state.all_dispositions, *state.pending_dispositions, *state.rejected_history.values())
    for blocker in _finding_outcome_blockers(
        state.reviewers, merge_findings(state.iter_findings, state.carried_rows), recorded
    ):
        rt.context.log(f"[Review Loop] Consensus blocked at iteration {state.iteration}: {blocker}.")
        state.blockers.append(blocker)
    if ci.decides:
        state.ensemble_verdict = decide_returned_consensus(
            state.reviewers, rt.ensemble_size, mergeable, ci.ci_green, state.blockers
        )
    if (
        not rt.effective_dry_run
        and state.infra_error is None
        and state.resolved_target is not None
        and state.resolved_target.head_sha
    ):
        gate_base = state.effective_base_branch
        fingerprint_of = functools.partial(approval_fingerprint_of, rt.repo_dir, base_branch=gate_base)
        gate_facts = (
            state.reviewers,
            rt.ensemble_size,
            mergeable,
            state.blockers,
            ci.ci_green,
            state.last_ci_status,
            gate_base,
        )
        scoped = delta_review.current_decision(rt.context).scoped or bool(rt.context.review_scope_paths)
        facts = IterationGates(
            state.resolved_target.head_sha,
            state.iteration,
            *gate_facts,
            fingerprint_of=fingerprint_of,
            mode="scoped" if scoped else "full",
        )
        record_iteration_gates(rt.context, facts, state.ensemble_verdict)
        apply_last_classification(rt.context, state.resolved_target.head_sha)
        state.blocked_on = baseline_block_of(rt.context, state.resolved_target.head_sha)
        delta_review.end_review_pass(rt.context, state.resolved_target.head_sha, state.reviewers, rt.ensemble_size)
    return ci.ci_finding


def _record_iteration_ledger(
    rt: _LoopRuntime, state: _ReviewLoopState, ci_finding: bool, iteration_timer: StageTimer
) -> bool:
    collected = loop_state._collect_iteration_findings(state, ci_finding)
    state.last_trailers_str = format_review_git_trailers(
        "pr_review", state.iteration, collected.finding_ids, collected.severity
    )
    state.last_trailers_dict = parse_commit_trailers(state.last_trailers_str)
    action_record = _build_iteration_action_record(
        state,
        rt.review_target,
        collected.findings_context,
        generate_action_id("ACT-REV"),
        f"REV-ITR-{state.iteration}-{int(time.time())}",
    )
    if rt.effective_dry_run:
        state.suppressed_ledger_records += 1 + len(collected.infra_ids)
    else:
        records.record_review_action(rt.context, rt.exec_file, action_record)
        records._record_reviewer_rows(
            rt.context, rt.review_target, state.iteration, state.reviewers, finding_action_ids=state.finding_action_ids
        )
        records._record_infrastructure_findings(
            rt.context,
            rt.exec_file,
            rt.review_target,
            state.iteration,
            collected.infra_ids,
            records._bounded_error_context(collected.findings_context),
            finding_action_ids=state.finding_action_ids,
        )
    iteration_timer.stop()
    iteration_breached = iteration_timer.breached()
    iteration_line = f"iteration {state.iteration} " + iteration_timer.summary("failed" if iteration_breached else "ok")
    state.iteration_summaries.append(iteration_line)
    rt.context.log(f"[Review Loop] {iteration_line}")
    return iteration_breached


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


def _run_iteration_loop(rt: _LoopRuntime, state: _ReviewLoopState) -> None:
    if state.pr_refusal_error:
        rt.context.log("[Review Loop] Halting review loop without consensus: the empty-diff guard refused the PR.")
    while not state.halted_before_loop and state.iteration < state.last_label:
        boundary = "" if state.iteration >= 1 else f"before iteration {state.iteration + 1}"
        last_commit = (
            None if rt.effective_dry_run else _commit_pending_ledger_rows(rt.context, state.iteration, boundary)
        )
        state.resolved_target, state.prev_head_sha = _advance_past_ledger_commit(
            state.resolved_target, state.prev_head_sha, last_commit
        )
        if last_commit is not None:
            rt.test_gate.advance_ledger_head(last_commit.parent, last_commit.sha)
        state.iteration += 1
        rt.context.log(
            f"[Review Loop] Starting review iteration {state.iteration}/{state.last_label} "
            f"for target '{rt.review_target}'."
        )
        iteration_timer = StageTimer("review", rt.iteration_budget_seconds, clock=rt.clock)
        adjudication, reviewer_objected = _sync_and_review_iteration(rt, state)
        ci_finding = _inspect_ci_and_record_gates(rt, state, iteration_timer, reviewer_objected)
        iteration_breached = _record_iteration_ledger(rt, state, ci_finding, iteration_timer)
        exit_decision = loop_state._evaluate_iteration_exit(
            state, iteration_breached, iteration_timer, rt.effective_dry_run
        )
        if exit_decision.should_break:
            if exit_decision.clear_scope_paths:
                rt.context.review_scope_paths = []
            rt.context.log(exit_decision.log_message)
            break
        if not _run_resolver_step(rt, state, adjudication, ci_finding):
            break


def _flush_post_loop_dispositions(rt: _LoopRuntime, state: _ReviewLoopState) -> list[FindingRow]:
    if rt.resolver_enabled and not rt.effective_dry_run and state.pending_dispositions:
        state.suppressed_ledger_records += rt.recorder.record(state.iteration, state.pending_dispositions)
    remaining_findings = [
        row
        for row in merge_findings(
            state.iter_findings or collect_review_data(state.reviewers).findings, state.carried_rows
        )
        if finding_signature(row.severity, row.path, row.line, row.summary) not in state.recorded_disposition_keys
    ]
    if (
        rt.resolver_enabled
        and not rt.effective_dry_run
        and not (state.resolver_error or state.blocked_on)
        and remaining_findings
    ):
        fallback_dispositions = [
            state.open_dispositions.get(finding_signature(d.severity, d.path, d.line, d.summary), d)
            for d in deserialize_finding_dispositions([], remaining_findings, state.finding_action_ids)
        ]
        state.suppressed_ledger_records += rt.recorder.record(state.iteration, fallback_dispositions)
    return remaining_findings


def _post_terminal_consensus(
    rt: _LoopRuntime,
    state: _ReviewLoopState,
    consensus_data: dict[str, Any],
    consensus_status: str,
) -> tuple[dict[str, Any], str | None, str | None, str, float]:
    posting_res: dict[str, Any] = {}
    post_error: str | None = None
    decision = decide_post(loop_state._build_post_facts(state, rt.effective_dry_run, rt.skip_post))
    if decision.count_suppressed:
        state.suppressed_ledger_records += 1
    if decision.post:
        post_error, posting_res = post_review_consensus(
            functools.partial(post_pr_review_consensus, github=rt.github),
            rt.context,
            rt.exec_file,
            PostRequest(
                repo_dir=rt.repo_dir,
                review_target=rt.review_target,
                consensus_data=consensus_data,
                proxy_env=rt.proxy_env,
                reviewers=state.reviewers,
                title=resolve_report_title(rt.context.intent_data, state.resolved_target, rt.review_target),
                iteration=state.iteration,
                mergeability_probe=functools.partial(check_pr_mergeability, github=rt.github),
            ),
        )
    else:
        log_skipped_post(rt.context, rt.review_target, decision)
    _, consensus_status, approval_score = loop_state._apply_post_error(state, post_error, posting_res, consensus_status)
    return posting_res, post_error, decision.reason or None, consensus_status, approval_score


def _record_final_ledger_rows(
    rt: _LoopRuntime, state: _ReviewLoopState, halt_reasons: list[str], post_withheld_reason: str | None
) -> None:
    review_exec_id = build_review_id(rt.context.agent)
    final_verdicts = f"final verdicts: {render_final_verdicts(state.reviewers)}"
    summary_text = (
        f"Review Loop reached consensus approval after {state.iteration} iteration(s); PR ready for maintainer merge"
        if state.consensus_reached
        else f"Review Loop halted without consensus after {state.iteration} iteration(s)"
        + (f": {'; '.join(halt_reasons)}" if halt_reasons else "")
    )
    summary_entry = {
        "execution_id": review_exec_id,
        "plan_branch": rt.context.plan_branch or rt.review_target,
        "execution_branch": rt.review_target,
        "agent": rt.context.agent,
        "agent_version": "1.4.0",
        "model": rt.context.model,
        "status": "approved" if state.consensus_reached else "failed",
        "entry_type": "summary",
        "summary": f"{summary_text}; {final_verdicts}",
        "created_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
        "total_iterations": state.iteration,
        "max_iterations": state.last_label,
        "ci_checks_summary": state.last_ci_status,
        "trailers": state.last_trailers_dict,
        "review_post_withheld": post_withheld_reason,
    }
    if rt.effective_dry_run:
        state.suppressed_ledger_records += 2
        rt.context.log(
            f"[Review Loop] Dry run: {state.suppressed_ledger_records} ledger record(s) not appended to {rt.exec_file}."
        )
        return
    try_append_ledger_line(rt.exec_file, summary_entry, label="Stage 4 review summary", log_fn=rt.context.log)
    try:
        append_action_event(
            {
                "execution_id": review_exec_id,
                "action": f"Review Loop executed for {rt.review_target}",
                "category": "test",
                "target": rt.review_target,
                "verdict": "success" if state.consensus_reached else "failure",
                "outcome": "success" if state.consensus_reached else "failure",
                "entry_type": "action",
                "context_fingerprint": compute_context_fingerprint(
                    target=rt.review_target, tool=rt.context.agent, command_prefix="review-loop"
                ),
                "labels": ["review", "review-loop", rt.context.agent],
                "error_context": (
                    None
                    if state.consensus_reached
                    else f"Consensus failed: findings={state.finding_ids}"
                    + (f"; {'; '.join(halt_reasons)}" if halt_reasons else "")
                    + f"; {final_verdicts}"
                ),
            },
            ledger_path=rt.exec_file,
            project_db_path=os.path.join(rt.repo_dir, "holon-knowledge", ".index", "action_index.db"),
        )
    except LedgerRewriteError:
        raise
    except Exception as exc:
        _warn_ledger_failure(rt.context, "Stage 4 review action event", rt.exec_file, exc)


def _finalize_loop(rt: _LoopRuntime, state: _ReviewLoopState) -> dict[str, Any]:
    remaining_findings = _flush_post_loop_dispositions(rt, state)
    if (
        not state.consensus_reached
        and state.pr_refusal_error is None
        and state.infra_error is None
        and state.iteration >= state.last_label
    ):
        rt.context.log(f"[Review Loop] Iteration budget ({state.budget}) exhausted without consensus.")
    not_measured = state.tests_not_measured or (rt.effective_dry_run and state.passes > 0 and not state.finding_ids)
    consensus_status = _loop_status(
        state.consensus_reached,
        state.ensemble_verdict,
        state.halted_before_loop,
        state.is_dirty,
        not_measured,
    )
    current_commit_sha = state.reviewed_head_sha or "HEAD"
    try:
        if current_commit_sha == "HEAD":
            current_commit_sha = _resolve_review_commit(
                rt.repo_dir, rt.review_target, fetch=not (rt.effective_dry_run or workspace_mounted())
            )
    except Exception as exc:
        logger.debug("Could not resolve the reviewed commit for %s: %s", rt.review_target, exc)
    base_branch = state.effective_base_branch
    fingerprint = (
        approval_fingerprint_of(rt.repo_dir, current_commit_sha, base_branch) if state.consensus_reached else None
    )
    consensus_data = _build_consensus_data(
        state,
        _ConsensusMetadata(
            rt.context.agent or FALLBACK_AGENT,
            rt.context.model or "inherit",
            rt.ensemble_size,
            base_branch,
            rt.context.intent_data,
            current_commit_sha,
            fingerprint,
            consensus_status,
        ),
    )
    posting_res, post_error, post_withheld_reason, consensus_status, approval_score = _post_terminal_consensus(
        rt, state, consensus_data, consensus_status
    )
    calibration_freshness = review_calibration_freshness(rt.context, str(state.pr_res.get("pr_number") or "") or None)
    halt_reasons = loop_state._build_halt_reasons(state, post_error, consensus_status)
    _record_final_ledger_rows(rt, state, halt_reasons, post_withheld_reason)
    ledger_commit._suppress_if_empty_pre_iter(
        rt.context, state.passes, state.carried_head_changed, bool(state.carried_failed or state.blocked_on)
    )
    if not rt.effective_dry_run:
        _commit_pending_ledger_rows(rt.context, state.iteration, push=False)
    return _build_loop_result(
        state,
        _LoopResultInputs(
            rt.review_target,
            consensus_status,
            approval_score,
            consensus_data,
            gates_summary(rt.context),
            posting_res,
            post_error,
            calibration_freshness,
            rt.effective_dry_run,
            remaining_findings,
        ),
    )


def run_review_loop(  # noqa: PLR0913
    context: FlowContext,
    target: str | None = None,
    max_iterations: int = 25,
    ensemble_size: int = 3,
    auto_pr: bool = True,
    dry_run: bool = False,
    ci_registration_timeout: float | None = None,
    ci_poll_interval: float = CI_REGISTRATION_POLL_SECONDS,
    ci_wait_budget: float | None = None,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    *,
    run_ensemble_fn: Callable[..., list[ReviewerResult]] | None = None,
    run_resolver_fn: Callable[..., Any] | None = None,
    skip_post: bool = False,
    defer_ci_settle: bool = False,
    first_iteration: int = 1,
    ledger_file: str | None = None,
    github: GitForge | None = None,
) -> dict[str, Any]:
    ledger_commit._set_ledger_commit_suppressed(context, False)
    clock, sleep = clock or time.monotonic, sleep or time.sleep
    review_target = str(target or context.execution_branch or context.intent_branch or "HEAD").strip()
    repo_dir, target_branch = context.target_worktree, context.intent_data.get("target_branch", "main")
    effective_dry_run = bool(dry_run or context.dry_run)
    proxy_env = dict(github.proxy_env or {}) if github is not None else review_proxy_env(context)
    github = github or GitHubAdapter(repo_dir, proxy_env)
    pr_head = functools.partial(github.pr_head_sha, timeout=PR_HEAD_TIMEOUT_SECONDS)
    test_gate = _ReviewTestGate(context, repo_dir, target=review_target, pr_head=pr_head, proxy_env=proxy_env)
    _, tests_failed = test_gate.stage_3_evidence
    budget = max(1, max_iterations or context.max_review_iterations or 25)
    state = _ReviewLoopState.create(
        first_iteration, budget, tests_failed, review_target=review_target, target_branch=target_branch
    )
    exec_file = ledger_file or os.path.join(repo_dir, "holon-knowledge", "ledger", "executions.jsonl")
    ci_seams = _build_ci_seams(
        (repo_dir, review_target, proxy_env, github, test_gate),
        (ci_registration_timeout, ci_poll_interval, ci_wait_budget, clock, sleep),
        defer_ci_settle,
    )
    recorder = DispositionRecorder(
        context,
        exec_file,
        review_target,
        state.finding_action_ids,
        state.recorded_disposition_keys,
        state.all_dispositions,
        effective_dry_run=effective_dry_run,
    )
    state.carried_rows, carried_ids = carried_findings.deserialize_carried(context.carried_review_findings)
    state.finding_action_ids.update(carried_ids)
    rt = _LoopRuntime(
        context,
        repo_dir,
        review_target,
        target_branch,
        effective_dry_run,
        github,
        proxy_env,
        test_gate,
        ci_seams,
        recorder,
        exec_file,
        run_ensemble_fn,
        run_resolver_fn,
        ensemble_size,
        (run_resolver_fn is not None) or (not reviewers_sandboxed()),
        (run_ensemble_fn is not None) or (not reviewers_sandboxed()),
        load_budgets(os.environ).stage_seconds("review_iteration"),
        clock,
        ("", ""),
        skip_post,
        auto_pr,
    )
    if (refused := _prepare_target_and_pr(rt, state)) is not None:
        return refused
    _run_carried_pre_pass(rt, state)
    _run_iteration_loop(rt, state)
    return _finalize_loop(rt, state)


def _reviewers_objected(loop_res: dict[str, Any]) -> bool:
    return any(
        r.get("status") == str(ReviewerStatus.COMPLETED)
        and (r.get("verdict") != "APPROVED" or any((r.get("counts") or {}).values()))
        for r in loop_res.get("reviewers") or []
    )


def _review_window(context: FlowContext) -> tuple[int, int]:
    done = max(0, context.review_iterations_done)
    return done + 1, context.max_review_iterations - done


def _run_engine_review_loop(context: FlowContext, *, github: GitForge | None = None) -> dict[str, Any]:
    """Run the remaining engine passes of Stage 4, continuing the checkpointed count; dispatch nothing when spent.

    ``github`` is the stage's adapter, handed to every pass of the loop.

    The engine's checkpoint save after Stage 4 persists the updated count, whatever the stage outcome.
    """
    first_label, remaining = _review_window(context)
    if remaining <= 0:
        err = (
            f"the review iteration budget ({context.max_review_iterations}) is exhausted after "
            f"{context.review_iterations_done} iteration(s)."
        )
        context.log(f"[Review Loop] Not dispatching: {err}")
        # iterations = label of the latest pass already run (the clamped checkpointed count); passes = 0 dispatches.
        done = first_label - 1
        consensus = {"approved": False, "score": 0.0, "iterations": done, "passes": 0, "status": "failed"}
        return {"consensus": consensus, "total_iterations": done, "error": err, "accounting": accounting_of(context)}
    loop_res = run_review_loop(
        context=context,
        target=context.execution_branch,
        max_iterations=remaining,
        ensemble_size=context.review_ensemble_size,
        dry_run=context.dry_run,
        first_iteration=first_label,
        github=github,
    )
    context.review_iterations_done = max(context.review_iterations_done, int(loop_res.get("total_iterations") or 0))
    if "open_findings" in loop_res:  # Saved with the checkpoint after Stage 4, so a resume resolves them first.
        context.carried_review_findings = list(loop_res["open_findings"])
    loop_res["accounting"] = accounting_of(context)  # None (rendered "not recorded") when nothing was counted.
    return loop_res
