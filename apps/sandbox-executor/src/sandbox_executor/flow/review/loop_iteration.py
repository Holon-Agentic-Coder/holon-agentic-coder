from __future__ import annotations

import dataclasses
import functools
from typing import Any

from sandbox_executor.agent_defaults import harness_detection_disabled
from sandbox_executor.budgets import StageTimer, format_stage_summary
from sandbox_executor.flow.github.adapter import parse_gh_json
from sandbox_executor.flow.github.forge import GitForge
from sandbox_executor.flow.github.pr import check_pr_mergeability, create_or_update_pr, format_review_git_trailers
from sandbox_executor.flow.review import adjudication as review_adjudication
from sandbox_executor.flow.review import carried_findings, delta_review, ensemble, loop_state, records, sync_points
from sandbox_executor.flow.review import verdict as review_verdict
from sandbox_executor.flow.review.adjudication_turn import _begin_pass, _begin_turn, _settle_and_adjudicate
from sandbox_executor.flow.review.approval_fingerprint import approval_fingerprint_of
from sandbox_executor.flow.review.approval_gates import (
    IterationGates,
    record_iteration_gates,
    reusable_approved_reviewers,
)
from sandbox_executor.flow.review.budget_window import _can_continue_review_loop, _record_reused_pass_count
from sandbox_executor.flow.review.ci_failure_routing import apply_last_classification, baseline_block_of
from sandbox_executor.flow.review.ci_inspection import inspect_ci
from sandbox_executor.flow.review.ci_noise_rerun import rerun_noise_once
from sandbox_executor.flow.review.ensemble import _dispatch_review_ensemble, _resolve_reviewed_target
from sandbox_executor.flow.review.iteration_attribution import _attributed_iteration, _reviewer_ensemble_phase
from sandbox_executor.flow.review.iteration_ids import build_iteration_execution_id
from sandbox_executor.flow.review.ledger_commit import _commit_pending_ledger_rows, _review_push_batching_suspended
from sandbox_executor.flow.review.loop_concurrency import _bound_iteration_ensemble
from sandbox_executor.flow.review.loop_exit import _evaluate_loop_exit
from sandbox_executor.flow.review.loop_iteration_events import _mergeability_probe
from sandbox_executor.flow.review.loop_resolver_step import _carried_pass_after_redecision, _run_resolver_step
from sandbox_executor.flow.review.loop_runtime import _build_iteration_action_record, _LoopRuntime
from sandbox_executor.flow.review.pr_closing_guard import guard_closing_issue
from sandbox_executor.flow.review.pr_closing_keyword import _apply_partial_intent_refs
from sandbox_executor.flow.review.published_answers import landed_answers
from sandbox_executor.flow.review.rejected_attempt_record import _record_rejected_attempt
from sandbox_executor.flow.review.review_head import _follow_ledger_commit
from sandbox_executor.flow.review.stall_guard import _handle_all_stall_round
from sandbox_executor.flow.review.streaming_dispatch import _run_streaming_pass
from sandbox_executor.flow.review.streaming_drops import _record_single_resolver_mixed_drop
from sandbox_executor.flow.review.swallowed_review_failure import _logged_pr_creation_failure
from sandbox_executor.flow.review.sync_points import sync_after_resolver_turn, sync_iteration_mergeability
from sandbox_executor.flow.review.targeted_local_tests import _record_iteration_row, _recording_gate_runs
from sandbox_executor.flow.review.verdict import decide_returned_consensus
from sandbox_executor.ledger import generate_action_id, parse_commit_trailers
from sandbox_executor.review_ensemble import run_ensemble
from sandbox_executor.review_ensemble_support import _has_reviewer_objection
from sandbox_executor.review_pr_open import open_review_pr
from sandbox_executor.review_report import collect_review_data
from sandbox_executor.review_target import classify_review_diff


def _is_merged_pr_payload(data: Any) -> bool:
    state = str(data.get("state") or "").upper() if isinstance(data, dict) else ""
    return state == "MERGED" or (state == "CLOSED" and bool(data.get("mergedAt") or data.get("mergeCommit")))


