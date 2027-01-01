from __future__ import annotations

import dataclasses
import functools
import json
import os
import sys
from collections.abc import Mapping
from typing import Any

from sandbox_executor.acceptance_contract import ACCEPTANCE_RECORD_KEY
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.pr import check_pr_mergeability
from sandbox_executor.flow.github.review_post import post_pr_review_consensus
from sandbox_executor.flow.review.acceptance_check import FAILED, NOT_APPLICABLE, AcceptanceOutcome, asked_issue_state
from sandbox_executor.flow.review.acceptance_resume import resume_engine_loop
from sandbox_executor.flow.review.approval_coverage import BOOKKEEPING, SAME_FINGERPRINT, SAME_HEAD, approval_covers
from sandbox_executor.flow.review.loop_runtime import _CONSENSUS_PASSTHROUGH_KEYS
from sandbox_executor.flow.review.posting import PostRequest, post_review_consensus
from sandbox_executor.flow.review.proxy_env import review_proxy_env
from sandbox_executor.flow.review.records import reviewer_from_summary
from sandbox_executor.flow.review.verdict import review_loop_approved
from sandbox_executor.git import run_git
from sandbox_executor.ledger.fragments import iter_fragment_files
from sandbox_executor.ledger.merged import merge_rows, parse_jsonl_rows
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.review_ensemble import ReviewerResult
from sandbox_executor.review_report import resolve_report_title
from sandbox_executor.review_target import ReviewTarget, ReviewTargetError, is_pr_reference, resolve_review_target

_COVERED_METHODS = frozenset({SAME_HEAD, SAME_FINGERPRINT, BOOKKEEPING})
_INTENTS_LEDGER_REL = os.path.join("holon-knowledge", "ledger", "intents.jsonl")
_EXECUTIONS_LEDGER_REL = os.path.join("holon-knowledge", "ledger", "executions.jsonl")


class _StandaloneApprovalError(RuntimeError):
    pass


@dataclasses.dataclass(frozen=True)
class _StandaloneApprovalOptions:
    worktree: str
    target: str
    result_path: str
    agent: str
    model: str
    skip_push: bool = False
    token_reduce: bool = False
    mitm_web: bool = False
    max_iterations: int = 25


def _read_container_result(result_path: str) -> dict[str, Any]:
    try:
        with open(result_path, encoding="utf-8") as handle:
            raw_text = handle.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise _StandaloneApprovalError(f"Review container result file could not be read: {exc}") from exc
    if not raw_text.strip():
        raise _StandaloneApprovalError("Review container result file is empty.")
    try:
        loaded = json.loads(raw_text)
    except ValueError as exc:
        raise _StandaloneApprovalError(f"Review container result file is not valid JSON: {exc}") from exc
    if not isinstance(loaded, dict):
        raise _StandaloneApprovalError("Review container result payload must be a JSON object.")
    if not review_loop_approved(loaded) or not isinstance(loaded.get("consensus"), dict):
        raise _StandaloneApprovalError("Review container result does not represent an approved consensus.")
    return loaded


def _strict_jsonl_rows(path: str) -> list[dict[str, Any]]:
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise _StandaloneApprovalError(f"Intents ledger '{path}' could not be read: {exc}") from exc

    def _raise_bad_line(line_no: int, exc: Exception) -> None:
        raise _StandaloneApprovalError(f"Intents ledger '{path}' is malformed at line {line_no}: {exc}") from exc

    return parse_jsonl_rows(text, on_bad_line=_raise_bad_line)


def _read_intent_row(worktree: str, head_branch: str) -> dict[str, Any]:
    intents_path = os.path.join(worktree, _INTENTS_LEDGER_REL)
    canonical_rows = _strict_jsonl_rows(intents_path) if os.path.lexists(intents_path) else []
    try:
        fragment_paths = iter_fragment_files(intents_path)
    except OSError as exc:
        raise _StandaloneApprovalError(f"Intents ledger fragments could not be listed: {exc}") from exc
    fragment_lists = [_strict_jsonl_rows(path) for path in fragment_paths]
    rows = merge_rows("intents.jsonl", canonical_rows, fragment_lists) if fragment_lists else canonical_rows
    matched: dict[str, Any] = {}
    for row in rows:
        branch = row.get("branch", "")
        if isinstance(branch, str) and branch and (head_branch == branch or head_branch.startswith(f"{branch}/")):
            matched = row
    return matched


