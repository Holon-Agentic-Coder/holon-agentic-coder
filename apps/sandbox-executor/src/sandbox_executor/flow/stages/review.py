from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.budgets import format_minutes
from sandbox_executor.calibration import is_metadata_path
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.dispatch import _stage_failure, _test_evidence
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.pr_halt import hold_superseded_prs
from sandbox_executor.flow.host_remote import push_branch
from sandbox_executor.flow.review.ci_outcome import NO_BLOCKER_RECORDED, describe_ci_outcome
from sandbox_executor.flow.review.git_identity import REVIEW_GIT_ENV
from sandbox_executor.flow.review.ledger_commit import _close_review_stage
from sandbox_executor.flow.review.loop import _reviewers_objected, _run_engine_review_loop
from sandbox_executor.flow.review.proxy_env import review_proxy_env
from sandbox_executor.flow.review.records import render_reviewer_summary_line
from sandbox_executor.flow.review.stall_guard import _ensemble_failure_summary
from sandbox_executor.flow.review.verdict import _ci_at_verdict_line, not_approved_verdicts, render_final_verdicts
from sandbox_executor.flow.stages.branch_checkout import _checkout_execution_branch
from sandbox_executor.flow.stages.review_outcome import ReviewOutcomeContext, build_review_stage_outcome
from sandbox_executor.flow.target_sync_hooks import at_stage_boundary
from sandbox_executor.flow.target_sync_result import SyncBoundary
from sandbox_executor.flow.test_evidence import _test_results_package
from sandbox_executor.flow_markdown_repair import repair_flow_markdown
from sandbox_executor.git import parse_numstat, run_git
from sandbox_executor.git_revisions import qualify_branch_revision, revision_args
from sandbox_executor.knowledge import ConsultEngine
from sandbox_executor.quota_park import ExhaustedRunner, park_review, review_quota_stop
from sandbox_executor.quota_step_down import PAYLOAD_KEY as STEP_DOWNS_KEY
from sandbox_executor.quota_step_down import step_down_for_quota
from sandbox_executor.review_accounting import accounting_of, render_accounting_lines, settle_review_loop
from sandbox_executor.review_convergence import unconverged_review_message
from sandbox_executor.review_ensemble import ConsensusVerdict
from sandbox_executor.worktree_head import restore_branch

logger = logging.getLogger(__name__)
_DEFAULT_CHECKOUT_EXECUTION_BRANCH = _checkout_execution_branch


TESTS_NOT_MEASURED_ERROR = (
    "Autonomous review consensus failed: test results not measured: no recorded Stage 3 test result and no CI checks."
)


def run_review_stage(context: FlowContext) -> StageResult:
    on_branch: list[str] = []
    result: StageResult | None = None
    try:
        result = _run_review_stage_body(context, on_branch)
        return result
    finally:
        _close_review_stage(context, on_branch, restore_branch, review_result=result)


def _run_review_stage_body(context: FlowContext, on_branch: list[str]) -> StageResult:
    start_time = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    context.log("Starting Stage 4: Review Loop")

    if not context.execution_branch:
        err = "Cannot run Review stage without an active execution_branch in FlowContext."
        context.log(err)
        return StageResult(stage=FlowStage.REVIEW, status=StageStatus.FAILED, start_time=start_time, error=err)

    if prep_failure := _prepare_review_worktree(context, start_time, on_branch):
        return prep_failure

    review_consulted_ids = _consult_review_heuristics(context)
    diff_summary = _compute_diff_summary(context)
    loop_res, step_downs = _review_loop_with_step_down(context)
    consensus_info = {**loop_res.get("consensus", {}), "max_review_iterations": context.max_review_iterations}
    settle_review_loop(loop_res.get("accounting"), consensus_info)
    review_package = _build_review_package(context, diff_summary, loop_res, review_consulted_ids, consensus_info)
    end_time = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    dry_run_simulation = bool(context.dry_run) and consensus_info.get("status") == "not_measured"
    outcome_ctx = ReviewOutcomeContext(
        start_time=start_time,
        end_time=end_time,
        review_package=review_package,
        consensus_info=consensus_info,
        mergeability=loop_res.get("mergeability", {}),
        loop_res=loop_res,
        reviewers=loop_res.get("reviewers") or [],
        dry_run_simulation=dry_run_simulation,
    )
    err_msg = _resolve_review_failure_error(context, outcome_ctx)
    if err_msg is not None:
        return _build_failed_review_result(context, outcome_ctx, err_msg, step_downs)

    outcome = build_review_stage_outcome(context, outcome_ctx)
    if step_downs:
        outcome.payload[STEP_DOWNS_KEY] = step_downs
    return outcome


