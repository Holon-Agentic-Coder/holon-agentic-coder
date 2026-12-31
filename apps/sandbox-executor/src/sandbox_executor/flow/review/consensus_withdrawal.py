from __future__ import annotations

import logging
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.approval_invalidation import (
    CommentLister,
    CommentPoster,
    approval_pr_number,
    gh_comment_lister,
    gh_comment_poster,
)
from sandbox_executor.flow.github.ci_failure_detail import short_sha
from sandbox_executor.flow.github.ci_head_checks import (
    CANCELLED_CONCLUSIONS,
    PASSING_CONCLUSIONS,
    PENDING_STATUSES,
)
from sandbox_executor.flow.github.ci_reverify import approved_head_of
from sandbox_executor.flow.review.approval_coverage import approved_fingerprint_of
from sandbox_executor.knowledge import CredentialRedactor
from sandbox_executor.ledger import generate_action_id
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.review_accounting import restart_review_passes

logger = logging.getLogger(__name__)

MARKER_PREFIX = "<!-- holon-consensus-withdrawn:"
MAX_COMMENT_CHARS = 4000
WITHDRAWAL_LABELS = ["review", "consensus-withdrawn", "merged-head-ci"]
CI_FAILED = "CI failed on the merged head"
REJECTED_SCOPED_FIX = "CI failed and the scoped review of its fix did not approve"
RESTART_STEP = "The review restarts at iteration 1 for the new head"
CAP_STEP = "The review restart cap was reached, so the review was not restarted and the flow stopped"
HALTED_STEP = "The flow stopped at Stage 4 with that review's open findings kept for a resume"
_Runs = Sequence[Mapping[str, Any]]


@dataclass(frozen=True)
class WithdrawalSeams:
    lister: CommentLister | None = None
    poster: CommentPoster | None = None


def withdrawal_marker(merged_head: str) -> str:
    return f"{MARKER_PREFIX}{merged_head} -->"


def failed_runs_of(record: Mapping[str, Any]) -> list[dict[str, Any]]:
    not_failed = PASSING_CONCLUSIONS | CANCELLED_CONCLUSIONS | PENDING_STATUSES
    runs = record.get("runs") or []
    failed = [run for run in runs if str(run.get("conclusion")) not in not_failed]
    return [
        {"run_id": run.get("run_id"), "name": run.get("name"), "conclusion": run.get("conclusion")} for run in failed
    ]


def _why(merged_head: str, reason: str | None) -> str:
    return f"{reason} on head {merged_head}" if reason else f"CI failed on merged head {merged_head}"


def render_withdrawal(
    approved_head: str | None,
    merged_head: str,
    failed_runs: _Runs,
    next_step: str = RESTART_STEP,
    reason: str | None = None,
) -> str:
    covered = f"`{short_sha(approved_head)}`" if approved_head else "an earlier commit"
    marker = withdrawal_marker(merged_head)
    lines = [
        "## ⚠️ Ensemble Consensus Approval withdrawn",
        "",
        f"The consensus approval of {covered} was withdrawn: {_why(f'`{short_sha(merged_head)}`', reason)}:",
        "",
        *(f"- {run.get('name')} (run {run.get('run_id') or 'n/a'}): {run.get('conclusion')}" for run in failed_runs),
        "",
        f"No calibration commit was pushed for this head. {next_step}; merging stays with a human maintainer.",
    ]
    text = CredentialRedactor.redact_text("\n".join(lines))[: MAX_COMMENT_CHARS - len(marker) - 2]
    return f"{text}\n\n{marker}"


def _withdrawal_row(
    context: FlowContext, approved: str | None, record: Mapping[str, Any], restart: bool, next_step: str
) -> dict[str, Any]:
    merged, failed, reason = str(record.get("head_sha") or ""), failed_runs_of(record), record.get("withdrawal_reason")
    named = ", ".join(f"{run.get('name')}: {run.get('conclusion')}" for run in failed) or "no check named"
    detail = f"{_why(merged, reason)} after the approval of {approved or 'an earlier head'}"
    detail += f". {next_step}." if reason else f": {named}. {next_step}."
    return {
        "action_id": generate_action_id("ACT-WITHDRAW"),
        "execution_id": f"REV-WITHDRAW-{int(datetime.now(UTC).timestamp())}",
        "action": f"Consensus approval withdrawn for {context.execution_branch}: {reason or CI_FAILED}",
        "category": "code",
        "target": str(context.execution_branch or ""),
        "outcome": "failure",
        "entry_type": "action",
        "action_origin": "pr_review",
        "labels": list(WITHDRAWAL_LABELS),
        "error_context": redact_agent_secrets(detail)[:2000],
        "approved_head": approved,
        "merged_head": merged,
        "failed_runs": failed,
        "review_restarted": restart,
        "approval_fingerprint": approved_fingerprint_of(context),
        "created_at": utc_now_z(),
    }


