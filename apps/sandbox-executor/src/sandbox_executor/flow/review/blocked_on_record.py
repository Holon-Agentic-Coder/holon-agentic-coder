from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.out_of_touch_set_widening import _mark_out_of_touch_set_block
from sandbox_executor.out_of_touch_set_evidence import OutOfTouchSetRequest, halt_reason
from sandbox_executor.review_report import FindingRow

_BLOCKED_ON_KEY = "blocked_on"


def _active_blocked_on(context: FlowContext, head_sha: str) -> dict[str, Any] | None:
    record = context.review_state.get(_BLOCKED_ON_KEY)
    if isinstance(record, Mapping) and record.get("head_sha") == head_sha:
        return dict(record)
    context.review_state.pop(_BLOCKED_ON_KEY, None)
    return None


def _set_blocked_on(context: FlowContext, head_sha: str, carried: Sequence[FindingRow], reason: str) -> dict[str, Any]:
    record = {"head_sha": head_sha, "finding_ids": [row.id for row in carried], "reason": reason}
    context.review_state[_BLOCKED_ON_KEY] = record
    return dict(record)


def _set_out_of_touch_set_block(
    context: FlowContext, head_sha: str, blocked: Sequence[FindingRow], request: OutOfTouchSetRequest, reason: str
) -> dict[str, Any]:
    record = _set_blocked_on(context, head_sha, blocked, halt_reason(request, reason))
    _mark_out_of_touch_set_block(record)
    record["finding_ids"] = list(request.finding_ids)
    record["paths"] = [*request.paths, *request.rejected_tokens]
    context.review_state[_BLOCKED_ON_KEY] = dict(record)
    return record
