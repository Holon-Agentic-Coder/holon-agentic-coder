from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass

DEFAULT_MAX_TRANSIENT_RETRIES = 2


@dataclass(frozen=True)
class FlowLimits:
    no_fallback: bool = False
    max_transient_retries: int = DEFAULT_MAX_TRANSIENT_RETRIES


# why: a module global, not a ContextVar, so review ensemble threads (which inherit no context) see the run's limits
_active_limits = FlowLimits()


def current_flow_limits() -> FlowLimits:
    return _active_limits


@contextmanager
def apply_flow_limits(limits: FlowLimits) -> Generator[FlowLimits]:
    global _active_limits
    previous, _active_limits = _active_limits, limits
    try:
        yield limits
    finally:
        _active_limits = previous
