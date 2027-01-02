from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sandbox_executor.acceptance_contract import (
    ACCEPTANCE_RECORD_KEY,
    AcceptanceReplyFailure,
    acceptance_record,
    acceptance_record_reusable,
)
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.criterion_evidence import AskedIssueState, HeadEvalContext, read_pull_request_base
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.ci import probe_ci_checks
from sandbox_executor.flow.github.forge import GitForge
from sandbox_executor.flow.issue_criteria import resolve_issue_number
from sandbox_executor.flow.review import pull_request_base_change as _base_change
from sandbox_executor.flow.review.acceptance_check import (
    ACCEPTANCE_FAILURE_KEY,
    FAILED,
    MET,
    NOT_APPLICABLE,
    UNMET,
    AcceptanceOutcome,
    asked_issue_state,
    dispatch_acceptance_check,
    evaluate_record_at_head,
    record_head_covers,
    review_consensus,
    with_pull_request_base,
)
from sandbox_executor.flow.review.acceptance_verdict import judged_result
from sandbox_executor.flow.review.approval_coverage import BOOKKEEPING, SAME_FINGERPRINT, SAME_HEAD, approval_covers
from sandbox_executor.flow.review.approval_fingerprint import approval_fingerprint_of
from sandbox_executor.flow.review.asked_criteria_note import _result_line
from sandbox_executor.flow.review.container_agent import container_agent
from sandbox_executor.flow.review.ensemble import _resolve_reviewed_target
from sandbox_executor.flow.review.proxy_env import review_proxy_env
from sandbox_executor.flow.review.split_acceptance import asked_on
from sandbox_executor.git_repository import GitCommandError
from sandbox_executor.quota_park import read_quota_stop
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.review_accounting import accounting_of
from sandbox_executor.review_target import ReviewTarget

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


def _no_ci_failure_at_head(repo_dir: str, github: GitForge, pr_ref: str, head_sha: str) -> bool:
    # why: unmeasured or pending CI is no code defect, and the merged-head CI gate still decides it before the merge
    if github.pr_head_sha(pr_ref) != head_sha:
        return True
    return not probe_ci_checks(repo_dir, pr_ref, github=github).get("failed")


def _record_covering_head(
    context: FlowContext, head_sha: str, covers: Callable[[str, str], bool]
) -> dict[str, Any] | None:
    record = review_consensus(context).get(ACCEPTANCE_RECORD_KEY)
    if not isinstance(record, dict):
        return None
    recorded_head = record.get("head_sha")
    if not isinstance(recorded_head, str) or not recorded_head:
        return None
    return record if recorded_head == head_sha or covers(recorded_head, head_sha) else None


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
    covers = record_head_covers(context, repo_dir)
    record = _record_covering_head(context, head_sha, covers)
    if record is None:
        return False
    github = github or GitHubAdapter(repo_dir, review_proxy_env(context))
    pr_number = pr_number or _approved_pr_number(context, None)
    issue_state = asked_issue_state(context, github, pr_number)
    if isinstance(issue_state, AcceptanceOutcome):
        return issue_state.status == NOT_APPLICABLE
    base_branch = str(review_consensus(context).get("base_branch") or context.target_branch)
    # why: the terminal gate reads the recorded base, so another base needs a resume that records it
    pr_base = read_pull_request_base(github, pr_number) if pr_number else ""
    base_moved, issue_state = pr_base not in ("", base_branch), asked_on(context, issue_state, pr_base)
    if base_moved or not acceptance_record_reusable(record, issue_state.criteria, head_sha, covers):
        return False
    head_eval = HeadEvalContext(
        repo_dir=repo_dir,
        base_branch=base_branch,
        head_sha=head_sha,
        ci_green=_no_ci_failure_at_head(repo_dir, github, pr_number or context.execution_branch or "", head_sha),
    )
    return evaluate_record_at_head(record, issue_state, head_eval).status == MET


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


def _approval_at_base(
    context: FlowContext, params: _StandaloneResumeTarget, target: ReviewTarget
) -> dict[str, str | None]:
    recorded = review_consensus(context)
    recorded_base = str(recorded.get("base_branch") or params.target_branch)
    base_branch = target.base_branch or recorded_base
    fingerprint = recorded.get("approval_fingerprint") if base_branch == recorded_base else None
    return {
        "target_commit": target.head_sha,
        "base_branch": base_branch,
        "approval_fingerprint": fingerprint
        or approval_fingerprint_of(context.target_worktree, target.head_sha, base_branch),
    }


