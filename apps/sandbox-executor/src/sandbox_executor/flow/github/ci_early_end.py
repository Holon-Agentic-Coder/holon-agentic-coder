from __future__ import annotations

import contextlib
from collections.abc import Mapping
from concurrent.futures import Future, as_completed
from dataclasses import replace
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.resolver_result import PREPARATION_FAILED


def _refusal_of(future: Future[Any]) -> str:
    if future.exception() is not None:
        return ""
    error = str(future.result().outcome.error or "")
    return error if error.startswith(PREPARATION_FAILED) else ""


def _reason_when_all_refused(futures: Mapping[str, Future[Any]]) -> str:
    submitted = list(futures.values())
    if not submitted or not all(future.done() for future in submitted):
        return ""
    refusals = [_refusal_of(future) for future in submitted]
    return refusals[0] if all(refusals) else ""


def _await_first_started_resolver(futures: Mapping[str, Future[Any]], seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        for future in as_completed(list(futures.values()), timeout=seconds):
            if not _refusal_of(future):
                return


def _ending_with_refused_round(
    policy: CiWaitPolicy, context: FlowContext, iteration: int, futures: Mapping[str, Future[Any]]
) -> CiWaitPolicy:
    def sleep(seconds: float) -> None:
        began = policy.clock()
        _await_first_started_resolver(futures, seconds)
        if not _reason_when_all_refused(futures):
            policy.sleep(max(0.0, seconds - (policy.clock() - began)))

    def stop_when() -> bool:
        reason = _reason_when_all_refused(futures)
        if reason:
            context.log(
                f"[Review Loop] Round {iteration} ends without waiting for further CI checks: all "
                f"{len(futures)} resolver(s) were refused before they started: {reason}"
            )
        return bool(reason)

    return replace(policy, sleep=sleep, stop_when=stop_when)