def _build_review_package(
    context: FlowContext,
    diff_summary: dict[str, int],
    loop_res: dict[str, Any],
    review_consulted_ids: list[str],
    consensus_info: dict[str, Any],
) -> dict[str, Any]:
    exec_result = context.stage_results.get("execute")
    test_pass_rate, exit_code = _test_evidence(exec_result)
    proxy_env_active = bool(context.token_reduce or getattr(context, "proxy_attach", False))
    return {
        "intent_branch": context.intent_branch,
        "plan_branch": context.plan_branch,
        "execution_branch": context.execution_branch,
        "diff_summary": diff_summary,
        "test_results": _test_results_package(exec_result.payload if exec_result else {}, test_pass_rate, exit_code),
        "mergeability": loop_res.get("mergeability", {}),
        "token_reduce": context.token_reduce,
        "proxy_active": proxy_env_active,
        "consensus": consensus_info,
        "ci_checks": loop_res.get("ci_checks"),
        "trailers": loop_res.get("trailers"),
        "consulted_knowledge_ids": review_consulted_ids,
        "posting": loop_res.get("posting"),
        "pr": loop_res.get("pr"),
        "review_accounting": loop_res.get("accounting"),
    }


def _describe_ci_failure(context: FlowContext, outcome_ctx: ReviewOutcomeContext, summaries: str) -> str:
    loop_res = outcome_ctx.loop_res
    ci_checks = loop_res.get("ci_checks") or {}
    routing = (context.review_state.get("ci_routing") or {}).get("last") or {}
    routing = routing if routing.get("head_sha") == outcome_ctx.consensus_info.get("target_commit") else None
    err_msg = describe_ci_outcome(
        ci_checks, loop_res.get("ci_wait"), bool(loop_res.get("tests_failed")), routing=routing
    )
    if blockers := loop_res.get("consensus_blockers"):
        # why: a red or pending CI outcome stays named next to the checks that withheld consensus.
        withheld = f"consensus withheld by {'; '.join(blockers)} ({summaries})."
        ci_text = "" if err_msg == NO_BLOCKER_RECORDED else f"{err_msg} "
        err_msg = f"{ci_text}Autonomous review blocked: {withheld}"
    return err_msg


def _halted_review_message(
    context: FlowContext,
    loop_res: dict[str, Any],
    loop_breach: Any,
    ci_checks: dict[str, Any],
    summaries: str,
) -> str | None:
    if loop_res.get("error"):
        return f"Autonomous review halted: {loop_res['error']}"
    if loop_breach:
        return (
            f"Autonomous review stopped: iteration {loop_breach.get('iteration')} exceeded the review iteration "
            f"budget of {format_minutes(loop_breach.get('budget_seconds', 0))} min."
        )
    if ci_checks.get("measured") is False and not context.dry_run:
        return TESTS_NOT_MEASURED_ERROR
    if loop_res.get("ensemble_verdict") == str(ConsensusVerdict.FAILED):
        return f"Autonomous review failed: {_ensemble_failure_summary(context, summaries)}."
    return None


def _describe_consensus_failure(context: FlowContext, outcome_ctx: ReviewOutcomeContext) -> str:
    loop_res = outcome_ctx.loop_res
    ci_checks = loop_res.get("ci_checks") or {}
    loop_breach = loop_res.get("budget_breach")
    summaries = "; ".join(render_reviewer_summary_line(r) for r in outcome_ctx.reviewers)
    if (halted := _halted_review_message(context, loop_res, loop_breach, ci_checks, summaries)) is not None:
        return halted
    objected = _reviewers_objected(loop_res)
    if unconverged := unconverged_review_message(outcome_ctx.consensus_info, loop_res, summaries, objected):
        return unconverged
    if objected:
        return (
            f"Autonomous review requested changes: reviewers reported findings or did not approve ({summaries}). "
            "Findings and dispositions are recorded in executions.jsonl; no automatic resolver runs."
        )
    return _describe_ci_failure(context, outcome_ctx, summaries)


