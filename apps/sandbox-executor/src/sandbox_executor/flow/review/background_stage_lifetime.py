from __future__ import annotations

import functools
from collections.abc import Callable
from typing import Any

from sandbox_executor.calibration_outcome import latest_summary_row
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.background_code_state import git_head, same_code_state
from sandbox_executor.flow.review.background_measurement_record import (
    BACKGROUND,
    BACKGROUND_PENDING,
    _record_rerun_finished,
    _record_rerun_started,
    background_suite_deferred,
    record_background_result,
    reusable_row,
    worktree_execution_rows,
)
from sandbox_executor.flow.review.background_rerun_checkout import _rerun_record_path
from sandbox_executor.flow.review.background_suite_process import stop_left_behind, suite_record_path
from sandbox_executor.flow.review.background_test_measurement import BackgroundSuite, BackgroundTestMeasurement
from sandbox_executor.flow.review.background_verdict import _has_rate

STAGE_MEASUREMENT_ATTR = "_background_test_measurement"
FLAKY_TEST_IDS = "flaky_test_ids"


def stage_measurement(context: object) -> BackgroundTestMeasurement | None:
    attached = getattr(context, STAGE_MEASUREMENT_ATTR, None)
    return attached if isinstance(attached, BackgroundTestMeasurement) else None


def full_run_required(
    context: FlowContext, background: BackgroundTestMeasurement | None, head: str, measured: bool
) -> bool:
    if background is not None and background.measures(head):
        return True
    # why: green CI is no local run of the deferred suite, so a targeted review gates on one full run before approval.
    return context.targeted_review_tests and not measured and background_suite_deferred(context)


def deferred_commit(context: FlowContext) -> str:
    if not context.background_measurement_active():
        return ""
    stage_3 = context.stage_results.get("execute")
    payload = (stage_3.payload if stage_3 else None) or {}
    commit = str(payload.get("head_sha") or "").strip()
    if not commit or _has_rate(payload.get("test_pass_rate")):
        return ""
    latest_row = latest_summary_row(worktree_execution_rows(context)) or {}
    marker = latest_row.get("test_measurement")
    # why: once a result is recorded its row is the latest one, and a resume must still reuse it, not re-measure.
    awaiting = marker == BACKGROUND_PENDING or (marker == BACKGROUND and latest_row.get("head_sha") == commit)
    return commit if awaiting else ""


def _attached_for_head(
    context: FlowContext, attached: BackgroundTestMeasurement, head: str
) -> BackgroundTestMeasurement | None:
    if attached.measures(head):
        return attached
    context.log(f"[Review Loop] Stopping the background test measurement of the superseded {attached.commit[:7]}.")
    setattr(context, STAGE_MEASUREMENT_ATTR, None)
    attached.close()
    return None


def _started(context: FlowContext, commit: str, repo_dir: str, suite: BackgroundSuite) -> BackgroundTestMeasurement:
    measurement = BackgroundTestMeasurement(
        commit, suite, repo_dir, functools.partial(record_background_result, context)
    )
    measurement.on_rerun_start = functools.partial(_record_rerun_started, context, commit)
    measurement.on_rerun_end = functools.partial(_record_rerun_finished, context, commit)
    setattr(context, STAGE_MEASUREMENT_ATTR, measurement)
    for record_path in (suite_record_path(repo_dir), _rerun_record_path(repo_dir)):
        if stop_left_behind(repo_dir, record_path, suite.read_start_time, suite.kill_group):
            context.log("[Review Loop] Cleared a background test suite left behind by an earlier flow process.")
    if (recorded := reusable_row(context, commit)) is not None:
        context.log(f"[Review Loop] Reusing the recorded background test measurement of {commit[:7]}.")
        measurement.adopt(suite.recorded(recorded.row), recorded.flaky_ids, recorded.rerun_failed_ids)
    else:
        context.log(f"[Review Loop] Starting the background test measurement of {commit[:7]}.")
        measurement.start()
    return measurement


def ensure_stage_measurement(
    context: FlowContext, repo_dir: str, suite_factory: Callable[[], BackgroundSuite]
) -> BackgroundTestMeasurement | None:
    commit = deferred_commit(context)
    if not commit:
        return None
    head = git_head(repo_dir)
    if (attached := stage_measurement(context)) is not None:
        return _attached_for_head(context, attached, head)
    if not same_code_state(repo_dir, commit, head):
        context.log(f"[Review Loop] Not measuring {commit[:7]} in the background: the head has a new code state.")
        return None
    return _started(context, commit, repo_dir, suite_factory())


def flaky_test_ids(context: object, repo_dir: str) -> tuple[str, ...]:
    measurement = stage_measurement(context)
    return measurement.flaky_ids_for(git_head(repo_dir)) if measurement is not None else ()


def flaky_record(consensus_data: dict[str, Any]) -> dict[str, Any]:
    return {FLAKY_TEST_IDS: consensus_data[FLAKY_TEST_IDS]} if consensus_data.get(FLAKY_TEST_IDS) else {}


def close_stage_measurement(context: object) -> None:
    measurement = stage_measurement(context)
    if measurement is None:
        return
    setattr(context, STAGE_MEASUREMENT_ATTR, None)
    try:
        measurement.finished_result()
    finally:
        measurement.close()
