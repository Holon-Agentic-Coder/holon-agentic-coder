from __future__ import annotations

import enum
import logging
import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.agent_api_error import MESSAGE_MAX_CHARS, detect_api_error
from sandbox_executor.budgets import BudgetBreach
from sandbox_executor.calibration import CalibrationFormatError, CalibrationSelfCheckError
from sandbox_executor.ledger import LedgerRewriteError
from sandbox_executor.preflight import PreflightStatus
from sandbox_executor.preflight_output import matching_statuses
from sandbox_executor.provider_limits import limit_stop_of_turn
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.review_failure import FailureCause, ReviewerFailure, quota_wait_seconds, wait_ceiling

logger = logging.getLogger(__name__)

CALIBRATE_MAX_ATTEMPTS = 3
# why: retry n (1-based) waits entry n - 1 and reuses the last entry once attempts outnumber the entries
CALIBRATE_RETRY_BACKOFF_SECONDS = (10.0, 30.0)

# why: the stage fails closed on these errors itself, so they are re-raised unchanged, never classified or retried
_NEVER_RETRIED = (LedgerRewriteError, CalibrationFormatError, CalibrationSelfCheckError)
_TRANSIENT_TYPES = (subprocess.TimeoutExpired, TimeoutError, ConnectionError)
# why: a fired stage budget leaves no time for another attempt; only turn and stall breaches are retried
_TRANSIENT_BUDGETS = frozenset({"turn", "stall"})
_AUTH_STATUSES = {PreflightStatus.NOT_LOGGED_IN, PreflightStatus.EXPIRED_KEY}
_OVERLOADED_RE = re.compile(
    r"\boverloaded\b|(?:HTTP|status|code|error)[\s:=]*5\d\d\b|\b5\d\d\s+(?:server\s+error|service\s+unavailable)",
    re.IGNORECASE,
)


class RetryKind(enum.StrEnum):
    TRANSIENT = "transient"
    QUOTA = "quota"
    PERMANENT = "permanent"


@dataclass(frozen=True)
class CalibrateFailure:
    kind: RetryKind
    cause: str
    wait_seconds: float | None = None
    quota_exhausted: bool = False
    account_wide: bool = False
    reset_at: datetime | None = None
    unknown_zone: str | None = None


# why: Stage 5 fails closed rather than writing a stub fallback report that reports success (incident PR #249)
class CalibrationRetriesExhausted(Exception):
    def __init__(self, attempts: int, causes: list[str]) -> None:
        self.attempts = attempts
        self.causes = list(causes)
        last = self.causes[-1] if self.causes else "unknown"
        super().__init__(f"{attempts} attempt(s) failed; last: {last}")


class _CalibrateAccountLimitError(Exception):
    def __init__(self, failure: CalibrateFailure, original: Exception) -> None:
        self.failure = failure
        self.original = original
        super().__init__(failure.cause)


def redacted_cause(exc: BaseException) -> str:
    text = redact_agent_secrets(str(exc)) or type(exc).__name__
    return text[:MESSAGE_MAX_CHARS]


def _kind_by_type(exc: Exception) -> RetryKind | None:
    if isinstance(exc, BudgetBreach):
        return RetryKind.TRANSIENT if exc.budget_name in _TRANSIENT_BUDGETS else RetryKind.PERMANENT
    return RetryKind.TRANSIENT if isinstance(exc, _TRANSIENT_TYPES) else None


def _classify_limit_stop(limit_stop: Any, cause: str, now: datetime, ceiling: float) -> CalibrateFailure:
    reset_at = limit_stop.reset_at
    if limit_stop.account_wide:
        # why: account limits in calibration use HOLON_LIMIT_WAIT_MAX_SECONDS, never the shorter reviewer ceiling.
        return CalibrateFailure(
            RetryKind.QUOTA,
            cause,
            quota_exhausted=True,
            account_wide=True,
            reset_at=reset_at,
            unknown_zone=limit_stop.unknown_zone,
        )
    wait = (reset_at - now).total_seconds() if reset_at else None
    seconds = quota_wait_seconds(ReviewerFailure(FailureCause.QUOTA, cause, reset_at, wait), ceiling)
    kind = RetryKind.PERMANENT if seconds is None else RetryKind.QUOTA
    return CalibrateFailure(
        kind,
        cause,
        wait_seconds=seconds,
        quota_exhausted=True,
        reset_at=reset_at,
        unknown_zone=limit_stop.unknown_zone,
    )


