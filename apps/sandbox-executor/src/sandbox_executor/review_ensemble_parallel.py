from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from sandbox_executor.review_request import (
    _PLACEHOLDER,
    ReviewRequest,
    _missing_inputs,
    _placeholder_values,
)

__all__ = [
    "DEFAULT_REVIEWER_CONCURRENCY",
    "QuotaGate",
    "dispatch_reviewers_concurrent",
    "reviewer_prompt_suffix",
    "shared_prompt_prefix",
    "validate_reviewer_concurrency",
]

DEFAULT_REVIEWER_CONCURRENCY = 1

_REPORT_PATH_INSTRUCTION = "Write your full review report with your file-write tool to `{report_rel}`."
_CONFIRMATION_INSTRUCTION = "When the report is complete, reply with one short confirmation line."


# why: the shared prefix must be byte-for-byte identical across reviewers of one iteration, so the agent-side
# why: prompt cache can serve it to every reviewer turn.
def shared_prompt_prefix(template_text: str, request: ReviewRequest, contract_prefix: str) -> str:
    values = _placeholder_values(request)
    body = _PLACEHOLDER.sub(lambda match: values[match.group(1)], template_text)
    return f"{body.rstrip()}\n\n{_missing_inputs(template_text, request)}{contract_prefix}"


def reviewer_prompt_suffix(report_rel: str) -> str:
    return f"{_REPORT_PATH_INSTRUCTION.format(report_rel=report_rel)} {_CONFIRMATION_INSTRUCTION}"


def validate_reviewer_concurrency(value: Any) -> int:
    if not (isinstance(value, int) and not isinstance(value, bool) and value >= 1):
        raise ValueError(f"reviewer concurrency must be a positive integer, got {value!r}")
    return value


# why: on_result runs on the dispatch thread as each reviewer finishes, so a caller can save a verdict the moment
# why: it lands instead of waiting for the last reviewer; workers only ever produce results and never save.
def dispatch_reviewers_concurrent[Result](
    indices: Sequence[int],
    runner: Callable[[int], Result],
    *,
    concurrency: int,
    on_result: Callable[[Result], None] | None = None,
) -> list[Result]:
    limit = validate_reviewer_concurrency(concurrency)
    ordered = sorted(indices)
    if not ordered:
        return []
    if limit == 1:
        results: list[Result] = []
        for index in ordered:
            result = runner(index)
            results.append(result)
            if on_result is not None:
                on_result(result)
        return results
    with ThreadPoolExecutor(max_workers=min(limit, len(ordered))) as pool:
        futures = {pool.submit(runner, index): index for index in ordered}
        done: dict[int, Result] = {}
        for future in as_completed(futures):
            result = future.result()
            done[futures[future]] = result
            if on_result is not None:
                on_result(result)
        return [done[index] for index in ordered]


# why: concurrent reviewers hit a quota together, so the one-shot wait and the stage credit it buys share one lock:
# why: only the first reviewer to breach waits, and the credit is applied exactly once.
class QuotaGate:
    def __init__(self, sleep: Callable[[float], None]) -> None:
        self._sleep = sleep
        self._lock = threading.Lock()
        self._used = False

    def wait_for_reset(self, seconds: float, timer: Any) -> bool:
        with self._lock:
            if self._used:
                return False
            self._used = True
        self._sleep(seconds)
        with self._lock:
            timer.credit(seconds)
        return True
