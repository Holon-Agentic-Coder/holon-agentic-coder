from __future__ import annotations

from typing import Any as _Any

from sandbox_executor import workspace_mount as _workspace_mount
from sandbox_executor.flow.review import loop_state as _loop_state
from sandbox_executor.flow.review.acceptance_check import (
    evaluate_exit_with_acceptance as _evaluate_exit_with_acceptance,
)
from sandbox_executor.flow.review.ci_unchanged_guard import _evaluate_iteration_exit
from sandbox_executor.flow.review.loop_runtime import _LoopRuntime


def _in_role_container() -> bool:
    return bool(_workspace_mount.workspace_mounted())


def _evaluate_loop_exit(
    rt: _LoopRuntime, state: _loop_state._ReviewLoopState, iteration_breached: bool, iteration_timer: _Any
) -> _loop_state._IterationExit:
    if _in_role_container():
        return _evaluate_iteration_exit(rt, state, iteration_breached, iteration_timer)
    return _evaluate_exit_with_acceptance(rt, state, iteration_breached, iteration_timer)