def classify_calibrate_error(exc: Exception, now: datetime, ceiling: float) -> CalibrateFailure:
    cause = redacted_cause(exc)
    kind = _kind_by_type(exc)
    if kind is not None:
        return CalibrateFailure(kind, cause)
    text = str(exc)
    if matching_statuses(text) & _AUTH_STATUSES:
        return CalibrateFailure(RetryKind.PERMANENT, cause)
    # why: an exception text is judged as a failed turn's error output, so a quoted limit sentence or a branch name
    # why: that names a limit decides nothing.
    limit_stop = limit_stop_of_turn(1, text, "", now)
    if limit_stop is not None:
        return _classify_limit_stop(limit_stop, cause, now, ceiling)
    if detect_api_error(text) or _OVERLOADED_RE.search(text):
        return CalibrateFailure(RetryKind.TRANSIENT, cause)
    return CalibrateFailure(RetryKind.PERMANENT, cause)


@dataclass
class _RetryState:
    log_fn: Callable[[str], None]
    retry_safe: Callable[[], bool]
    ceiling: float
    causes: list[str] = field(default_factory=list)
    quota_waited: bool = False
    on_quota_exhausted: Callable[[CalibrateFailure], str | None] | None = None
    stepped_model: str | None = None

    def delay_after(self, failure: CalibrateFailure) -> float | None:
        attempt = len(self.causes)
        if failure.kind is RetryKind.PERMANENT or attempt >= CALIBRATE_MAX_ATTEMPTS:
            return None
        if failure.kind is RetryKind.QUOTA and self.quota_waited:
            return None
        # why: a retry after a report change or a new /calibrated commit would re-append a ledger row or commit twice
        if not self.retry_safe():
            self.log_fn("Calibration attempt left a report change or a new /calibrated commit; not safe to retry.")
            return None
        if failure.kind is RetryKind.QUOTA:
            self.quota_waited = True
            return failure.wait_seconds
        return CALIBRATE_RETRY_BACKOFF_SECONDS[min(attempt, len(CALIBRATE_RETRY_BACKOFF_SECONDS)) - 1]

    def _step_down(self, failure: CalibrateFailure) -> str | None:
        if not failure.quota_exhausted or self.on_quota_exhausted is None:
            return None
        if len(self.causes) >= CALIBRATE_MAX_ATTEMPTS or not self.retry_safe():
            return None
        return self.on_quota_exhausted(failure)

    def record(self, exc: Exception) -> float:
        failure = classify_calibrate_error(exc, datetime.now(UTC), self.ceiling)
        if failure.account_wide:
            raise _CalibrateAccountLimitError(failure, exc) from exc
        self.causes.append(failure.cause)
        attempt = len(self.causes)
        replacement = self._step_down(failure)
        if replacement:
            self.stepped_model = replacement
            self.log_fn(
                f"Calibration attempt {attempt}/{CALIBRATE_MAX_ATTEMPTS} failed (quota): {failure.cause}; "
                f"stepping down to {replacement} and retrying."
            )
            # why: the next rung has its own quota, so there is no reset to wait for
            return 0.0
        delay = self.delay_after(failure)
        prefix = f"Calibration attempt {attempt}/{CALIBRATE_MAX_ATTEMPTS} failed ({failure.kind}): {failure.cause}"
        if delay is not None:
            self.log_fn(f"{prefix}; retrying in {delay:.0f}s.")
            return delay
        self.log_fn(f"{prefix}; not retrying.")
        if attempt == 1:
            raise exc
        raise CalibrationRetriesExhausted(attempt, self.causes) from exc


def call_with_retries(
    calibrate: Callable[..., Any],
    *,
    log_fn: Callable[[str], None],
    retry_safe: Callable[[], bool],
    before_retry: Callable[[int], None] | None = None,
    on_quota_exhausted: Callable[[CalibrateFailure], str | None] | None = None,
) -> Callable[..., Any]:

    def run(**kwargs: Any) -> Any:
        state = _RetryState(log_fn, retry_safe, wait_ceiling(os.environ), on_quota_exhausted=on_quota_exhausted)
        while True:
            try:
                return calibrate(**kwargs)
            except _NEVER_RETRIED:
                raise
            except Exception as exc:
                logger.warning("calibrate retry failed (%s)", type(exc).__name__)
                time.sleep(state.record(exc))
                if state.stepped_model:
                    kwargs["evaluating_model"] = state.stepped_model
                    state.stepped_model = None
                if before_retry is not None:
                    before_retry(len(state.causes))

    return run
