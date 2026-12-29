from __future__ import annotations

import logging
from collections.abc import Callable

logger = logging.getLogger("holon.entrypoint.review_loop")


def _check_conflicts_or_leave_to_host(
    check: Callable[[], object], predicted_conflict: type[Exception], result_file: str | None
) -> None:
    try:
        check()
    except predicted_conflict as exc:
        # why: only a host that passes a result file syncs the branch with the target before and after this container
        if not result_file:
            raise
        logger.warning("%s; the review starts and the target sync of the host settles the conflict.", exc)
