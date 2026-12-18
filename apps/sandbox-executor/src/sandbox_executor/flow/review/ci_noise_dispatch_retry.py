from __future__ import annotations

import logging
from collections.abc import Callable

from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs

logger = logging.getLogger(__name__)

_DISPATCH_RETRY_ATTEMPTS = 2
_DISPATCH_RETRY_BACKOFF_SECONDS = (5.0, 15.0)


def _dispatch_with_retries(
    dispatch: Callable[[CiInspectionInputs, str, bool], bool],
    inputs: CiInspectionInputs,
    run_id: str,
    whole_run: bool,
) -> bool:
    total_attempts = 1 + _DISPATCH_RETRY_ATTEMPTS
    for attempt in range(1, total_attempts):
        if dispatch(inputs, run_id, whole_run):
            return True
        backoff = _DISPATCH_RETRY_BACKOFF_SECONDS[min(attempt, len(_DISPATCH_RETRY_BACKOFF_SECONDS)) - 1]
        logger.warning(
            "CI noise rerun dispatch for run %s refused (attempt %d of %d); retrying in %gs",
            run_id,
            attempt,
            total_attempts,
            backoff,
        )
        inputs.sleep(backoff)
    if dispatch(inputs, run_id, whole_run):
        return True
    logger.warning(
        "CI noise rerun dispatch for run %s refused (attempt %d of %d); giving up",
        run_id,
        total_attempts,
        total_attempts,
    )
    return False
