from __future__ import annotations

import time
from collections.abc import Callable

from sandbox_executor.flow.context import FlowContext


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
