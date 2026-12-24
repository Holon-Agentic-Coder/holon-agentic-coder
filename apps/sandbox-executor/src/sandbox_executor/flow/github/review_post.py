from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.adapter_runner import GhResult
from sandbox_executor.flow.github.forge import GitForge
from sandbox_executor.flow.github.review_policy import (
    GH_UNAVAILABLE_MESSAGE,
    CommentAttempt,
    ReviewAttempt,
    comment_not_attempted_output,
    gh_unavailable_outcome,
    posting_outcome,
    review_failed_output,
    review_flag,
    review_submitted_output,
)
from sandbox_executor.review_ensemble import ReviewerResult
from sandbox_executor.review_report import build_pr_review_consensus_report, report_approves

logger = logging.getLogger(__name__)

_APPROVE_FLAG = "--approve"
_COMMENT_FLAG = "--comment"
_SELF_APPROVAL_MARKERS = ("422", "Can not approve your own pull request", "PullRequestReviewAuthorError")
_DISCUSSION_COMMENT_POSTED_MESSAGE = "Discussion comment posted successfully."


def post_pr_review_consensus(  # noqa: PLR0913
    repo_dir: str,
    target: str,
    consensus_data: dict[str, Any],
    proxy_env: dict[str, str] | None = None,
    *,
    reviewers: list[ReviewerResult] | None = None,
    title: str | None = None,
    github: GitForge | None = None,
) -> dict[str, Any]:
    clean_target = str(target or "").strip()
    # why: only the report's own guard decides approval (APPROVED verdict, every reviewer clean, no role at CHANGES),
    # why: so no caller flag or status can promote a non-approving review to --approve
    approved = report_approves(consensus_data, reviewers or [])

    report_text = build_pr_review_consensus_report(
        repo_dir=repo_dir,
        target=clean_target,
        consensus_data=consensus_data,
        reviewers=reviewers or [],
        title=title,
    )

    github = github or GitHubAdapter(repo_dir, proxy_env)
    if not github.available:
        logger.warning(GH_UNAVAILABLE_MESSAGE)
        return gh_unavailable_outcome(clean_target, approved)

    call = _GhCall(github, clean_target, report_text)
    if clean_target:
        review = _submit_review(call, review_flag(approved))
    else:
        review = ReviewAttempt(False, review_flag(approved), False, False, "")
    # why: the plain discussion comment is the last resort after a failed review ladder, so the report always lands on
    # why: the PR and is never posted twice
    return posting_outcome(clean_target, review, _post_discussion_comment(call, review))


@dataclass(frozen=True)
class _GhCall:
    github: GitForge
    target: str
    report_text: str


class _GhSpawnError(RuntimeError):
    pass


def _ran(result: GhResult) -> GhResult:
    if result.error:
        raise _GhSpawnError(result.error)
    return result


def _review_exception(flag: str, self_approval_fallback: bool, exc: Exception) -> ReviewAttempt:
    logger.warning("gh pr review encountered exception: %s", exc)
    return ReviewAttempt(True, flag, False, self_approval_fallback, f"gh pr review encountered exception: {exc}")


def _submit_self_approval_fallback(call: _GhCall) -> ReviewAttempt:
    try:
        fallback = _ran(call.github.gh_result(["pr", "review", call.target, _COMMENT_FLAG, "--body", call.report_text]))
    except Exception as exc:
        logger.warning("self-approval fallback review failed (%s)", type(exc).__name__)
        return _review_exception(_COMMENT_FLAG, True, exc)
    if fallback.returncode == 0:
        return ReviewAttempt(True, _COMMENT_FLAG, True, True, review_submitted_output(fallback.stdout, fallback=True))
    output = review_failed_output(fallback.returncode, fallback.stderr, fallback.stdout, fallback=True)
    return ReviewAttempt(True, _COMMENT_FLAG, False, True, output)


def _submit_review(call: _GhCall, flag: str) -> ReviewAttempt:
    try:
        proc = _ran(call.github.gh_result(["pr", "review", call.target, flag, "--body", call.report_text]))
        if proc.returncode == 0:
            return ReviewAttempt(True, flag, True, False, review_submitted_output(proc.stdout))
        if flag != _APPROVE_FLAG or not any(marker in (proc.stderr or "") for marker in _SELF_APPROVAL_MARKERS):
            return ReviewAttempt(
                True, flag, False, False, review_failed_output(proc.returncode, proc.stderr, proc.stdout)
            )
        logger.info("Author self-approval restriction encountered (HTTP 422). Falling back to official review comment.")
    except Exception as exc:
        logger.warning("review submission failed (%s)", type(exc).__name__)
        return _review_exception(flag, False, exc)
    return _submit_self_approval_fallback(call)


def _post_discussion_comment(call: _GhCall, review: ReviewAttempt) -> CommentAttempt:
    if not review.attempted or review.success:
        return CommentAttempt(False, False, comment_not_attempted_output(review.attempted))
    try:
        proc = _ran(call.github.gh_result(["pr", "comment", call.target, "--body", call.report_text]))
        if proc.returncode == 0:
            return CommentAttempt(True, True, (proc.stdout or "").strip() or _DISCUSSION_COMMENT_POSTED_MESSAGE)
        logger.warning("gh pr comment failed with returncode %s: %s", proc.returncode, proc.stderr)
        failure = f"gh pr comment failed (exit code {proc.returncode}): {proc.stderr or proc.stdout or ''}".strip()
        return CommentAttempt(True, False, failure)
    except Exception as exc:
        logger.warning("gh pr comment encountered exception: %s", exc)
        return CommentAttempt(True, False, f"gh pr comment encountered exception: {exc}")
