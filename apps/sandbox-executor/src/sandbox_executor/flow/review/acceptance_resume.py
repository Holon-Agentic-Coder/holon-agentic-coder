from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sandbox_executor.acceptance_contract import (
    ACCEPTANCE_RECORD_KEY,
    AcceptanceReplyFailure,
    acceptance_record,
    acceptance_record_reusable,
    criteria_verdicts,
    unmet_criteria,
)
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.forge import GitForge
from sandbox_executor.flow.issue_criteria import resolve_issue_number
from sandbox_executor.flow.review.acceptance_check import (
    ACCEPTANCE_FAILURE_KEY,
    FAILED,
    MET,
    NOT_APPLICABLE,
    UNMET,
    AcceptanceOutcome,
    _outcome_of,
    asked_criteria_for,
    dispatch_acceptance_check,
    judged_result,
    record_head_covers,
    review_consensus,
)
from sandbox_executor.flow.review.approval_coverage import BOOKKEEPING, SAME_FINGERPRINT, SAME_HEAD, approval_covers
from sandbox_executor.flow.review.approval_fingerprint import approval_fingerprint_of
from sandbox_executor.flow.review.ensemble import _resolve_reviewed_target
from sandbox_executor.flow.review.proxy_env import review_proxy_env
from sandbox_executor.git_repository import GitCommandError
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.review_accounting import accounting_of

_COVERED_METHODS = frozenset({SAME_HEAD, SAME_FINGERPRINT, BOOKKEEPING})


@dataclass(frozen=True)
class _StandaloneResumeTarget:
    repo_dir: str
    review_target: str
    target_branch: str
    github: GitForge
    run_acceptance_check_fn: Callable[..., dict[str, Any]] | None = None
    dry_run: bool = False
    budget_exhausted: bool = False


def acceptance_record_covers_head(
    context: FlowContext,
    repo_dir: str,
    head_sha: str,
    *,
    github: GitForge | None = None,
    pr_number: str = "",
) -> bool:
    if resolve_issue_number(context) is None:
        return True
    record = review_consensus(context).get(ACCEPTANCE_RECORD_KEY)
    if not isinstance(record, dict):
        return False
    covers = record_head_covers(context, repo_dir)
    recorded_head = record.get("head_sha")
    if (
        not isinstance(recorded_head, str)
        or not recorded_head
        or (recorded_head != head_sha and not covers(recorded_head, head_sha))
    ):
        return False
    criteria = asked_criteria_for(context, github or GitHubAdapter(repo_dir, review_proxy_env(context)), pr_number)
    if isinstance(criteria, AcceptanceOutcome):
        return criteria.status == NOT_APPLICABLE
    if not acceptance_record_reusable(record, criteria, head_sha, covers):
        return False
    verdicts = criteria_verdicts(record.get("verdicts"), criteria)
    return not isinstance(verdicts, AcceptanceReplyFailure) and not unmet_criteria(verdicts)


def _approved_pr_number(context: FlowContext, target_pr_number: int | None) -> str:
    consensus = review_consensus(context)
    if consensus.get("pr_number"):
        return str(consensus["pr_number"])
    review = context.stage_results.get("review")
    payload = review.payload if review is not None and isinstance(review.payload, dict) else {}
    pr = payload.get("pr")
    pr_number = pr.get("pr_number") if isinstance(pr, dict) else None
    return str(pr_number or target_pr_number or "")


def _existing_pr_payload(context: FlowContext) -> dict[str, Any]:
    review = context.stage_results.get("review")
    existing_pr = review.payload.get("pr") if review is not None and isinstance(review.payload, dict) else {}
    return dict(existing_pr) if isinstance(existing_pr, dict) else {}


def _standalone_approved_result(
    context: FlowContext, params: _StandaloneResumeTarget, head_sha: str, record: dict[str, Any]
) -> dict[str, Any]:
    existing = dict(review_consensus(context))
    base_branch = str(existing.get("base_branch") or params.target_branch)
    fingerprint = existing.get("approval_fingerprint") or approval_fingerprint_of(
        context.target_worktree, head_sha, base_branch
    )
    iterations = int(existing.get("iterations") or context.review_iterations_done or 0)
    max_iterations = int(existing.get("max_review_iterations") or context.max_review_iterations or 25)
    consensus = {
        **existing,
        "approved": True,
        "score": 1.0,
        "iterations": iterations,
        "passes": 0,
        "max_review_iterations": max_iterations,
        "status": "approved",
        "target_commit": head_sha,
        "base_branch": base_branch,
        "approval_fingerprint": fingerprint,
        ACCEPTANCE_RECORD_KEY: record,
    }
    consensus.pop(ACCEPTANCE_FAILURE_KEY, None)
    return {
        "target": params.review_target,
        "approved": True,
        "ready_for_maintainer_merge": True,
        "consensus": consensus,
        "halted_for_human": False,
        "human_merge_gate_enforced": True,
        "total_iterations": iterations,
        "counted_iterations": iterations,
        "max_iterations": max_iterations,
        "findings": [],
        "severity": "clean",
        "reviewers": list(existing.get("reviewers") or []),
        "pr": _existing_pr_payload(context),
        "accounting": accounting_of(context),
    }