def _probe_closed_merge(github: GitForge, branch: str, pr_number: int | None) -> tuple[bool, int | None]:
    try:
        proc = github.gh(["pr", "view", branch, "--json", "number,state,mergedAt,mergeCommit"])
    except (OSError, ValueError):
        return False, None
    extra = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    if isinstance(extra, dict) and _is_merged_pr_payload(extra):
        return True, extra.get("number") or pr_number
    return False, None


def _mergeability_is_merged(rt: _LoopRuntime, mergeability: dict[str, Any]) -> tuple[bool, int | None]:
    if rt.effective_dry_run:
        return False, None
    pr_state, pr_number = str(mergeability.get("pr_state") or "").upper(), mergeability.get("pr_number")
    res: tuple[bool, int | None] = (False, None)
    if pr_state == "MERGED":
        res = (True, pr_number)
    elif pr_state == "CLOSED" and rt.github.available:
        res = _probe_closed_merge(rt.github, rt.review_target, pr_number)
    if res[0]:
        rt.context.log(f"[Review Loop] PR for '{rt.review_target}' is already merged; finishing review loop cleanly.")
    return res


def _attempt_pr_create(rt: _LoopRuntime) -> dict[str, Any]:
    try:
        return guard_closing_issue(create_or_update_pr, rt.context)(
            rt.repo_dir, rt.review_target, rt.target_branch, *rt.pr_text, rt.proxy_env, github=rt.github
        )
    except Exception as exc:
        return _logged_pr_creation_failure(exc)


def _prepare_target_and_pr(rt: _LoopRuntime, state: loop_state._ReviewLoopState) -> dict[str, Any] | None:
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
    rt.pr_text = _apply_partial_intent_refs(rt, ensemble._semantic_pr_text(rt.context))
    if state.pr_allowed and rt.auto_pr and not rt.effective_dry_run and rt.github.available:
        attempt = functools.partial(_attempt_pr_create, rt)
        state.pr_res, state.infra_error = open_review_pr(attempt, rt.context.log, rt.review_target)
    return None


def _sync_carried_target(rt: _LoopRuntime, target: Any, iteration: int) -> tuple[Any, str | None]:
    with _review_push_batching_suspended(rt.context):
        return sync_after_resolver_turn(rt.context, target, rt.target_branch, iteration)


def _run_carried_pre_pass(rt: _LoopRuntime, state: loop_state._ReviewLoopState) -> None:
    unsynced = state.resolved_target
    if (target := sync_points._sync_before_carried_pass(rt, state)) is None:
        return
    carried_pass = _carried_pass_after_redecision(rt, state, target)
    deps = carried_findings._CarriedPrePassDeps(
        probe_ci=rt.ci_seams.probe_ci,
        sync_target=lambda tgt: _sync_carried_target(rt, tgt, carried_pass.iteration),
        record_rejected=lambda it, out: _record_rejected_attempt(rt.context, rt.exec_file, rt.review_target, it, out),
    )
    with _recording_gate_runs(rt, carried_pass.iteration):
        pre = carried_findings._run_pre_iteration_carried_pass(
            state.carried_rows, state.finding_action_ids, carried_pass, deps
        )
    state.carried_rows, state.pending_dispositions = pre.carried_rows, pre.pending_dispositions
    _record_single_resolver_mixed_drop(rt, state, pre.outcome, carried_pass.iteration)
    state.blocked_on = pre.blocked_on
    state.carried_head_changed, state.carried_failed = pre.head_changed or target != unsynced, bool(pre.resolver_error)
    state.resolver_error = records._bounded_error_context(pre.resolver_error) if pre.resolver_error else None
    if pre.head_changed and pre.head_sha:
        state.resolved_target = dataclasses.replace(carried_pass.target, head_sha=pre.head_sha)


def _sync_mergeability_guarded(
    rt: _LoopRuntime, state: loop_state._ReviewLoopState, initial: dict[str, Any] | None
) -> tuple[bool, int | None]:
    base = functools.partial(
        check_pr_mergeability, rt.repo_dir, rt.review_target, rt.target_branch, rt.proxy_env, github=rt.github
    )
    mp = functools.partial(_mergeability_probe, base, rt, state)
    cached = [mp() if initial is None else initial]
    if (merged_info := _mergeability_is_merged(rt, cached[0]))[0]:
        return merged_info
    target, m, dirty, err = sync_iteration_mergeability(
        rt.context, state.resolved_target, rt.target_branch, state.iteration, lambda: cached.pop() if cached else mp()
    )
    loop_state._apply_mergeability(state, target, m, dirty, err)
    return _mergeability_is_merged(rt, m)


