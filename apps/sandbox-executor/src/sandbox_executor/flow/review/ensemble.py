from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import os
import tempfile
from collections.abc import Callable, Sequence
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.dispatch import _dispatch_role, _RolePlanLedgerEditError
from sandbox_executor.flow.git_refs import _resolve_branch_ref
from sandbox_executor.flow.github import pr_links
from sandbox_executor.flow.github.pr import generate_semantic_pr_metadata
from sandbox_executor.flow.github.watch_merges import MergeWatchError, repo_from_remote
from sandbox_executor.flow.review.container_agent import container_agent
from sandbox_executor.flow.review.delta_review import selective_rereview_plan, take_selective_plan
from sandbox_executor.flow.review.delta_review_forwarding import discard_forwarded_decision, forward_scoped_decision
from sandbox_executor.flow.review.delta_review_request import scoped_review_request
from sandbox_executor.flow.review.pre_resolver_scope_filter import render_touch_set_prompt_section
from sandbox_executor.flow.review.records import _attach_transported_detail
from sandbox_executor.flow.review.reviewer_concurrency import resolve_reviewer_concurrency
from sandbox_executor.flow.review.selective_rereview import SelectiveRereviewPlan, merge_selective_results
from sandbox_executor.flow.review.unmeasured_round import _full_review_must_follow
from sandbox_executor.flow.review.verdict import render_all_reviewer_verdicts
from sandbox_executor.flow.telemetry import record_step_timing
from sandbox_executor.intent_scope_bound import intent_scope_bound
from sandbox_executor.quota_park import read_quota_stop
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.review_ensemble import (
    ConsensusVerdict,
    ReviewerResult,
    ReviewRequest,
    build_review_request,
)
from sandbox_executor.review_target import ReviewTarget, ReviewTargetError, resolve_review_target

logger = logging.getLogger(__name__)


def _resolve_reviewed_target(repo_dir: str, review_target: str) -> tuple[ReviewTarget | None, str | None]:
    try:
        return resolve_review_target(repo_dir, review_target), None
    except (ReviewTargetError, RuntimeError, TimeoutError, OSError) as exc:
        # why: an unresolvable target fails the review closed instead of reviewing a guessed ref.
        return None, f"Could not resolve the review target '{review_target}': {redact_agent_secrets(str(exc))}"


def _planning_runner(context: FlowContext) -> dict[str, str]:
    # why: one runner per checkpoint makes the flow context runner the planner's, which the plan payload never records
    return {"agent": context.agent, "model": context.model}


def _origin_slug(context: FlowContext) -> str | None:
    if getattr(context, "closing_issue", None) is None and not getattr(context, "superseded_pull_requests", None):
        return None
    try:
        return repo_from_remote(getattr(context, "target_worktree", None))
    except (MergeWatchError, OSError):
        return None


def _pull_request_links(context: FlowContext) -> pr_links.PullRequestLinks | None:
    try:
        return pr_links.pull_request_links(
            getattr(context, "closing_issue", None),
            getattr(context, "superseded_pull_requests", None) or [],
            _origin_slug(context),
        )
    except (TypeError, ValueError) as exc:
        logger.debug("Non-fatal PR link rendering in review loop: %s", exc)
        return None


def _semantic_pr_text(context: FlowContext) -> tuple[str, str]:
    plan_res = context.stage_results.get("plan")
    plan_meta = plan_res.payload if plan_res and isinstance(plan_res.payload, dict) else None
    links = _pull_request_links(context)
    # why: a link failure falls back to the no-link body, never to an empty body that would drop the old one
    for attempt_links in (links, None) if links is not None else (None,):
        try:
            return generate_semantic_pr_metadata(
                context.intent_data,
                plan_metadata=plan_meta,
                runner=_planning_runner(context),
                links=attempt_links,
            )
        except Exception as exc:
            logger.debug("Non-fatal PR metadata generation in review loop: %s", exc)
    return "", ""


def _review_base_ref(repo_dir: str, target: ReviewTarget, target_branch: str) -> str:
    base = target.base_branch or target_branch
    return _resolve_branch_ref(repo_dir, base, prefer_remote=True) or base


def _touch_set_boundary_section(context: FlowContext, head_sha: str) -> str | None:
    # why: lazy import keeps entrypoint.review_loop from loading flow.stages at import time.
    from sandbox_executor.flow.stages.touch_set_guard import _resolve_effective_touch_set

    try:
        touch_set = _resolve_effective_touch_set(context, head_ref=head_sha)
    except (RuntimeError, OSError):
        return None
    return render_touch_set_prompt_section(touch_set, intent_scope_bound(context.intent_data))


