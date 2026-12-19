from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def _log_swallowed_review_failure(operation: str, exc: BaseException) -> None:
    logger.warning("%s failed (%s)", operation, type(exc).__name__)