def _sync_and_review_iteration(
    rt: _LoopRuntime, state: loop_state._ReviewLoopState, initial_mergeability: dict[str, Any] | None = None
) -> tuple[review_adjudication.Adjudication | None, bool, tuple[bool, int | None]]:
    merged_info = _sync_mergeability_guarded(rt, state, initial_mergeability)
    if merged_info[0]:
        return None, False, merged_info
    if state.mergeability_note:
        rt.context.log(f"[Review Loop] {state.mergeability_note}")
    state.reviewers, state.ensemble_verdict, container_verdict = [], None, None
    if not rt.effective_dry_run and state.resolved_target is not None and state.infra_error is None:
        reused = reusable_approved_reviewers(rt.context, rt.repo_dir, state.resolved_target.head_sha, rt.ensemble_size)
        if reused is not None:
            state.reviewers = reused
            rt.context.log(f"[Review Loop] DiffGate holds at iteration {state.iteration}; skipping ensemble dispatch.")
        else:
            rt.counted_passes += 1
            size, pr_text = _begin_pass(rt, state)
            with _reviewer_ensemble_phase(rt.context, rt.clock):
                if rt.run_ensemble_fn is not None or harness_detection_disabled():
                    bound_fn = _bound_iteration_ensemble(rt.run_ensemble_fn, run_ensemble, rt.reviewer_concurrency)
                    state.reviewers, state.infra_error = ensemble._ensemble_iteration(
                        rt.context, state.resolved_target, rt.target_branch, state.iteration, pr_text, bound_fn, size
                    )
                else:
                    state.reviewers, container_verdict, state.infra_error = _dispatch_review_ensemble(
                        rt.context, state.resolved_target, state.iteration, size
                    )
    adjudication = _settle_and_adjudicate(rt.context, state)
    state.blockers = review_verdict.consensus_blockers(state.reviewers, container_verdict, adjudication)
    for blocker in state.blockers:
        rt.context.log(f"[Review Loop] Consensus blocked at iteration {state.iteration}: {blocker}.")
    findings = collect_review_data(state.reviewers).findings
    reviewer_objected = _has_reviewer_objection(state.reviewers) or bool(findings) or bool(state.blockers)
    return adjudication, reviewer_objected, (False, None)


