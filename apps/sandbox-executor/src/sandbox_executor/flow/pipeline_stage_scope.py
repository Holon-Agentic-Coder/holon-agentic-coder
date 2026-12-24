from __future__ import annotations

import contextlib
from collections.abc import Generator

from sandbox_executor.budgets import StageTimer, active_stage_timer
from sandbox_executor.flow.context import FlowStage
from sandbox_executor.github_rate_limit_wait import PRIMARY_QUOTA_WINDOW_SECONDS, rate_limit_wait_bound


def _review_iteration_seconds(timer: StageTimer) -> float:
    return PRIMARY_QUOTA_WINDOW_SECONDS if timer.budget_seconds is None else timer.budget_seconds


@contextlib.contextmanager
def _stage_scope(stage: FlowStage, timer: StageTimer) -> Generator[StageTimer]:
    # why: role containers read HOLON_STAGE_BUDGET_SECONDS from the active stage timer; review times each pass.
    if stage == FlowStage.REVIEW:
        with rate_limit_wait_bound(lambda: _review_iteration_seconds(timer), credit_timer=timer):
            yield timer
        return
    stage_bound = rate_limit_wait_bound(
        lambda: timer.remaining_capped(PRIMARY_QUOTA_WINDOW_SECONDS), credit_timer=timer
    )
    with active_stage_timer(timer), stage_bound:
        yield timer