def _resolve_review_failure_error(context: FlowContext, outcome_ctx: ReviewOutcomeContext) -> str | None:
    mergeability = outcome_ctx.mergeability
    merge_status = str(mergeability.get("merge_state_status", "UNKNOWN"))
    mergeable_state = str(mergeability.get("mergeable", "UNKNOWN"))
    not_approved = not_approved_verdicts(outcome_ctx.reviewers)
    err_msg: str | None = None

    if mergeability.get("is_dirty"):
        target_branch = context.intent_data.get("target_branch", "main")
        err_msg = (
            f"[CRITICAL: CI SIGNAL SUPPRESSED] Pull Request has merge conflicts against {target_branch} "
            f"(mergeStateStatus={merge_status}, mergeable={mergeable_state}). "
            "GitHub Actions suppresses test workflows on refs/pull/<PR>/merge. "
            "Halting consensus approval."
        )
    elif merge_status == "MISSING_REF":
        target_branch = context.intent_data.get("target_branch", "main")
        unresolved_ref = (mergeability.get("diagnostics") or {}).get("missing_ref") or context.execution_branch
        err_msg = (
            f"Review halted: cannot evaluate mergeability for ref {unresolved_ref} against {target_branch} "
            f"(mergeable={mergeable_state}, mergeStateStatus={merge_status}). "
            "Verify that the branch exists locally or on origin."
        )
    elif (not outcome_ctx.consensus_info.get("approved") or not_approved) and not outcome_ctx.dry_run_simulation:
        err_msg = _describe_consensus_failure(context, outcome_ctx)

    if err_msg is not None and outcome_ctx.reviewers:
        suffix = f"; not approved: {', '.join(not_approved)}." if not_approved else "."
        err_msg += f" Final verdicts: {render_final_verdicts(outcome_ctx.reviewers)}{suffix}"
    return err_msg


def _build_failed_review_result(
    context: FlowContext, outcome_ctx: ReviewOutcomeContext, err_msg: str, step_downs: list[dict[str, Any]]
) -> StageResult:
    mergeability = outcome_ctx.mergeability
    direct_log = bool(mergeability.get("is_dirty")) or mergeability.get("merge_state_status") == "MISSING_REF"
    context.log(err_msg if direct_log else f"Stage 4 failed: {err_msg}")
    result = StageResult(
        stage=FlowStage.REVIEW,
        status=StageStatus.FAILED,
        start_time=outcome_ctx.start_time,
        end_time=outcome_ctx.end_time,
        payload={
            "review_package": outcome_ctx.review_package,
            "consensus": outcome_ctx.consensus_info,
            "halted_for_human": False,
            "human_merge_gate_enforced": False,
            "mergeability": mergeability,
            "posting": outcome_ctx.loop_res.get("posting"),
            "pr": outcome_ctx.loop_res.get("pr"),
            "review_accounting": outcome_ctx.loop_res.get("accounting"),
        },
        error=err_msg,
    )
    if step_downs:
        result.payload[STEP_DOWNS_KEY] = step_downs
    park_review(result.payload, outcome_ctx.reviewers, outcome_ctx.end_time, context.log)
    context.stage_results["review"] = result
    return result