def _standalone_approved_result(
    context: FlowContext, params: _StandaloneResumeTarget, target: ReviewTarget, record: dict[str, Any]
) -> dict[str, Any]:
    existing = dict(review_consensus(context))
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
        **_approval_at_base(context, params, target),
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
    target: ReviewTarget,
    error: str,
    outcome: AcceptanceOutcome,
) -> dict[str, Any]:
    existing = dict(review_consensus(context))
    iterations = int(existing.get("iterations") or context.review_iterations_done or 0)
    max_iterations = int(existing.get("max_review_iterations") or context.max_review_iterations or 25)
    quota_halted = read_quota_stop(outcome.failure) is not None
    consensus: dict[str, Any] = {
        **existing,
        "approved": False,
        "score": 0.0,
        "iterations": iterations,
        "passes": 0,
        "max_review_iterations": max_iterations,
        "status": "failed",
        **_approval_at_base(context, params, target),
        "halt_kind": _base_change._halt_kind_of(outcome.failure, outcome.halt_kind),
    }
    if outcome.record is not None:
        consensus[ACCEPTANCE_RECORD_KEY] = outcome.record
    if outcome.failure:
        consensus[ACCEPTANCE_FAILURE_KEY] = outcome.failure
    reviewers = list(existing.get("reviewers") or [])
    if quota_halted:
        reviewers.append(
            {
                "index": len(reviewers) + 1,
                "agent": container_agent(context),
                "model": context.model,
                "status": "FAILED",
                "verdict": None,
                "failure_reason": outcome.failure,
            }
        )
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
        "reviewers": reviewers,
        "pr": _existing_pr_payload(context),
        "accounting": accounting_of(context),
    }


def _evaluate_standalone_criteria(
    context: FlowContext, params: _StandaloneResumeTarget, target: ReviewTarget, issue_state: AskedIssueState
) -> AcceptanceOutcome:
    head_sha = target.head_sha
    criteria = issue_state.criteria
    pr_ref = _approved_pr_number(context, target.pr_number) or params.review_target
    base_branch = target.base_branch or str(review_consensus(context).get("base_branch") or params.target_branch)
    head_eval = HeadEvalContext(
        repo_dir=params.repo_dir,
        base_branch=base_branch,
        head_sha=head_sha,
        ci_green=_no_ci_failure_at_head(params.repo_dir, params.github, pr_ref, head_sha),
    )
    existing = review_consensus(context).get(ACCEPTANCE_RECORD_KEY)
    covers = record_head_covers(context, params.repo_dir, base_branch)
    if isinstance(existing, dict) and acceptance_record_reusable(existing, criteria, head_sha, covers):
        return evaluate_record_at_head(existing, issue_state, head_eval)
    context.log(
        f"[Review Loop] Approved head {head_sha[:12]} has no covering acceptance record; "
        "running standalone acceptance check without dispatching reviewers."
    )
    if not criteria:
        return evaluate_record_at_head(acceptance_record(head_sha, criteria, ()), issue_state, head_eval)
    run_check = params.run_acceptance_check_fn or dispatch_acceptance_check
    try:
        raw = run_check(context, target, list(criteria), base_branch)
    except (OSError, GitCommandError, RuntimeError) as exc:
        return AcceptanceOutcome(FAILED, failure=f"{type(exc).__name__}: {redact_agent_secrets(str(exc))}")
    judged = judged_result(raw, criteria, head_sha)
    if isinstance(judged, AcceptanceReplyFailure):
        return AcceptanceOutcome(FAILED, failure=judged.cause)
    return evaluate_record_at_head(acceptance_record(head_sha, criteria, judged), issue_state, head_eval)


def _outcome_to_result(
    context: FlowContext, params: _StandaloneResumeTarget, target: ReviewTarget, outcome: AcceptanceOutcome
) -> dict[str, Any] | None:
    if outcome.status == MET and outcome.record is not None:
        review_consensus(context)[ACCEPTANCE_RECORD_KEY] = outcome.record
        return _standalone_approved_result(context, params, target, outcome.record)
    if outcome.status == FAILED:
        failure = outcome.failure or "no cause was reported"
        return _standalone_halted_result(context, params, target, f"acceptance check failed: {failure}", outcome)
    if outcome.status == UNMET and outcome.record is not None:
        review_consensus(context)[ACCEPTANCE_RECORD_KEY] = outcome.record
        if params.budget_exhausted:
            named = "; ".join(f"{c} ({r})" for c, r in outcome.unmet)
            return _standalone_halted_result(
                context, params, target, f"{len(outcome.unmet)} acceptance criteria unmet: {named}", outcome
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
    pr_number = _approved_pr_number(context, target.pr_number)
    issue_state = asked_issue_state(context, params.github, pr_number)
    if isinstance(issue_state, AcceptanceOutcome):
        return _outcome_to_result(context, params, target, issue_state)
    based = with_pull_request_base(target, params.github, pr_number, params.repo_dir, params.target_branch)
    if isinstance(based, AcceptanceOutcome) or _base_change._withdraw_if_base_changed(
        context, params.target_branch, based.base_branch
    ):
        return _outcome_to_result(context, params, target, based) if isinstance(based, AcceptanceOutcome) else None
    outcome = _evaluate_standalone_criteria(context, params, based, asked_on(context, issue_state, based.base_branch))
    if outcome.status in (MET, UNMET):
        context.log(_result_line(outcome.record, outcome.unmet, based.head_sha))
    return _outcome_to_result(context, params, based, outcome)


def resume_from_runtime(rt: Any, state: Any = None, in_container: bool = False) -> dict[str, Any] | None:
    params = _StandaloneResumeTarget(
        rt.repo_dir, rt.review_target, rt.target_branch, rt.github, rt.run_acceptance_check_fn, rt.effective_dry_run
    )
    callbacks = _base_change._ResumeCallbacks(
        lambda: _run_standalone(rt.context, params), _approved_pr_number, with_pull_request_base
    )
    return _base_change._resume_for_runtime(rt, state, in_container, callbacks)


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
