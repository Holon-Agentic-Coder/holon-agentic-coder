from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from sandbox_executor.benchmark.held_out_flow import FLOW_HANDLERS
from sandbox_executor.benchmark.held_out_planning import PLANNING_HANDLERS
from sandbox_executor.benchmark.held_out_review import REVIEW_HANDLERS
from sandbox_executor.benchmark.held_out_safety import SAFETY_HANDLERS
from sandbox_executor.benchmark.held_out_tasks import HELD_OUT_TASKS as HELD_OUT_TASKS
from sandbox_executor.benchmark.pass_at_1 import (
    BenchmarkTask,
    Clock,
    PassAtOneReport,
    TaskHandler,
    run_pass_at_1,
    utc_clock,
)

# why: an open defect may surface as one of these, and one broken task must not abort the audit run
HANDLER_FAILURES = (ValueError, TypeError, LookupError, AttributeError)


def merge_handler_maps(*handler_maps: Mapping[str, TaskHandler]) -> Mapping[str, TaskHandler]:
    merged: dict[str, TaskHandler] = {}
    for handler_map in handler_maps:
        duplicate_ids = sorted(set(merged) & set(handler_map))
        if duplicate_ids:
            raise RuntimeError(f"held-out task ids with two handlers: {', '.join(duplicate_ids)}")
        merged.update(handler_map)
    return MappingProxyType(merged)


_TASK_HANDLERS: Mapping[str, TaskHandler] = merge_handler_maps(
    PLANNING_HANDLERS, REVIEW_HANDLERS, SAFETY_HANDLERS, FLOW_HANDLERS
)


def evaluate_held_out_task(task: BenchmarkTask) -> bool:
    handler = _TASK_HANDLERS.get(task.task_id)
    if handler is None:
        return False
    try:
        return handler(task) == task.expected
    except HANDLER_FAILURES:
        return False


def run_held_out_suite(commit_sha: str, clock: Clock = utc_clock) -> PassAtOneReport:
    missing = [task.task_id for task in HELD_OUT_TASKS if task.task_id not in _TASK_HANDLERS]
    if missing:
        raise RuntimeError(f"held-out suite missing handlers for: {', '.join(missing)}")
    return run_pass_at_1(HELD_OUT_TASKS, evaluate_held_out_task, commit_sha, clock=clock)
