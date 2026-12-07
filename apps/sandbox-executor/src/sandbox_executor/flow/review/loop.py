from __future__ import annotations

import functools
import os
import time
from collections.abc import Callable
from typing import Any

from sandbox_executor.budgets import load_budgets
from sandbox_executor.flow.constants import CI_REGISTRATION_POLL_SECONDS
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.forge import GitForge
from sandbox_executor.flow.github.pr_head import PR_HEAD_TIMEOUT_SECONDS
from sandbox_executor.flow.review import carried_findings, ledger_commit
from sandbox_executor.flow.review.local_tests import _ReviewTestGate
from sandbox_executor.flow.review.loop_finalize import _build_consensus_data as _build_consensus_data
from sandbox_executor.flow.review.loop_finalize import _build_loop_result as _build_loop_result
from sandbox_executor.flow.review.loop_finalize import _finalize_loop
from sandbox_executor.flow.review.loop_iteration import (
    _prepare_target_and_pr,
    _run_carried_pre_pass,
    _run_iteration_loop,
)
from sandbox_executor.flow.review.loop_runtime import _build_ci_seams, _LoopRuntime
from sandbox_executor.flow.review.loop_runtime import _build_iteration_action_record as _build_iteration_action_record
from sandbox_executor.flow.review.loop_runtime import _ConsensusMetadata as _ConsensusMetadata
from sandbox_executor.flow.review.loop_runtime import _LoopResultInputs as _LoopResultInputs
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.proxy_env import review_proxy_env
from sandbox_executor.flow.review.resolver import DispositionRecorder
from sandbox_executor.flow.review.verdict import _loop_status as _loop_status
from sandbox_executor.flow.review.workspace import reviewers_sandboxed
from sandbox_executor.review_accounting import accounting_of
from sandbox_executor.review_ensemble import ReviewerResult, ReviewerStatus


def _resolve_loop_github_and_target(
    context: FlowContext, target: str | None, github: GitForge | None
) -> tuple[str, dict[str, str], GitForge]:
    review_target = str(target or context.execution_branch or context.intent_branch or "HEAD").strip()
    proxy_env = dict(github.proxy_env or {}) if github is not None else review_proxy_env(context)
    resolved_github = github or GitHubAdapter(context.target_worktree, proxy_env)
    return review_target, proxy_env, resolved_github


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
    ledger_commit._set_review_push_batching(context, True)
    clock, sleep = clock or time.monotonic, sleep or time.sleep
    repo_dir, target_branch = context.target_worktree, context.intent_data.get("target_branch", "main")
    effective_dry_run = bool(dry_run or context.dry_run)
    review_target, proxy_env, github = _resolve_loop_github_and_target(context, target, github)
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
