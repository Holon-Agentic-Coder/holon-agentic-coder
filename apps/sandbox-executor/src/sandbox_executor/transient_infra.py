from __future__ import annotations

import re
import time
from collections.abc import Callable, Sequence

from sandbox_executor.redaction import redact_agent_secrets

_TRANSIENT_MARKERS = (
    "could not resolve host",
    "temporary failure in name resolution",
    "name or service not known",
    "no such host",
    "connection reset",
    "connection refused",
    "connection timed out",
    "operation timed out",
    "network is unreachable",
)
_CONTAINER_START_FAILURE = re.compile(
    r"\bexit(?:ed)?(?:\s+with)?(?:\s+(?:code|status))?\s+125\b(?!\.\d)", re.IGNORECASE
)
# why: a local command timeout echoes the whole command line, so a marker inside it proves nothing about the network,
# why: and the timed-out command may already have taken effect, so repeating it is not safe.
_LOCAL_COMMAND_TIMEOUT = re.compile(r"timed out after \d+(?:\.\d+)? seconds", re.IGNORECASE)
# why: a joined detail can mix a permanent API rejection with a network blip from another step; the rejection wins.
_PERMANENT_FAILURE = re.compile(r"\bHTTP 4\d\d\b|\bbad credentials\b", re.IGNORECASE)
# why: GitHub answers these during brief server-side outages and the same call succeeds a minute later;
# why: a consensus post once halted a review stage on a 504 that cleared on its own.
_SERVER_FAILURE = re.compile(
    r"\bHTTP 50[0234]\b|\bbad gateway\b|\bgateway timeout\b|\bservice unavailable\b", re.IGNORECASE
)
_MAX_TOTAL_WAIT_SECONDS = 120.0
_DEFAULT_BACKOFF_SECONDS = (5.0, 15.0, 30.0)
_MAX_LOGGED_DETAIL_CHARS = 2000


def is_transient_infra_failure(detail: str) -> bool:
    if not detail:
        return False
    if _LOCAL_COMMAND_TIMEOUT.search(detail) or _PERMANENT_FAILURE.search(detail):
        return False
    lowered = detail.lower()
    if _CONTAINER_START_FAILURE.search(lowered):
        return True
    return bool(_SERVER_FAILURE.search(detail)) or any(marker in lowered for marker in _TRANSIENT_MARKERS)


def _loggable_detail(detail: str) -> str:
    # why: redact before truncating, so a secret cut at the boundary cannot slip past the redaction patterns.
    safe_detail = redact_agent_secrets(detail)
    if len(safe_detail) > _MAX_LOGGED_DETAIL_CHARS:
        safe_detail = safe_detail[: _MAX_LOGGED_DETAIL_CHARS - 3] + "..."
    return safe_detail


def _refuse_unbounded_backoff(backoff_seconds: Sequence[float]) -> None:
    if any(wait < 0 for wait in backoff_seconds):
        raise ValueError("a backoff wait must not be negative")
    if sum(backoff_seconds) > _MAX_TOTAL_WAIT_SECONDS:
        raise ValueError(f"the backoff schedule waits longer than {_MAX_TOTAL_WAIT_SECONDS:g} seconds in total")


def retry_transient_infra[Result](
    operation: Callable[[], Result],
    failure_detail: Callable[[Result], str],
    log: Callable[[str], None],
    *,
    backoff_seconds: Sequence[float] = _DEFAULT_BACKOFF_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Result:
    _refuse_unbounded_backoff(backoff_seconds)
    try_limit = len(backoff_seconds) + 1
    for try_number, wait_seconds in enumerate(backoff_seconds, start=1):
        result = operation()
        detail = failure_detail(result)
        if not is_transient_infra_failure(detail):
            return result
        safe_detail = _loggable_detail(detail)
        log(
            f"transient infrastructure failure on try {try_number} of {try_limit}, "
            f"retrying in {wait_seconds:g}s: {safe_detail}"
        )
        sleep_fn(wait_seconds)
    last_result = operation()
    last_detail = failure_detail(last_result)
    if is_transient_infra_failure(last_detail):
        safe_detail = _loggable_detail(last_detail)
        log(f"transient infrastructure failure on try {try_limit} of {try_limit}, no try left: {safe_detail}")
    return last_result
