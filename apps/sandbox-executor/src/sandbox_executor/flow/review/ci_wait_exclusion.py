from __future__ import annotations

import contextlib
from collections.abc import Callable, Generator

from sandbox_executor.budgets import StageTimer


@contextlib.contextmanager
def _excluded_iteration_ci_wait(iteration_timer: StageTimer | None, clock: Callable[[], float]) -> Generator[float]:
    start = clock()
    if iteration_timer is None:
        yield start
        return
    with iteration_timer.marking_running_outside_budget_wait():
        yield start
        # why: the CI wait has its own budget, so it is not charged to the iteration
        iteration_timer.credit(max(0.0, clock() - start))