def _inspect_ci_and_record_gates(
    rt: _LoopRuntime, state: loop_state._ReviewLoopState, iteration_timer: StageTimer, reviewer_objected: bool
) -> bool:
    ci_inputs = dataclasses.replace(
        rt.ci_seams,
        iteration_timer=iteration_timer,
        reviewer_objected=reviewer_objected,
        is_dirty=state.is_dirty,
        missing_ref=state.missing_ref,
        effective_dry_run=rt.effective_dry_run,
        infra_failed=state.infra_error is not None or ensemble._quota_stopped(rt.context, state),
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
    recorded = (*landed_answers(rt.context, state), *state.rejected_history.values())
    for blocker in review_verdict._finding_outcome_blockers(
        state.reviewers, carried_findings.merge_findings(state.iter_findings, state.carried_rows), recorded
    ):
        rt.context.log(f"[Review Loop] Consensus blocked at iteration {state.iteration}: {blocker}.")
        state.blockers.append(blocker)
    if ci.decides:
        state.ensemble_verdict = decide_returned_consensus(
            state.reviewers, rt.ensemble_size, mergeable, ci.ci_green, state.blockers
        )
    head_sha = state.resolved_target.head_sha if state.resolved_target else None
    if not rt.effective_dry_run and state.infra_error is None and head_sha:
        gate_base = state.effective_base_branch
        fingerprint_of = functools.partial(approval_fingerprint_of, rt.repo_dir, base_branch=gate_base)
        scoped = delta_review.current_decision(rt.context).scoped or bool(rt.context.review_scope_paths)
        facts = IterationGates(
            head_sha,
            state.iteration,
            state.reviewers,
            rt.ensemble_size,
            mergeable,
            state.blockers,
            ci.ci_green,
            state.last_ci_status,
            gate_base,
            fingerprint_of=fingerprint_of,
            mode="scoped" if scoped else "full",
        )
        record_iteration_gates(rt.context, facts, state.ensemble_verdict)
        apply_last_classification(rt.context, head_sha)
        state.blocked_on = baseline_block_of(rt.context, head_sha)
        delta_review.end_review_pass(rt.context, head_sha, state.reviewers, rt.ensemble_size)
    return ci.ci_finding


def _record_iteration_ledger(
    rt: _LoopRuntime, state: loop_state._ReviewLoopState, ci_finding: bool, iteration_timer: StageTimer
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
        build_iteration_execution_id(state.iteration),
    )
    if rt.effective_dry_run:
        state.suppressed_ledger_records += 1 + len(collected.infra_ids)
    else:
        _record_iteration_row(rt, action_record)
        records._record_reviewer_rows(
            rt.context,
            rt.review_target,
            state.iteration,
            state.reviewers,
            finding_action_ids=state.finding_action_ids,
            exec_file=rt.exec_file,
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
    status = "failed" if iteration_breached else "ok"
    stage_summary = format_stage_summary(
        iteration_timer.stage, status, iteration_timer.elapsed(), iteration_timer.budget_seconds
    )
    iteration_line = f"iteration {state.iteration} {stage_summary}"
    state.iteration_summaries.append(iteration_line)
    rt.context.log(f"[Review Loop] {iteration_line}")
    return iteration_breached


def _prepare_iteration_head(
    rt: _LoopRuntime, state: loop_state._ReviewLoopState
) -> tuple[dict[str, Any] | None, tuple[bool, int | None]]:
    if rt.effective_dry_run:
        return None, (False, None)
    initial = check_pr_mergeability(rt.repo_dir, rt.review_target, rt.target_branch, rt.proxy_env, github=rt.github)
    if (merged_info := _mergeability_is_merged(rt, initial))[0]:
        return initial, merged_info
    boundary = "" if state.iteration >= 1 else f"before iteration {state.iteration + 1}"
    commit = _commit_pending_ledger_rows(rt.context, state.iteration, boundary)
    _follow_ledger_commit(rt, state, commit)
    return (None if commit is not None else initial), (False, None)


def _run_iteration_loop(rt: _LoopRuntime, state: loop_state._ReviewLoopState) -> tuple[int, int, int | None] | None:
    if state.pr_refusal_error:
        rt.context.log("[Review Loop] Halting review loop without consensus: the empty-diff guard refused the PR.")
    while not state.halted_before_loop and _can_continue_review_loop(rt.counted_passes, state):
        initial_m, merged_info = _prepare_iteration_head(rt, state)
        if merged_info[0]:
            return state.iteration, max(0, state.passes), merged_info[1]
        state.iteration += 1
        rt.context.log(
            f"[Review Loop] Starting review iteration {state.iteration}/{state.last_label} "
            f"for target '{rt.review_target}'."
        )
        with _attributed_iteration(rt, state.iteration) as iteration_timer, _recording_gate_runs(rt, state.iteration):
            prior_counted = rt.counted_passes
            adjudication, reviewer_objected, merged_info = _sync_and_review_iteration(rt, state, initial_m)
            if merged_info[0]:
                return state.iteration - 1, max(0, state.passes - 1), merged_info[1]
            if _handle_all_stall_round(rt, state) or adjudication is None:
                return None
            ci_finding = _inspect_ci_and_record_gates(rt, state, iteration_timer, reviewer_objected)
            _record_reused_pass_count(rt, state, prior_counted)
            iteration_breached = _record_iteration_ledger(rt, state, ci_finding, iteration_timer)
            exit_decision = _evaluate_loop_exit(rt, state, iteration_breached, iteration_timer)
            if exit_decision.should_break:
                rt.context.review_scope_paths = [] if exit_decision.clear_scope_paths else rt.context.review_scope_paths
                rt.context.log(exit_decision.log_message)
                break
            if _begin_turn(rt, state, adjudication, ci_finding):
                continue
            if _run_streaming_pass(rt, state, adjudication.actionable):
                continue
            if not _run_resolver_step(rt, state, adjudication, ci_finding, approval_fingerprint_of):
                break
    return None
