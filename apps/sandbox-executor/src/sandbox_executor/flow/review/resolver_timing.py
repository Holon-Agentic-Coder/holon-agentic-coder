from __future__ import annotations

import dataclasses
import threading
import time
from collections.abc import Callable

from sandbox_executor.flow.context import FlowContext


@dataclasses.dataclass(frozen=True)
class _ResolverPassSeconds:
    container: float | None = None
    guards_and_push: float | None = None


@dataclasses.dataclass
class _PendingPassSeconds:
    # why: holding the log list keeps its id from being reused by another flow while its seconds are pending.
    flow_log: list[str]
    container: float = 0.0
    guards_and_push: float = 0.0


_PENDING_LOCK = threading.Lock()
_PENDING_BY_FLOW_LOG: dict[int, _PendingPassSeconds] = {}


def _log_resolver_pass_timing(
    context: FlowContext,
    iteration: int,
    started: float,
    dispatched: float,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    container_seconds = max(0.0, dispatched - started)
    guards_and_push_seconds = max(0.0, clock() - dispatched)
    total_seconds = container_seconds + guards_and_push_seconds
    context.log(
        f"[Review Loop] Resolver pass for iteration {iteration} took {total_seconds:.1f}s: "
        f"container {container_seconds:.1f}s, guards and push {guards_and_push_seconds:.1f}s."
    )
    # why: streaming resolvers log from worker threads on copies of the loop context that share only its log list,
    # why: so the seconds are keyed by that list and several passes in one iteration add up without a lost update.
    with _PENDING_LOCK:
        pending = _PENDING_BY_FLOW_LOG.setdefault(id(context.logs), _PendingPassSeconds(context.logs))
        pending.container += container_seconds
        pending.guards_and_push += guards_and_push_seconds


def _take_resolver_pass_seconds(context: FlowContext) -> _ResolverPassSeconds:
    with _PENDING_LOCK:
        pending = _PENDING_BY_FLOW_LOG.pop(id(context.logs), None)
    if pending is None:
        return _ResolverPassSeconds()
    return _ResolverPassSeconds(pending.container, pending.guards_and_push)
