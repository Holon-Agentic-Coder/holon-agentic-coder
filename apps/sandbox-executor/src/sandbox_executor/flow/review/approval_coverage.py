from __future__ import annotations

from typing import NamedTuple

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_reverify import _consensus_of, _same_commit, approved_head_of
from sandbox_executor.flow.review.approval_fingerprint import (
    FINGERPRINT_VERSION,
    _adds_amendment_row,
    _own_amendment_branches,
    approval_fingerprint_of,
    fingerprints_match,
    is_bookkeeping_only_move,
)
from sandbox_executor.review_accounting import count_accounting

SAME_HEAD = "same_head"
SAME_FINGERPRINT = "same_fingerprint"
BOOKKEEPING = "bookkeeping_only"
CHANGED = "changed"
UNKNOWN_CHANGE = "unknown"
_AMENDED = "amended"


class ApprovalCoverage(NamedTuple):
    covers: bool
    how: str
    recorded: str | None = None
    current: str | None = None


def approved_fingerprint_of(context: FlowContext) -> str | None:
    consensus = _consensus_of(context)
    fingerprint = str(consensus.get("approval_fingerprint") or "").strip()
    return fingerprint if consensus.get("approved") and fingerprint else None


def approval_covers(context: FlowContext, repo_dir: str, head: str | None) -> ApprovalCoverage:
    approved = approved_head_of(context)
    if _same_commit(approved, head):
        return ApprovalCoverage(True, SAME_HEAD)
    branches = _own_amendment_branches(context)
    if approved and head and _adds_amendment_row(repo_dir, approved, head, branches):
        return ApprovalCoverage(False, _AMENDED)
    if approved and head and is_bookkeeping_only_move(repo_dir, approved, head, branches):
        count_accounting(context, "non_defect_churn", "bookkeeping", event=f"bookkeeping:{head}")
        return ApprovalCoverage(True, BOOKKEEPING)
    recorded = approved_fingerprint_of(context)
    consensus = _consensus_of(context)
    base = str(consensus.get("base_branch") or context.intent_data.get("target_branch") or "main")
    current = (
        approval_fingerprint_of(repo_dir, head, base)
        if (recorded or "").startswith(f"{FINGERPRINT_VERSION}:")
        else None
    )
    if not current:
        return ApprovalCoverage(False, UNKNOWN_CHANGE, recorded)
    how = SAME_FINGERPRINT if fingerprints_match(recorded, current) else CHANGED
    return ApprovalCoverage(how == SAME_FINGERPRINT, how, recorded, current)
