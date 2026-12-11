from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.transient_infra import retry_transient_infra

logger = logging.getLogger(__name__)


def failure_text(result: dict[str, Any]) -> str:
    text = str(result.get("output") or "").strip()
    return text or f"gh reported no output (action {result.get('action')})"


def raised_pr_result(exc: BaseException) -> dict[str, Any]:
    return {
        "attempted": True,
        "success": False,
        "action": "error",
        "pr_number": None,
        "output": redact_agent_secrets(f"{type(exc).__name__}: {exc}"),
        "pr_url": None,
    }


def _retry_detail(result: dict[str, Any]) -> str:
    # why: a created or updated PR must never be read as a failure text that the retry could match.
    return "" if result.get("success") else failure_text(result)


def open_review_pr(
    attempt: Callable[[], dict[str, Any]],
    log: Callable[[str], None],
    review_target: str,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[dict[str, Any], str | None]:
    result = retry_transient_infra(
        attempt, _retry_detail, lambda line: log(f"[Review Loop] PR create: {line}"), sleep_fn=sleep_fn
    )
    if result.get("success"):
        log(f"[Review Loop] PR {result.get('action')} successful for '{review_target}'.")
        return result, None
    reason = f"PR create failed for '{review_target}': {failure_text(result)}"
    logger.warning("%s", reason)
    log(f"[Review Loop] WARNING: {reason}; review stops before any reviewer runs.")
    return result, reason
