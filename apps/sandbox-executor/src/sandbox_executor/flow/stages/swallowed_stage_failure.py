from __future__ import annotations

import logging

# why: the frozen import-cycle ratchet pins the ("flow", "entrypoint") edge at 15 sites and flow may not import an
# why: entrypoint, so this module emits the same class-only warning as entrypoint/executor/swallowed_failure.py.
logger = logging.getLogger(__name__)


def _log_swallowed_stage_failure(operation: str, exc: BaseException) -> None:
    logger.warning("%s failed (%s)", operation, type(exc).__name__)
