from __future__ import annotations

import logging
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass

from sandbox_executor.env_resolve import env_value

logger = logging.getLogger(__name__)

DEFAULT_MAX_TRANSIENT_RETRIES = 3
DEFAULT_LIMIT_WAIT_MAX_SECONDS = 3600
LIMIT_WAIT_MAX_SECONDS_ENV = "HOLON_LIMIT_WAIT_MAX_SECONDS"
LIMIT_PARKED_EXIT_CODE = 3
AWAITING_INDEPENDENT_CHECK_EXIT_CODE = 4
FINISHED_FLOW_EXIT_CODES = frozenset({0, AWAITING_INDEPENDENT_CHECK_EXIT_CODE})
NO_FALLBACK_PAYLOAD_KEY = "no_fallback"


@dataclass(frozen=True)
class FlowLimits:
    no_fallback: bool = False
    max_transient_retries: int = DEFAULT_MAX_TRANSIENT_RETRIES
    limit_wait_max_seconds: int = DEFAULT_LIMIT_WAIT_MAX_SECONDS


# why: Stage 4 reviewers dispatch from worker threads, which would not inherit a ContextVar, so the flags live here.
_ACTIVE_FLOW_LIMITS: list[FlowLimits] = [FlowLimits()]


def limit_wait_max_seconds_from_env(env: Mapping[str, str] | None = None) -> int:
    raw = env_value(LIMIT_WAIT_MAX_SECONDS_ENV, env=env)
    if raw is None:
        return DEFAULT_LIMIT_WAIT_MAX_SECONDS
    try:
        seconds = int(raw.strip())
    except ValueError:
        seconds = -1
    if seconds < 0:
        logger.warning(
            "%s=%r is not a non-negative integer number of seconds; keeping %d.",
            LIMIT_WAIT_MAX_SECONDS_ENV,
            raw,
            DEFAULT_LIMIT_WAIT_MAX_SECONDS,
        )
        return DEFAULT_LIMIT_WAIT_MAX_SECONDS
    return seconds


def active_flow_limits() -> FlowLimits:
    return _ACTIVE_FLOW_LIMITS[-1]


@contextmanager
def flow_limits_scope(limits: FlowLimits) -> Generator[FlowLimits]:
    _ACTIVE_FLOW_LIMITS.append(limits)
    try:
        yield limits
    finally:
        _ACTIVE_FLOW_LIMITS.pop()


def no_fallback_payload_entry() -> dict[str, bool]:
    return {NO_FALLBACK_PAYLOAD_KEY: True} if active_flow_limits().no_fallback else {}
