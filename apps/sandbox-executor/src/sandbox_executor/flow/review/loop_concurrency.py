from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sandbox_executor.review_ensemble_parallel import bind_reviewer_concurrency


def _bound_iteration_ensemble(
    requested: Callable[..., list[Any]] | None,
    fallback: Callable[..., list[Any]],
    concurrency: int,
) -> Callable[..., list[Any]]:
    return bind_reviewer_concurrency(requested or fallback, concurrency)
