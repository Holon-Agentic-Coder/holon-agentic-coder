from __future__ import annotations

from enum import StrEnum
from typing import Any


class StageStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    HALTED_FOR_HUMAN = "halted_for_human"
    HALTED_NEEDS_RECUT = "halted-needs-recut"
    APPROVED = "approved"
    SKIPPED = "skipped"
    WAITING_FOR_LIMIT = "waiting-for-limit"

    @classmethod
    def from_str(cls, val: str | StageStatus) -> StageStatus:
        if isinstance(val, StageStatus):
            return val
        clean = str(val).strip().lower()
        for status in cls:
            if status.value == clean:
                return status
        raise ValueError(f"Unknown StageStatus '{val}'. Valid statuses: {[s.value for s in cls]}")


SUMMARY_STATUS_WORDS: dict[StageStatus, str] = {
    StageStatus.SUCCESS: "ok",
    StageStatus.FAILED: "failed",
    StageStatus.HALTED_FOR_HUMAN: "halted",
    StageStatus.HALTED_NEEDS_RECUT: "halted-needs-recut",
    StageStatus.APPROVED: "approved",
    StageStatus.SKIPPED: "skipped",
    StageStatus.PENDING: "pending",
    StageStatus.RUNNING: "running",
    StageStatus.WAITING_FOR_LIMIT: "waiting",
}
# why: HALTED_FOR_HUMAN is the legacy boundary value still found in older checkpoints and ledger rows
REVIEW_BOUNDARY_STATUSES: frozenset[StageStatus] = frozenset({StageStatus.APPROVED, StageStatus.HALTED_FOR_HUMAN})

_PIPELINE_STOP_STATUSES: frozenset[StageStatus] = frozenset({StageStatus.FAILED, StageStatus.HALTED_NEEDS_RECUT})


def _branch_leaf_id(branch: str | None) -> str | None:
    if not branch:
        return None
    leaf = branch.removesuffix("/_").rsplit("/", 1)[-1].strip()
    return leaf or None


def _stage_payload_id(payload: dict[str, Any], key: str) -> str | None:
    value = payload.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _context_intent_id(context: Any) -> str | None:
    recorded = context.intent_data.get("intent_id") if context.intent_data else None
    if isinstance(recorded, str) and recorded.strip():
        return recorded.strip()
    if not context.intent_branch:
        return None
    return _branch_leaf_id(context.intent_branch) or context.intent_branch


def _context_plan_id(context: Any) -> str | None:
    return _branch_leaf_id(context.plan_branch)
