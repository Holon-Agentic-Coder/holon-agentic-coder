from __future__ import annotations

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


def dispatch_reviewers_concurrent[Result](
    indices: Sequence[int],
    runner: Callable[[int], Result],
    *,
    concurrency: int,
) -> list[Result]:
    limit = validate_reviewer_concurrency(concurrency)
    ordered = sorted(indices)
    if not ordered:
        return []
    if limit == 1:
        return [runner(index) for index in ordered]
    with ThreadPoolExecutor(max_workers=min(limit, len(ordered))) as pool:
        futures = [pool.submit(runner, index) for index in ordered]
        return [future.result() for future in futures]