def _standalone_halted_result(
    context: FlowContext,
    params: _StandaloneResumeTarget,
    head_sha: str,
    error: str,
    outcome: AcceptanceOutcome,
) -> dict[str, Any]:
    existing = dict(review_consensus(context))
    iterations = int(existing.get("iterations") or context.review_iterations_done or 0)
    max_iterations = int(existing.get("max_review_iterations") or context.max_review_iterations or 25)
    consensus: dict[str, Any] = {
        **existing,
        "approved": False,
        "score": 0.0,
        "iterations": iterations,
        "passes": 0,
        "max_review_iterations": max_iterations,
        "status": "failed",
        "target_commit": head_sha,
        "base_branch": str(existing.get("base_branch") or params.target_branch),
        "halt_kind": "code_defect",
    }
    if outcome.record is not None:
        consensus[ACCEPTANCE_RECORD_KEY] = outcome.record
    if outcome.failure:
        consensus[ACCEPTANCE_FAILURE_KEY] = outcome.failure
    return {
        "target": params.review_target,
        "approved": False,
        "ready_for_maintainer_merge": False,
        "consensus": consensus,
        "halted_for_human": True,
        "human_merge_gate_enforced": False,
        "total_iterations": iterations,
        "counted_iterations": iterations,
        "max_iterations": max_iterations,
        "error": error,
        "findings": [],
        "severity": "important",
        "reviewers": list(existing.get("reviewers") or []),
        "pr": _existing_pr_payload(context),
        "accounting": accounting_of(context),
    }


def _evaluate_standalone_criteria(
    context: FlowContext, params: _StandaloneResumeTarget, target: Any, criteria: list[str]
) -> AcceptanceOutcome:
    head_sha = target.head_sha
    existing = review_consensus(context).get(ACCEPTANCE_RECORD_KEY)
    covers = record_head_covers(context, params.repo_dir)
    if isinstance(existing, dict) and acceptance_record_reusable(existing, criteria, head_sha, covers):
        return _outcome_of(existing, criteria, head_sha)
    context.log(
        f"[Review Loop] Approved head {head_sha[:12]} has no covering acceptance record; "
        "running standalone acceptance check without dispatching reviewers."
    )
    if not criteria:
        return _outcome_of(acceptance_record(head_sha, criteria, ()), criteria, head_sha)
    run_check = params.run_acceptance_check_fn or dispatch_acceptance_check
    try:
        raw = run_check(context, target, list(criteria), params.target_branch)
    except (OSError, GitCommandError, RuntimeError) as exc:
        return AcceptanceOutcome(FAILED, failure=f"{type(exc).__name__}: {redact_agent_secrets(str(exc))}")
    judged = judged_result(raw, criteria, head_sha)
    if isinstance(judged, AcceptanceReplyFailure):
        return AcceptanceOutcome(FAILED, failure=judged.cause)
    return _outcome_of(acceptance_record(head_sha, criteria, judged), criteria, head_sha)


def _outcome_to_result(
    context: FlowContext, params: _StandaloneResumeTarget, head_sha: str, outcome: AcceptanceOutcome
) -> dict[str, Any] | None:
    if outcome.status == MET and outcome.record is not None:
        review_consensus(context)[ACCEPTANCE_RECORD_KEY] = outcome.record
        return _standalone_approved_result(context, params, head_sha, outcome.record)
    if outcome.status == FAILED:
        failure = outcome.failure or "no cause was reported"
        return _standalone_halted_result(context, params, head_sha, f"acceptance check failed: {failure}", outcome)
    if outcome.status == UNMET and outcome.record is not None:
        review_consensus(context)[ACCEPTANCE_RECORD_KEY] = outcome.record
        if params.budget_exhausted:
            named = "; ".join(f"{c} ({r})" for c, r in outcome.unmet)
            return _standalone_halted_result(
                context, params, head_sha, f"{len(outcome.unmet)} acceptance criteria unmet: {named}", outcome
            )
    return None


def _run_standalone(context: FlowContext, params: _StandaloneResumeTarget) -> dict[str, Any] | None:
    if params.dry_run or context.dry_run or resolve_issue_number(context) is None:
        return None
    target, infra_err = _resolve_reviewed_target(params.repo_dir, params.review_target)
    if target is None or infra_err or not target.head_sha:
        return None
    coverage = approval_covers(context, params.repo_dir, target.head_sha)
    if coverage.covers is not True or coverage.how not in _COVERED_METHODS:
        return None
    criteria = asked_criteria_for(context, params.github, _approved_pr_number(context, target.pr_number))
    if isinstance(criteria, AcceptanceOutcome):
        if criteria.status == NOT_APPLICABLE:
            return None
        failure = criteria.failure or "the linked issue could not be read"
        return _standalone_halted_result(
            context, params, target.head_sha, f"acceptance check failed: {failure}", criteria
        )
    outcome = _evaluate_standalone_criteria(context, params, target, criteria)
    return _outcome_to_result(context, params, target.head_sha, outcome)


def resume_from_runtime(rt: Any) -> dict[str, Any] | None:
    return _run_standalone(
        rt.context,
        _StandaloneResumeTarget(
            repo_dir=rt.repo_dir,
            review_target=rt.review_target,
            target_branch=rt.target_branch,
            github=rt.github,
            run_acceptance_check_fn=rt.run_acceptance_check_fn,
            dry_run=rt.effective_dry_run,
        ),
    )


def resume_engine_loop(
    context: FlowContext,
    review_target: str,
    github: GitForge,
    run_acceptance_check_fn: Callable[..., dict[str, Any]] | None,
    budget_exhausted: bool,
) -> dict[str, Any] | None:
    return _run_standalone(
        context,
        _StandaloneResumeTarget(
            repo_dir=context.target_worktree,
            review_target=review_target,
            target_branch=context.intent_data.get("target_branch", "main"),
            github=github,
            run_acceptance_check_fn=run_acceptance_check_fn,
            dry_run=context.dry_run,
            budget_exhausted=budget_exhausted,
        ),
    )