def _resolve_worktree_head_sha(worktree: str) -> str:
    try:
        proc = run_git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=worktree, check=False)
    except (OSError, TimeoutError) as exc:
        raise _StandaloneApprovalError(f"Could not read HEAD commit in '{worktree}': {exc}") from exc
    sha = str(proc.stdout or "").strip() if proc.returncode == 0 else ""
    if not sha:
        detail = redact_agent_secrets(str(proc.stderr or "").strip() or "HEAD is not a valid commit")
        raise _StandaloneApprovalError(f"Could not resolve HEAD in '{worktree}': {detail}")
    return sha


def _resolve_host_target(worktree: str, raw_target: str) -> ReviewTarget:
    clean = raw_target.strip()
    if not clean:
        raise _StandaloneApprovalError("Review target is empty.")
    if is_pr_reference(clean):
        try:
            resolved = resolve_review_target(worktree, clean)
        except (ReviewTargetError, OSError, TimeoutError) as exc:
            raise _StandaloneApprovalError(f"Could not resolve review target '{clean}': {exc}") from exc
        if not resolved.head_sha:
            return dataclasses.replace(resolved, head_sha=_resolve_worktree_head_sha(worktree))
        return resolved
    return ReviewTarget(raw=clean, head_branch=clean, head_sha=_resolve_worktree_head_sha(worktree))


def _build_host_context(
    options: _StandaloneApprovalOptions,
    intent_data: dict[str, Any],
    head_branch: str,
    loop_res: dict[str, Any],
) -> FlowContext:
    consensus = loop_res["consensus"]
    iterations = int(consensus.get("iterations") or 1)
    context = FlowContext(
        target_worktree=options.worktree,
        intent_data=intent_data,
        execution_branch=head_branch,
        agent=options.agent,
        model=options.model,
        dry_run=False,
        skip_push=options.skip_push,
        max_review_iterations=options.max_iterations,
        token_reduce=options.token_reduce or options.mitm_web,
        mitm_web=options.mitm_web,
        review_iterations_done=iterations,
    )
    context.stage_results[FlowStage.REVIEW.value] = StageResult(
        stage=FlowStage.REVIEW,
        status=StageStatus.APPROVED,
        payload=loop_res,
    )
    return context


def _pr_number_of(loop_res: Mapping[str, Any], resolved: ReviewTarget) -> str:
    pr_payload = loop_res.get("pr")
    pr_number = pr_payload.get("pr_number") if isinstance(pr_payload, Mapping) else None
    return str(pr_number or resolved.pr_number or "")


def _run_acceptance_gate(
    context: FlowContext,
    review_target: str,
    resolved: ReviewTarget,
    github: GitHubAdapter,
    loop_res: dict[str, Any],
) -> None:
    issue_state = asked_issue_state(context, github, _pr_number_of(loop_res, resolved))
    if isinstance(issue_state, AcceptanceOutcome):
        if issue_state.status == FAILED:
            detail = issue_state.failure or "linked issue could not be read"
            raise _StandaloneApprovalError(f"Acceptance check failed: {detail}")
        if issue_state.status == NOT_APPLICABLE:
            return
    resumed = resume_engine_loop(context, review_target, github, None, budget_exhausted=True)
    if resumed is None:
        raise _StandaloneApprovalError("Acceptance check did not produce a result for linked issue criteria.")
    raw_consensus = resumed.get("consensus")
    resumed_consensus: Mapping[str, Any] = raw_consensus if isinstance(raw_consensus, Mapping) else {}
    if not resumed.get("approved") or not resumed_consensus.get("approved"):
        detail = str(resumed.get("error") or "linked issue acceptance check did not pass")
        raise _StandaloneApprovalError(detail)
    if ACCEPTANCE_RECORD_KEY in resumed_consensus:
        loop_res["consensus"][ACCEPTANCE_RECORD_KEY] = resumed_consensus[ACCEPTANCE_RECORD_KEY]