def _with_touch_set_boundary(request: ReviewRequest | None, context: FlowContext) -> ReviewRequest | None:
    if request is None:
        return None
    section = _touch_set_boundary_section(context, request.head_sha)
    if section is None:
        return request
    return dataclasses.replace(request, pr_body=f"{request.pr_body}\n\n{section}")


def _carried_and_rerun_summary(plan: SelectiveRereviewPlan) -> str:
    carried = ", ".join(str(reviewer.index) for reviewer in plan.kept_reviewers)
    rerun = ", ".join(str(index) for index in plan.rerun_indices)
    return f"carried forward reviewer(s) {carried}; re-ran reviewer(s) {rerun}"


def _selective_plan_for_pass(context: FlowContext, iteration: int) -> SelectiveRereviewPlan | None:
    forwarded = take_selective_plan(context)
    if forwarded is not None:
        return forwarded
    decided = selective_rereview_plan(context, iteration)
    return decided if decided.selective else None


def _dispatch_ensemble(
    context: FlowContext,
    request: ReviewRequest | None,
    ensemble_fn: Callable[..., list[ReviewerResult]],
    size: int,
) -> tuple[list[ReviewerResult], str | None]:
    try:
        return ensemble_fn(request, agent=context.agent, model=context.model, size=size), None
    except Exception as exc:
        logger.warning("reviewer ensemble run failed (%s)", type(exc).__name__)
        return [], f"The reviewer ensemble could not run: {redact_agent_secrets(str(exc))}"


def _log_reviewer_verdicts(context: FlowContext, reviewers: Sequence[ReviewerResult]) -> None:
    for line in render_all_reviewer_verdicts(reviewers):
        context.log(f"[Review Loop] {line}")


def _record_reviewer_copy_timing(context: FlowContext, iteration: int, reviewers: Sequence[ReviewerResult]) -> None:
    per_reviewer = {str(r.index): r.copy_seconds for r in reviewers if r.copy_seconds is not None}
    if not per_reviewer:
        return
    total_seconds = round(sum(per_reviewer.values()), 3)
    details = ", ".join(f"R{idx}={secs:.3f}s" for idx, secs in per_reviewer.items())
    context.log(f"[Review Loop] Reviewer copy times (iter {iteration}, total {total_seconds:.3f}s): {details}")
    record_step_timing(
        context,
        "review_copy_worktree",
        total_seconds,
        stage="review",
        metadata={"iteration": iteration, "per_reviewer_seconds": per_reviewer},
    )


def _ensemble_iteration(  # noqa: PLR0913
    context: FlowContext,
    target: ReviewTarget,
    target_branch: str,
    iteration: int,
    pr_text: tuple[str, str],
    ensemble_fn: Callable[..., list[ReviewerResult]],
    ensemble_size: int,
) -> tuple[list[ReviewerResult], str | None]:
    def one_pass() -> tuple[list[ReviewerResult], str | None]:
        request, error = _build_pass_request(context, target, target_branch, iteration, pr_text)
        if error is not None:
            return [], error
        return _run_ensemble_pass(context, request, iteration, ensemble_fn, ensemble_size)

    results, error = one_pass()
    if error is None and _full_review_must_follow(context, target.head_sha, iteration, results):
        return one_pass()
    return results, error


def _build_pass_request(
    context: FlowContext, target: ReviewTarget, target_branch: str, iteration: int, pr_text: tuple[str, str]
) -> tuple[ReviewRequest | None, str | None]:
    request = scoped_review_request(context, target, iteration, pr_text)
    base_ref = _review_base_ref(context.target_worktree, target, target_branch)
    kwargs = {"review_paths": context.review_scope_paths} if context.review_scope_paths else {}
    try:
        request = request or build_review_request(
            target, base_ref, iteration, pr_text[0], pr_text[1], context.target_worktree, **kwargs
        )
    except (RuntimeError, OSError) as exc:
        return None, f"Could not build the review diff for '{target.head_branch}': {redact_agent_secrets(str(exc))}"
    return _with_touch_set_boundary(request, context), None


def _run_ensemble_pass(
    context: FlowContext,
    request: ReviewRequest | None,
    iteration: int,
    ensemble_fn: Callable[..., list[ReviewerResult]],
    ensemble_size: int,
) -> tuple[list[ReviewerResult], str | None]:
    plan = _selective_plan_for_pass(context, iteration)
    rerun_size = len(plan.rerun_indices) if plan is not None else ensemble_size
    if plan is not None:
        context.log(f"[Review Loop] Selective re-review ({plan.reason}); {_carried_and_rerun_summary(plan)}.")
    results, error = _dispatch_ensemble(context, request, ensemble_fn, rerun_size)
    if error is None and plan is not None:
        results = merge_selective_results(plan.kept_reviewers, results, ensemble_size)
    if error is not None:
        return [], error
    _record_reviewer_copy_timing(context, iteration, results)
    _log_reviewer_verdicts(context, results)
    return list(results), None