def _prepare_review_worktree(context: FlowContext, start_time: str, on_branch: list[str]) -> StageResult | None:
    if context.dry_run:
        return None
    # why: passes review.run_git when unpatched so tests patching review.run_git still intercept checkout.
    checkout_err = (
        _checkout_execution_branch(context, run=run_git)
        if _checkout_execution_branch is _DEFAULT_CHECKOUT_EXECUTION_BRANCH
        else _checkout_execution_branch(context)
    )
    if checkout_err or not (branch := context.execution_branch):
        return _stage_failure(
            context,
            FlowStage.REVIEW,
            start_time,
            f"Review stage failed: could not check out execution branch '{context.execution_branch}' "
            f"before the review loop: {checkout_err}",
        )
    on_branch.append(branch)
    if sync_failure := at_stage_boundary(context, FlowStage.REVIEW, SyncBoundary.STAGE_START):
        return sync_failure
    repair_flow_markdown(
        context.target_worktree,
        branch,
        dry_run=bool(context.dry_run),
        push=lambda: push_branch(context.target_worktree, branch, log=context.log),
        git_env=REVIEW_GIT_ENV,
    )
    return None


def _consult_review_heuristics(context: FlowContext) -> list[str]:
    db_path = os.path.join(context.target_worktree, "holon-knowledge/.index/action_index.db")
    if not os.path.exists(db_path):
        return []
    try:
        consult_res = ConsultEngine(project_db_path=db_path).consult_records(
            any_labels=["review", "pr_review", "code_review"],
            top_k=6,
            max_tokens=1200,
        )
        consulted_ids = consult_res.consulted_ids
        if consulted_ids:
            context.log(f"Consulted {len(consulted_ids)} review heuristics: {consulted_ids}")
        return consulted_ids
    except Exception as e:
        logger.debug("Non-fatal consult in review stage: %s", e)
        return []


def _compute_diff_summary(context: FlowContext) -> dict[str, int]:
    zero_summary = {"files_changed": 0, "insertions": 0, "deletions": 0}
    if context.dry_run or not context.plan_branch:
        return zero_summary
    repo_dir = context.target_worktree
    if run_git(["rev-parse", "--is-inside-work-tree"], cwd=repo_dir, check=False).returncode != 0:
        return zero_summary
    branches = (context.plan_branch, context.execution_branch or "")
    revs = [qualify_branch_revision(repo_dir, branch, run=run_git) for branch in branches]
    if not all(revs):
        # why: an unresolvable branch keeps the zero summary instead of parsing a git error.
        return zero_summary
    stat_res = run_git(["diff", "--numstat", *revision_args(*filter(None, revs))], cwd=repo_dir, check=False)
    changes = [
        (max(ins, 0), max(dels, 0))
        for ins, dels, file_path in parse_numstat(stat_res.stdout)
        if not is_metadata_path(file_path)
    ]
    return {
        "files_changed": len(changes),
        "insertions": sum(ins for ins, _ in changes),
        "deletions": sum(dels for _, dels in changes),
    }


def _review_loop_with_step_down(context: FlowContext) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    github = GitHubAdapter(context.target_worktree, review_proxy_env(context))
    loop_res = _run_engine_review_loop(context, github=github)
    step_downs: list[dict[str, Any]] = []
    while _quota_retry_allowed(context, loop_res) and (step_down := _review_step_down(context, loop_res)):
        step_downs.append(step_down)
        loop_res = _run_engine_review_loop(context, github=github)
    hold_superseded_prs(context, loop_res.get("pr"), github=github)
    for line in [*render_accounting_lines(accounting_of(loop_res)), _ci_at_verdict_line(loop_res)]:
        context.log(f"[Review Loop]{line}")
    return loop_res, step_downs


def _quota_retry_allowed(context: FlowContext, loop_res: dict[str, Any]) -> bool:
    mergeability = loop_res.get("mergeability") or {}
    return not (
        (loop_res.get("consensus") or {}).get("approved")
        or mergeability.get("is_dirty")
        or mergeability.get("merge_state_status") == "MISSING_REF"
        or loop_res.get("error")
        or loop_res.get("budget_breach")
        or context.review_iterations_done >= context.max_review_iterations
    )


def _review_step_down(context: FlowContext, loop_res: dict[str, Any]) -> dict[str, Any] | None:
    found = review_quota_stop(loop_res.get("reviewers") or [])
    if found is None:
        return None
    reviewer, stop = found
    runner = ExhaustedRunner(str(reviewer.get("agent") or ""), str(reviewer.get("model") or context.model))
    return step_down_for_quota(context, runner, stop)