def _deserialize_reviewers(raw_reviewers: Any) -> list[ReviewerResult]:
    if not isinstance(raw_reviewers, list):
        return []
    deserialized: list[ReviewerResult] = []
    for item in raw_reviewers:
        if isinstance(item, Mapping):
            reviewer = reviewer_from_summary(item)
            if reviewer is not None:
                deserialized.append(reviewer)
    return deserialized


def _build_post_consensus_data(
    context: FlowContext,
    options: _StandaloneApprovalOptions,
    loop_res: Mapping[str, Any],
    reviewers: list[ReviewerResult],
) -> dict[str, Any]:
    consensus = loop_res["consensus"]
    raw_pr = loop_res.get("pr")
    pr_payload: Mapping[str, Any] = raw_pr if isinstance(raw_pr, Mapping) else {}
    consensus_data: dict[str, Any] = {key: loop_res[key] for key in _CONSENSUS_PASSTHROUGH_KEYS if key in loop_res}
    consensus_data.update(consensus)
    consensus_data.setdefault("agent", options.agent)
    consensus_data.setdefault("model", options.model)
    consensus_data.setdefault("ensemble_size", len(reviewers) or 1)
    consensus_data.setdefault("intent_data", context.intent_data)
    if pr_payload.get("pr_url"):
        consensus_data.setdefault("pr_url", pr_payload["pr_url"])
    if pr_payload.get("pr_number"):
        consensus_data.setdefault("pr_number", pr_payload["pr_number"])
    return consensus_data


def _post_host_approval(
    context: FlowContext,
    options: _StandaloneApprovalOptions,
    resolved: ReviewTarget,
    github: GitHubAdapter,
    loop_res: dict[str, Any],
) -> None:
    review_target = resolved.raw if resolved.is_pr else resolved.head_branch
    reviewers = _deserialize_reviewers(loop_res.get("reviewers"))
    consensus_data = _build_post_consensus_data(context, options, loop_res, reviewers)
    proxy_env = review_proxy_env(context)
    title = resolve_report_title(context.intent_data, resolved, review_target)
    exec_file = os.path.join(options.worktree, _EXECUTIONS_LEDGER_REL)
    iterations = int(loop_res["consensus"].get("iterations") or 1)
    post_error, _posting_res = post_review_consensus(
        functools.partial(post_pr_review_consensus, github=github),
        context,
        exec_file,
        PostRequest(
            repo_dir=options.worktree,
            review_target=review_target,
            consensus_data=consensus_data,
            proxy_env=proxy_env,
            reviewers=reviewers,
            title=title,
            iteration=iterations,
            mergeability_probe=functools.partial(check_pr_mergeability, github=github),
        ),
    )
    if post_error:
        raise _StandaloneApprovalError(post_error)


def _complete_standalone_approval(options: _StandaloneApprovalOptions) -> int:
    try:
        loop_res = _read_container_result(options.result_path)
        resolved = _resolve_host_target(options.worktree, options.target)
        review_target = resolved.raw if resolved.is_pr else resolved.head_branch
        intent_data = _read_intent_row(options.worktree, resolved.head_branch)
        context = _build_host_context(options, intent_data, resolved.head_branch, loop_res)
        coverage = approval_covers(context, options.worktree, resolved.head_sha)
        if coverage.covers is not True or coverage.how not in _COVERED_METHODS:
            raise _StandaloneApprovalError(
                f"Review approval does not cover current HEAD {resolved.head_sha[:12]} ({coverage.how})."
            )
        github = GitHubAdapter(options.worktree, review_proxy_env(context))
        _run_acceptance_gate(context, review_target, resolved, github, loop_res)
        _post_host_approval(context, options, resolved, github, loop_res)
    except _StandaloneApprovalError as exc:
        print(f"Error: {redact_agent_secrets(str(exc))}", file=sys.stderr)
        return 1
    print("[REVIEW APPROVED] Review Loop reached consensus approval and passed the host acceptance check.")
    return 0