def _quota_stopped(context: FlowContext, state: Any) -> bool:
    reviewers = state.reviewers
    if not reviewers:
        return False
    if not all(read_quota_stop(getattr(reviewer, "failure_reason", None)) is not None for reviewer in reviewers):
        return False
    context.log(
        f"[Review Loop] Every reviewer stopped on quota at iteration {state.iteration}; "
        "ending the iteration without waiting for CI or measuring tests."
    )
    return True


# why: the engine owns the Stage 4 loop, so a dispatch runs one pass; --iteration is its label, never the loop limit.
_ENGINE_PASSES_PER_DISPATCH = 1


def _build_review_container_args(
    context: FlowContext,
    target: ReviewTarget,
    iteration: int,
    ensemble_size: int,
) -> list[str]:
    target_ref = target.raw or target.head_branch or "HEAD"
    container_args = [
        target_ref,
        container_agent(context),
        context.model or "inherit",
        f"--max-iterations={_ENGINE_PASSES_PER_DISPATCH}",
        f"--iteration={iteration}",
        f"--ensemble-size={ensemble_size}",
        f"--reviewer-concurrency={resolve_reviewer_concurrency(context)}",
        "--no-auto-pr",
        "--skip-post",
        "--result-file=/tmp/review_result.json",
    ]
    if context.skip_push:
        container_args.append("--skip-push")
    if context.review_scope_paths:
        container_args.append(f"--review-paths={','.join(context.review_scope_paths)}")
    # why: the requested mode is recorded, so a container fallback to full only understates coverage, never overstates.
    delta_request = forward_scoped_decision(context)
    if delta_request:
        container_args.append(f"--delta-request={delta_request}")
    return container_args


def _dispatch_container_pass(
    context: FlowContext,
    target: ReviewTarget,
    iteration: int,
    ensemble_size: int,
) -> tuple[list[ReviewerResult], ConsensusVerdict | None, str | None]:
    from sandbox_executor.review_ensemble import deserialize_review_outcome

    tmp_dir = os.path.expanduser("~/.holon/tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    fd, result_file = tempfile.mkstemp(prefix="holon-review-result-", suffix=".json", dir=tmp_dir)
    try:
        os.fchmod(fd, 0o666)
    finally:
        os.close(fd)

    selective_rereview_plan(context, iteration)
    container_args = _build_review_container_args(context, target, iteration, ensemble_size)

    try:
        exit_code = _dispatch_role(context, "review-loop", container_args, result_file=result_file)
        if not os.path.exists(result_file) or os.path.getsize(result_file) == 0:
            err = f"Reviewer ensemble container dispatch exited with code {exit_code} without writing results"
            return [], None, err

        with open(result_file, encoding="utf-8") as f:
            data = json.load(f)

        reviewers, verdict, outcome_err = deserialize_review_outcome(data)
        reviewers = _attach_transported_detail(reviewers, data.get("reviewers"))
        if exit_code != 0 and not reviewers:
            err = outcome_err or f"Reviewer ensemble container dispatch exited with code {exit_code}"
            return [], None, err

        _record_reviewer_copy_timing(context, iteration, reviewers)
        _log_reviewer_verdicts(context, reviewers)

        return reviewers, verdict, outcome_err
    except _RolePlanLedgerEditError as exc:
        # why: a plans ledger edit halts the loop on a blocked_on naming the row instead of reading as a failed pass.
        context.review_state["blocked_on"] = {"head_sha": target.head_sha, "finding_ids": [], "reason": str(exc)}
        return [], None, f"Halted: {exc}"
    except Exception as exc:
        logger.warning("reviewer ensemble container dispatch failed (%s)", type(exc).__name__)
        return [], None, f"Reviewer ensemble container dispatch failed: {redact_agent_secrets(str(exc))}"
    finally:
        discard_forwarded_decision(context)
        with contextlib.suppress(OSError):
            os.remove(result_file)


def _dispatch_review_ensemble(
    context: FlowContext,
    target: ReviewTarget,
    iteration: int,
    ensemble_size: int,
) -> tuple[list[ReviewerResult], ConsensusVerdict | None, str | None]:
    outcome = _dispatch_container_pass(context, target, iteration, ensemble_size)
    reviewers, _verdict, error = outcome
    if error is None and _full_review_must_follow(context, target.head_sha, iteration, reviewers):
        return _dispatch_container_pass(context, target, iteration, ensemble_size)
    return outcome
