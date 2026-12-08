from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review import verdict

_AWAITING_GREEN_CI_KEY = "awaiting_green_ci"


def ci_status_is_green(status: Mapping[str, Any] | None) -> bool:
    if not isinstance(status, Mapping):
        return False
    total = status.get("total", 0)
    return (
        status.get("source") == "github_cli"
        and status.get("measured") is not False
        and isinstance(total, int)
        and not isinstance(total, bool)
        and total > 0
        and status.get("all_passed") is True
        and status.get("failed", 0) == 0
        and status.get("pending", 0) == 0
    )


def await_green_ci(context: FlowContext, pending: Sequence[Any]) -> None:
    awaiting_ids = list(dict.fromkeys(d.id for d in pending if d.disposition == "applied" and not d.commit_sha))
    if awaiting_ids:
        context.review_state[_AWAITING_GREEN_CI_KEY] = awaiting_ids


def forget_awaiting_green_ci(context: FlowContext) -> None:
    if _AWAITING_GREEN_CI_KEY in context.review_state:
        del context.review_state[_AWAITING_GREEN_CI_KEY]


def _approved_cleanly_on_green_ci(state: Any) -> bool:
    return (
        bool(state.reviewed_head_sha)
        and ci_status_is_green(state.last_ci_status)
        and not state.blockers
        and not verdict._verdict_count_blocker(state.reviewers)
        and not verdict.not_approved_verdicts(state.reviewers)
    )


def settle_on_green_ci(context: FlowContext, state: Any) -> bool:
    awaiting_ids = context.review_state.get(_AWAITING_GREEN_CI_KEY)
    if not isinstance(awaiting_ids, list) or not awaiting_ids:
        return False
    settled_ids = {d.id for d in state.pending_dispositions if d.disposition == "applied" and d.id in awaiting_ids}
    if not settled_ids:
        # why: the pending dispositions the record described were already recorded or dropped, nothing is left to settle
        forget_awaiting_green_ci(context)
        return False
    if not _approved_cleanly_on_green_ci(state):
        return False
    head_sha = state.reviewed_head_sha
    state.pending_dispositions = tuple(
        replace(d, commit_sha=d.commit_sha or head_sha) if d.id in settled_ids and d.disposition == "applied" else d
        for d in state.pending_dispositions
    )
    forget_awaiting_green_ci(context)
    context.log(
        f"[Review Loop] Settled {len(settled_ids)} carried finding(s) answered applied without a new diff on "
        f"{head_sha[:8]} (CI is green and all three reviewers approved)."
    )
    return True
