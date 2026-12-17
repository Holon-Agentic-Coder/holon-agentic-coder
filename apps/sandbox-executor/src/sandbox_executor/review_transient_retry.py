from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from typing import Protocol

logger = logging.getLogger(__name__)

_TRANSIENT_MARKERS = (
    "request timed out",
    "request timeout",
    "unrecoverable tool call",
    "malformed tool call",
    "connection reset",
    "connection refused",
    "temporarily unavailable",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
)
_MODEL_NOT_FOUND_PARTS = ("model", "not found")
_DEFAULT_BACKOFF_SECONDS = (5.0, 15.0)


class RetryableReviewerResult(Protocol):
    @property
    def failure_reason(self) -> str | None: ...

    @property
    def retry_after_seconds(self) -> float | None: ...


def is_transient_reviewer_failure(result: RetryableReviewerResult) -> bool:
    # why: the quota wait path owns retry_after_seconds, so those results must not be double-retried in place.
    if result.retry_after_seconds is not None:
        return False
    reason = result.failure_reason
    if not reason:
        return False
    lowered = reason.lower()
    if any(marker in lowered for marker in _TRANSIENT_MARKERS):
        return True
    return all(part in lowered for part in _MODEL_NOT_FOUND_PARTS)


def retry_transient_reviewer[Result: RetryableReviewerResult](
    run: Callable[[], Result],
    first: Result,
    discard_scratch: Callable[[], None],
    backoff_seconds: Sequence[float] = _DEFAULT_BACKOFF_SECONDS,
    sleep_fn: Callable[[float], None] | None = None,
) -> Result:
    # why: the wired dispatch call passes no sleeper, so time.sleep is resolved at call time to stay patchable in tests.
    sleeper = sleep_fn if sleep_fn is not None else time.sleep
    result = first
    for attempt, wait in enumerate(backoff_seconds, start=1):
        if not is_transient_reviewer_failure(result):
            return result
        logger.warning(
            "Reviewer transient failure on retry %d of %d, rerunning in %.0f s: %s",
            attempt,
            len(backoff_seconds),
            wait,
            result.failure_reason,
        )
        sleeper(wait)
        discard_scratch()
        result = run()
    return result