def _post_once(
    context: FlowContext, pr_target: str | None, body: str, merged: str, seams: WithdrawalSeams
) -> dict[str, Any]:
    if context.dry_run or context.skip_push:
        return {"posted": False, "reason": "dry run or push skipped"}
    if not pr_target:
        return {"posted": False, "reason": "no pull request to comment on"}
    repo_dir = context.target_worktree
    # why: the hidden marker keyed on the full merged SHA posts at most one comment per merged head.
    try:
        existing = (seams.lister or gh_comment_lister(repo_dir))(pr_target)
        if existing is None:
            return {"posted": False, "reason": "comments could not be listed"}
        if any(withdrawal_marker(merged) in comment for comment in existing):
            return {"posted": False, "reason": "already posted for this head"}
        posted = (seams.poster or gh_comment_poster(repo_dir))(pr_target, body)
    except Exception as exc:
        logger.warning("Consensus withdrawal comment failed: %s", redact_agent_secrets(str(exc)))
        posted = False
    if not posted:
        context.log(f"Warning: the consensus withdrawal comment on {pr_target} could not be posted.")
    return {"posted": posted, "reason": "posted" if posted else "the comment could not be posted"}


def _reset_review(context: FlowContext, withdrawn: dict[str, Any], halted: bool) -> None:
    review = context.stage_results.get("review")
    if review is not None:
        consensus = {**(review.payload.get("consensus") or {}), "approved": False, "withdrawn": withdrawn}
        review.payload = {**review.payload, "consensus": consensus}
    # why: a halted Stage 4 keeps its counter and carried findings so a resume continues that review.
    if not halted:
        restart_review_passes(context)


def _kept_on_baseline_block(context: FlowContext, record: Mapping[str, Any]) -> dict[str, Any] | None:
    from sandbox_executor.flow.review.approval_gates import diff_gate_holds
    from sandbox_executor.flow.review.ci_failure_routing import MAIN_BASELINE, baseline_block_of

    merged = str(record.get("head_sha") or "")
    block = baseline_block_of(context, merged)
    if record.get("withdrawal_reason") or block is None:
        return None
    if not diff_gate_holds(context, context.target_worktree, merged):
        return None
    approved = approved_head_of(context) or record.get("approved_head")
    reason = block["reason"]
    inherited = f"the CI failure on {merged} is inherited from the target branch ({MAIN_BASELINE})."
    why = inherited if reason == MAIN_BASELINE else f"the flow stopped on the CI failure of {merged}: {reason}"
    context.log(f"Consensus kept: the approval of {short_sha(approved)} stands because {why}")
    kept = {"merged_head": merged, "approved_head": approved, "action_id": None, "review_restarted": False}
    comment = {"posted": False, "reason": reason}
    kept.update(comment_posted=False, comment=comment, failed_runs=failed_runs_of(record))
    return {**kept, "withdrawn": False, "reason": reason}


def withdraw_consensus(
    context: FlowContext,
    record: Mapping[str, Any],
    seams: WithdrawalSeams | None = None,
    restart: bool = True,
    halted: bool = False,
) -> dict[str, Any]:
    # why: imported lazily because the gates import verdict and records, and records imports review_report.
    from sandbox_executor.flow.review.approval_gates import mark_pipeline_red
    from sandbox_executor.flow.review.records import record_review_action

    if kept := _kept_on_baseline_block(context, record):
        return kept
    approved = approved_head_of(context) or record.get("approved_head")
    merged = str(record.get("head_sha") or "")
    restart = restart and not halted
    next_step = HALTED_STEP if halted else RESTART_STEP if restart else CAP_STEP
    reason = record.get("withdrawal_reason")
    pr_target = approval_pr_number(context) or context.execution_branch
    failed = failed_runs_of(record)
    # why: ledger rows are append-only, so this row supersedes the approval by time instead of editing it.
    ledger_path = os.path.join(context.target_worktree, "holon-knowledge", "ledger", "executions.jsonl")
    row = record_review_action(context, ledger_path, _withdrawal_row(context, approved, record, restart, next_step))
    action_id = (row or {}).get("action_id")
    body = render_withdrawal(approved, merged, failed, next_step, reason)
    comment = _post_once(context, pr_target, body, merged, seams or WithdrawalSeams())
    withdrawn = {"merged_head": merged, "approved_head": approved, "action_id": action_id, "review_restarted": restart}
    if fingerprint := approved_fingerprint_of(context):
        withdrawn["approval_fingerprint"] = fingerprint
    _reset_review(context, withdrawn, halted)
    # why: a CI failure turns only the pipeline gate red; the diff gate survives it.
    if not reason:
        mark_pipeline_red(context, merged, failed)
    context.log(
        f"Consensus withdrawn: the approval of {short_sha(approved)} no longer stands because {_why(merged, reason)}; "
        f"ledger row {action_id or 'not written'}, comment {comment['reason']}."
    )
    return {**withdrawn, "comment_posted": comment["posted"], "comment": comment, "failed_runs": failed}


def withdrawn_consensus_of(context: FlowContext) -> dict[str, Any] | None:
    review = context.stage_results.get("review")
    withdrawn = ((review.payload.get("consensus") if review else None) or {}).get("withdrawn")
    return withdrawn if isinstance(withdrawn, dict) else None
