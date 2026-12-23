from __future__ import annotations

from datetime import datetime

from sandbox_executor.preflight_model_error import UNKNOWN_MODEL_CAUSE, is_agy_model_rejection
from sandbox_executor.quota_park import rendered_quota_cause
from sandbox_executor.review_failure import redacted_excerpt
from sandbox_executor.turns import TurnResult


def execution_failure_cause(turn: TurnResult, now: datetime) -> str | None:
    start_error = getattr(turn, "start_error", None)
    if start_error:
        return start_error
    quota_cause = rendered_quota_cause(turn, now)
    if quota_cause is not None:
        return quota_cause
    if is_agy_model_rejection(redacted_excerpt(turn.stderr, turn.stdout)):
        return UNKNOWN_MODEL_CAUSE
    return None
