from __future__ import annotations

import dataclasses
import functools
import logging
import os
from typing import Any

from sandbox_executor.entrypoint.execution_workspace import workspace_mounted
from sandbox_executor.flow.calibrate_rerun import review_calibration_freshness
from sandbox_executor.flow.git_refs import _resolve_review_commit
from sandbox_executor.flow.github.pr import check_pr_mergeability
from sandbox_executor.flow.github.review_post import post_pr_review_consensus
from sandbox_executor.flow.ledger_warning import _warn_ledger_failure
from sandbox_executor.flow.review import acceptance_check, carried_findings, ledger_commit, loop_state, records
from sandbox_executor.flow.review.approval_fingerprint import approval_fingerprint_of, approval_record
from sandbox_executor.flow.review.approval_gates import gates_summary
from sandbox_executor.flow.review.background_stage_lifetime import FLAKY_TEST_IDS, flaky_record, flaky_test_ids
from sandbox_executor.flow.review.budget_window import (
    _counted_iterations_of,
    _counted_passes_of,
    _is_budget_exhausted,
)
from sandbox_executor.flow.review.carried_findings import merge_findings
from sandbox_executor.flow.review.conflict_continuation import _continue_on_merged_head
from sandbox_executor.flow.review.container_agent import container_agent
from sandbox_executor.flow.review.ids import build_review_id
from sandbox_executor.flow.review.iteration_history import collect_iteration_history
from sandbox_executor.flow.review.ledger_commit import _commit_pending_ledger_rows
from sandbox_executor.flow.review.loop_runtime import (
    _CONSENSUS_PASSTHROUGH_KEYS,
    _ConsensusMetadata,
    _LoopResultInputs,
    _LoopRuntime,
)
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.posting import PostRequest, decide_post, log_skipped_post, post_review_consensus
from sandbox_executor.flow.review.published_answers import publish_and_list_missing
from sandbox_executor.flow.review.verdict import _loop_status, render_final_verdicts
from sandbox_executor.knowledge import append_action_event, compute_context_fingerprint
from sandbox_executor.ledger import LedgerRewriteError, try_append_ledger_line
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.review_finding_outcomes import undisposed_findings
from sandbox_executor.review_report import (
    FindingRow,
    collect_review_data,
    deserialize_finding_dispositions,
    finding_signature,
    resolve_report_title,
    review_data_summary,
    serialize_finding_disposition,
)

logger = logging.getLogger(__name__)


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
        **flaky_record(inputs.consensus_data),
        **acceptance_check.acceptance_consensus_fields(state),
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
        "counted_iterations": state.iteration if inputs.counted_iterations is None else inputs.counted_iterations,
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


def _flush_post_loop_dispositions(rt: _LoopRuntime, state: _ReviewLoopState) -> list[FindingRow]:
    if rt.resolver_enabled and not rt.effective_dry_run and state.pending_dispositions:
        state.suppressed_ledger_records += rt.recorder.record(state.iteration, state.pending_dispositions)
    raised = merge_findings(state.iter_findings or collect_review_data(state.reviewers).findings, state.carried_rows)
    # why: no-convergence is the reason of the halt, so the finding is still without an answer
    answers = [d for d in state.all_dispositions if d.rejection_reason != "no-convergence"]
    remaining_findings = undisposed_findings(raised, answers)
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
        f"Review Loop reached consensus approval after {state.iteration} iteration(s); waits for the independent check"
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
        "created_at": utc_now_z(),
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


def _log_exhausted_budget(rt: _LoopRuntime, state: _ReviewLoopState) -> None:
    if (
        not state.consensus_reached
        and state.pr_refusal_error is None
        and state.infra_error is None
        and _is_budget_exhausted(state, _counted_passes_of(rt, state))
    ):
        rt.context.log(f"[Review Loop] Iteration budget ({state.budget}) exhausted without consensus.")


def _terminal_consensus_status(rt: _LoopRuntime, state: _ReviewLoopState) -> str:
    not_measured = state.tests_not_measured or (rt.effective_dry_run and state.passes > 0 and not state.finding_ids)
    return _loop_status(
        state.consensus_reached, state.ensemble_verdict, state.halted_before_loop, state.is_dirty, not_measured
    )


def _reviewed_commit_sha(rt: _LoopRuntime, state: _ReviewLoopState) -> str:
    current_commit_sha = state.reviewed_head_sha or "HEAD"
    try:
        if current_commit_sha == "HEAD":
            current_commit_sha = _resolve_review_commit(
                rt.repo_dir, rt.review_target, fetch=not (rt.effective_dry_run or workspace_mounted())
            )
    except Exception as exc:
        logger.debug("Could not resolve the reviewed commit for %s: %s", rt.review_target, exc)
    return current_commit_sha


def _finalize_loop(rt: _LoopRuntime, state: _ReviewLoopState) -> dict[str, Any]:
    remaining_findings = _flush_post_loop_dispositions(rt, state)
    _log_exhausted_budget(rt, state)
    consensus_status = _terminal_consensus_status(rt, state)
    current_commit_sha = _reviewed_commit_sha(rt, state)
    base_branch = state.effective_base_branch
    fingerprint = (
        approval_fingerprint_of(rt.repo_dir, current_commit_sha, base_branch) if state.consensus_reached else None
    )
    consensus_data = _build_consensus_data(
        state,
        _ConsensusMetadata(
            container_agent(rt.context),
            rt.context.model or "inherit",
            rt.ensemble_size,
            base_branch,
            rt.context.intent_data,
            current_commit_sha,
            fingerprint,
            consensus_status,
        ),
    )
    if flaky_ids := flaky_test_ids(rt.context, rt.repo_dir):
        consensus_data[FLAKY_TEST_IDS] = list(flaky_ids)
    consensus_data["iteration_history"] = collect_iteration_history(
        getattr(rt, "exec_file", ""), rt.review_target, state.iteration, getattr(state, "all_dispositions", ())
    )
    posting_res, post_error, post_withheld_reason, consensus_status, approval_score = _post_terminal_consensus(
        rt, state, consensus_data, consensus_status
    )
    post_error, continued = _continue_on_merged_head(rt, state, posting_res, post_error, _finalize_loop)
    if continued is not None:
        return continued
    calibration_freshness = review_calibration_freshness(rt.context, str(state.pr_res.get("pr_number") or "") or None)
    halt_reasons = loop_state._build_halt_reasons(state, post_error, consensus_status)
    halt_reasons.extend(acceptance_check.acceptance_halt_reasons(state))
    _record_final_ledger_rows(rt, state, halt_reasons, post_withheld_reason)
    ledger_commit._suppress_if_empty_pre_iter(
        rt.context, state.passes, state.carried_head_changed, bool(state.carried_failed or state.blocked_on)
    )
    if not rt.effective_dry_run:
        _commit_pending_ledger_rows(rt.context, state.iteration, push=False)
    result = _build_loop_result(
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
            _counted_iterations_of(state, _counted_passes_of(rt, state)),
        ),
    )
    if not (rt.effective_dry_run or state.consensus_reached) and (
        missing := publish_and_list_missing(rt.context, getattr(state, "all_dispositions", ()))
    ):
        result["open_findings"].extend(missing)
    return result
