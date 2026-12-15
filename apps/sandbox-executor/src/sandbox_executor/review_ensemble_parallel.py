from __future__ import annotations

import functools
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from sandbox_executor.review_request import (
    _PLACEHOLDER,
    ReviewRequest,
    _missing_inputs,
    _placeholder_values,
)

__all__ = [
    "DEFAULT_REVIEWER_CONCURRENCY",
    "bind_reviewer_concurrency",
    "dispatch_reviewers_concurrent",
    "reviewer_prompt_suffix",
    "shared_prompt_prefix",
    "validate_reviewer_concurrency",
]

DEFAULT_REVIEWER_CONCURRENCY = 1


def validate_reviewer_concurrency(value: Any) -> int:
    # why: bool is an int subclass, so `True` must not pass as a concurrency.
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"reviewer concurrency must be a positive integer, got {value!r}")
    return value


def bind_reviewer_concurrency(ensemble_fn: Callable[..., Any], concurrency: int) -> Callable[..., Any]:
    if concurrency <= 1:
        return ensemble_fn
    return functools.partial(ensemble_fn, concurrency=concurrency)


def shared_prompt_prefix(template_text: str, request: ReviewRequest, contract_prefix: str) -> str:
    values = _placeholder_values(request)
    body = _PLACEHOLDER.sub(lambda match: values[match.group(1)], template_text)
    return f"{body.rstrip()}\n\n{_missing_inputs(template_text, request)}{contract_prefix}"


def reviewer_prompt_suffix(report_rel: str) -> str:
    return f"Write your full review report with your file-write tool to `{report_rel}`."


def dispatch_reviewers_concurrent(
    indices: Sequence[int],
    runner: Callable[[int], Any],
    *,
    concurrency: int,
) -> list[Any]:
    ordered = sorted(indices)
    if concurrency <= 1:
        return [runner(index) for index in ordered]
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        return list(pool.map(runner, ordered))
