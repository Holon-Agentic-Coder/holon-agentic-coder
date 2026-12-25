from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NamedTuple

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_reverify import _consensus_of, approved_head_of
from sandbox_executor.flow.review.approval_fingerprint import _INTENT_REVISION_KEY, approval_fingerprint_of
from sandbox_executor.flow.review.approval_revision import (
    _BOOKKEEPING,
    _CHANGED,
    _SAME_FINGERPRINT,
    _SAME_HEAD,
    _UNKNOWN_CHANGE,
    _approval_counts,
)
from sandbox_executor.review_accounting import count_accounting

SAME_HEAD = _SAME_HEAD
SAME_FINGERPRINT = _SAME_FINGERPRINT
BOOKKEEPING = _BOOKKEEPING
CHANGED = _CHANGED
UNKNOWN_CHANGE = _UNKNOWN_CHANGE


class ApprovalCoverage(NamedTuple):
    covers: bool
    how: str
    recorded: str | None = None
    current: str | None = None


def approved_fingerprint_of(context: FlowContext) -> str | None:
    consensus = _consensus_of(context)
    fingerprint = str(consensus.get("approval_fingerprint") or "").strip()
    return fingerprint if consensus.get("approved") and fingerprint else None


def _approval_of(consensus: Mapping[str, Any]) -> dict[str, Any]:
    gates = consensus.get("gates")
    diff_gate = gates.get("diff") if isinstance(gates, Mapping) else None
    gate_revision = diff_gate.get(_INTENT_REVISION_KEY) if isinstance(diff_gate, Mapping) else None
    return {
        "reviewed_head": str(consensus.get("target_commit") or "").strip(),
        "fingerprint": str(consensus.get("approval_fingerprint") or "").strip(),
        "base_branch": consensus.get("base_branch"),
        _INTENT_REVISION_KEY: consensus.get(_INTENT_REVISION_KEY) or gate_revision,
    }


def approval_covers(context: FlowContext, repo_dir: str, head: str | None) -> ApprovalCoverage:
    approval = _approval_of(_consensus_of(context))
    approval.update(reviewed_head=approved_head_of(context), fingerprint=approved_fingerprint_of(context))
    standing = _approval_counts(context, repo_dir, head, approval, approval_fingerprint_of)
    if standing.how == BOOKKEEPING:
        count_accounting(context, "non_defect_churn", "bookkeeping", event=f"bookkeeping:{head}")
    return ApprovalCoverage(standing.counts, standing.how, standing.recorded, standing.current)
