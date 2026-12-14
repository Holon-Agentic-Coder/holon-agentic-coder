from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import os
import tempfile
from collections.abc import Callable
from typing import Any

from sandbox_executor.agent_defaults import FALLBACK_AGENT
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.dispatch import _dispatch_role
from sandbox_executor.flow.git_refs import _resolve_branch_ref
from sandbox_executor.flow.github.pr import generate_semantic_pr_metadata
from sandbox_executor.flow.review.delta_review import selective_rereview_plan, take_selective_plan
from sandbox_executor.flow.review.delta_review_forwarding import discard_forwarded_decision, forward_scoped_decision
from sandbox_executor.flow.review.delta_review_request import scoped_review_request
from sandbox_executor.flow.review.pre_resolver_scope_filter import render_touch_set_prompt_section
from sandbox_executor.flow.review.records import _attach_transported_detail, render_reviewer_summary_line
from sandbox_executor.flow.review.selective_rereview import SelectiveRereviewPlan, merge_selective_results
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


def _semantic_pr_text(context: FlowContext) -> tuple[str, str]:
    plan_res = context.stage_results.get("plan")
    plan_meta = plan_res.payload if plan_res and isinstance(plan_res.payload, dict) else None
    try:
        return generate_semantic_pr_metadata(
            context.intent_data,
            plan_metadata=plan_meta,
            runner=_planning_runner(context),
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

    scope = (context.intent_data or {}).get("scope")
    try:
        touch_set = _resolve_effective_touch_set(context, head_ref=head_sha)
    except (RuntimeError, OSError):
        return None
    return render_touch_set_prompt_section(touch_set, scope if isinstance(scope, list) else None)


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


def _run_selective_pass(
    context: FlowContext,
    request: ReviewRequest | None,
    plan: SelectiveRereviewPlan,
    ensemble_fn: Callable[..., list[ReviewerResult]],
    ensemble_size: int,
) -> tuple[list[ReviewerResult], str | None]:
    context.log(f"[Review Loop] Selective re-review ({plan.reason}); {_carried_and_rerun_summary(plan)}.")
    try:
        fresh = ensemble_fn(request, agent=context.agent, model=context.model, size=len(plan.rerun_indices))
    except Exception as exc:
        return [], f"The reviewer ensemble could not run: {redact_agent_secrets(str(exc))}"
    return merge_selective_results(plan.kept_reviewers, fresh, ensemble_size), None


def _ensemble_iteration(  # noqa: PLR0913
    context: FlowContext,
    target: ReviewTarget,
    target_branch: str,
    iteration: int,
    pr_text: tuple[str, str],
    ensemble_fn: Callable[..., list[ReviewerResult]],
    ensemble_size: int,
) -> tuple[list[ReviewerResult], str | None]:
    request = scoped_review_request(context, target, iteration, pr_text)
    base_ref = _review_base_ref(context.target_worktree, target, target_branch)
    kwargs = {"review_paths": context.review_scope_paths} if context.review_scope_paths else {}
    try:
        request = request or build_review_request(
            target, base_ref, iteration, pr_text[0], pr_text[1], context.target_worktree, **kwargs
        )
    except (RuntimeError, OSError) as exc:
        return [], f"Could not build the review diff for '{target.head_branch}': {redact_agent_secrets(str(exc))}"
    request = _with_touch_set_boundary(request, context)
    plan = _selective_plan_for_pass(context, iteration)
    if plan is not None:
        results, error = _run_selective_pass(context, request, plan, ensemble_fn, ensemble_size)
        if error is not None:
            return [], error
    else:
        try:
            results = ensemble_fn(request, agent=context.agent, model=context.model, size=ensemble_size)
        except Exception as exc:
            return [], f"The reviewer ensemble could not run: {redact_agent_secrets(str(exc))}"
    for result in results:
        context.log(f"[Review Loop] {render_reviewer_summary_line(result)}")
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
        context.agent or FALLBACK_AGENT,
        context.model or "inherit",
        f"--max-iterations={_ENGINE_PASSES_PER_DISPATCH}",
        f"--iteration={iteration}",
        f"--ensemble-size={ensemble_size}",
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


def _dispatch_review_ensemble(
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

        for r in reviewers:
            context.log(f"[Review Loop] {render_reviewer_summary_line(r)}")

        return reviewers, verdict, outcome_err
    except Exception as exc:
        return [], None, f"Reviewer ensemble container dispatch failed: {redact_agent_secrets(str(exc))}"
    finally:
        discard_forwarded_decision(context)
        with contextlib.suppress(OSError):
            os.remove(result_file)
