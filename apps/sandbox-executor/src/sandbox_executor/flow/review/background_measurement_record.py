from __future__ import annotations

import os
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sandbox_executor.calibration_outcome import latest_summary_row
from sandbox_executor.calibration_rows import is_execution_row
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.background_code_state import git_head, same_code_state
from sandbox_executor.flow.review.background_verdict import (
    _FAILED_RERUN,
    _FAILED_RERUN_IDS,
    _FAILED_RERUN_OF,
    _PASSED_WITH_FLAKY,
    _RERUN_CATEGORY,
    _RERUN_FAILED,
    _RERUN_PASSED,
    _RERUN_STARTED,
    _ROW_FAILED,
    _ROW_PASSED,
    _commit_verdict,
    _completed_failure,
    _failed_rerun_ids,
    _flaky_link,
    _may_rerun,
    _measured,
    _measurement_id,
    _passed,
    _result_facts,
    _row_class,
    _row_facts,
    _same_run,
)
from sandbox_executor.flow.telemetry import record_step_timing
from sandbox_executor.flow.test_evidence import TEST_MEASUREMENT_KEYS
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.ledger.rows import try_append_ledger_line
from sandbox_executor.ref_names import execution_id_of

BACKGROUND = "background"
BACKGROUND_PENDING = "background_pending"
PASSED_WITH_FLAKY = _PASSED_WITH_FLAKY
STEP_NAME = "background_test_measurement"
_EXECUTIONS_LEDGER_REL = ("holon-knowledge", "ledger", "executions.jsonl")
_STAGE_3_SOURCE = "stage_3"
_FULL_MODE = "full"
_SECONDS_DECIMALS = 3
_LINK_KEYS = (
    "test_measurement_id",
    "test_failing_ids",
    "test_outcome",
    "flaky_test_ids",
    "flaky_of",
    _FAILED_RERUN_IDS,
    _FAILED_RERUN_OF,
)


@dataclass(frozen=True)
class BackgroundResult:
    commit: str
    measurement: Any
    suite_seconds: float
    waited_seconds: float
    consulted: bool = False
    failing_ids: tuple[str, ...] = ()
    flaky_ids: tuple[str, ...] = ()
    rerun_failed_ids: tuple[str, ...] = ()

    @property
    def saved_seconds(self) -> float:
        return max(0.0, self.suite_seconds - self.waited_seconds) if self.consulted else 0.0

    @property
    def blocks(self) -> bool:
        return not _measured(_result_facts(self))

    @property
    def passed(self) -> bool:
        return _passed(_result_facts(self))

    @property
    def complete_failure(self) -> bool:
        return _completed_failure(_result_facts(self))

    def outcome(self) -> str:
        if self.blocks:
            return f"not completed: {self.measurement.run_error or 'no pass rate'}"
        if self.rerun_failed_ids:
            return f"failed again on the re-run of {', '.join(self.rerun_failed_ids)}"
        if self.flaky_ids:
            return f"passed with flaky tests {', '.join(self.flaky_ids)}"
        return "passed" if self.passed else "failed"


def measurement_output(measurement: Any) -> str:
    full_output = getattr(measurement, "full_output", "")
    return full_output or measurement.output_excerpt or ""


def worktree_execution_rows(context: FlowContext) -> list[dict[str, Any]]:
    execution_id = execution_id_of(context.execution_branch or "")
    if not execution_id:
        return []
    return [
        row
        for row in read_merged_rows(os.path.join(context.target_worktree, *_EXECUTIONS_LEDGER_REL))
        if row.get("entry_type", "summary") == "summary"
        and str(row.get("execution_id") or "") == execution_id
        and is_execution_row(row, execution_id)
    ]


def recorded_background_rows(context: FlowContext, commit: str) -> list[dict[str, Any]]:
    return [
        row
        for row in worktree_execution_rows(context)
        if row.get("test_measurement") == BACKGROUND and row.get("head_sha") == commit
    ]


def is_passing_row(row: dict[str, Any]) -> bool:
    row_class = _row_class(row)
    return row_class == _ROW_PASSED


def is_complete_failed_row(row: dict[str, Any]) -> bool:
    facts = _row_facts(row)
    return bool(_measurement_id(row)) and _may_rerun(facts)


def is_linked_flaky_row(rows: list[dict[str, Any]], row: dict[str, Any]) -> bool:
    failed_rows = [candidate for candidate in rows if _flaky_link(candidate, row)]
    return any(_passed(_row_facts(failed_row, (*rows, row))) for failed_row in failed_rows)


@dataclass(frozen=True)
class ReusableRow:
    row: dict[str, Any]
    flaky_ids: tuple[str, ...] = ()
    rerun_failed_ids: tuple[str, ...] = ()


def _worktree_rerun_events(context: FlowContext, commit: str) -> list[dict[str, Any]]:
    execution_id = execution_id_of(context.execution_branch or "")
    if not execution_id:
        return []
    ledger = os.path.join(context.target_worktree, *_EXECUTIONS_LEDGER_REL)
    return [
        row
        for row in read_merged_rows(ledger)
        if row.get("entry_type") == "action"
        and row.get("category") == _RERUN_CATEGORY
        and str(row.get("execution_id") or "") == execution_id
        and row.get("head_sha") == commit
    ]


def reusable_row(context: FlowContext, commit: str) -> ReusableRow | None:
    rows = recorded_background_rows(context, commit)
    decision = _commit_verdict(rows, _worktree_rerun_events(context, commit))
    return ReusableRow(dict(decision.row), decision.flaky_ids, decision.rerun_failed_ids) if decision else None


def background_suite_deferred(context: FlowContext) -> bool:
    rows = worktree_execution_rows(context)
    latest_row = latest_summary_row(rows) or {}
    marker = latest_row.get("test_measurement")
    if marker != BACKGROUND:
        return marker == BACKGROUND_PENDING
    commit = str(latest_row.get("head_sha") or "")
    commit_rows = [row for row in rows if row.get("test_measurement") == BACKGROUND and row.get("head_sha") == commit]
    decision = _commit_verdict(commit_rows, _worktree_rerun_events(context, commit))
    return decision is None or not decision.passed


def _measured_test_fields(measurement: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "test_pass_rate": measurement.rate,
        "tests_passed": measurement.passed,
        "tests_failed": measurement.failed,
        "tests_errored": measurement.errored,
        "test_exit_code": measurement.exit_code,
        "test_source": _STAGE_3_SOURCE,
        "test_mode": _FULL_MODE,
    }
    if measurement.seconds is not None:
        fields["test_seconds"] = round(measurement.seconds, _SECONDS_DECIMALS)
    return fields


def _ledger_revision(row: dict[str, Any]) -> int:
    try:
        return int(row.get("ledger_revision") or 1)
    except (TypeError, ValueError):
        return 1


def _failure_fields(result: BackgroundResult) -> dict[str, Any]:
    if not result.complete_failure:
        return {}
    return {"test_measurement_id": uuid.uuid4().hex, "test_failing_ids": list(result.failing_ids)}


def background_summary_row(prior_row: dict[str, Any], result: BackgroundResult, now: str) -> dict[str, Any]:
    kept = {key: value for key, value in prior_row.items() if key not in (*TEST_MEASUREMENT_KEYS, *_LINK_KEYS)}
    return {
        **kept,
        "created_at": now,
        "ledger_revision": _ledger_revision(prior_row) + 1,
        "head_sha": result.commit,
        **_measured_test_fields(result.measurement),
        "test_measurement": BACKGROUND,
        "test_waited_seconds": round(result.waited_seconds, _SECONDS_DECIMALS),
        "test_saved_seconds": round(result.saved_seconds, _SECONDS_DECIMALS),
        **_failure_fields(result),
    }


def _linked_row(failed_row: dict[str, Any], result: BackgroundResult, now: str, link: dict[str, Any]) -> dict[str, Any]:
    kept = {key: value for key, value in failed_row.items() if key not in (*TEST_MEASUREMENT_KEYS, *_LINK_KEYS)}
    revision = _ledger_revision(failed_row) + 1
    return {**kept, "created_at": now, "ledger_revision": revision, **_measured_test_fields(result.measurement), **link}


def flaky_summary_row(failed_row: dict[str, Any], result: BackgroundResult, now: str) -> dict[str, Any]:
    link = {"flaky_test_ids": list(result.flaky_ids), "flaky_of": failed_row["test_measurement_id"]}
    return _linked_row(failed_row, result, now, {"test_outcome": PASSED_WITH_FLAKY, **link})


def _failed_rerun_row(failed_row: dict[str, Any], result: BackgroundResult, now: str) -> dict[str, Any]:
    # why: the row keeps the failed counts and no ids of its own, so a reader that ignores the link sees a failure.
    link = {_FAILED_RERUN_IDS: list(result.rerun_failed_ids), _FAILED_RERUN_OF: failed_row["test_measurement_id"]}
    return _linked_row(failed_row, result, now, {"test_outcome": _FAILED_RERUN, **link})


def _already_recorded(context: FlowContext, result: BackgroundResult) -> bool:
    facts = _result_facts(result)
    # why: a row whose fields disagree is no measurement, so a coherent re-measurement must still be written.
    return any(_same_run(row, facts) for row in recorded_background_rows(context, result.commit))


def _report_timings(context: FlowContext, result: BackgroundResult) -> None:
    context.log(
        f"[Review Loop] Background test measurement of {result.commit[:7]}: {result.outcome()} in "
        f"{result.suite_seconds:.1f}s; review waited {result.waited_seconds:.1f}s; saved {result.saved_seconds:.1f}s."
    )
    metadata = {
        "commit": result.commit,
        "waited_seconds": round(result.waited_seconds, _SECONDS_DECIMALS),
        "saved_seconds": round(result.saved_seconds, _SECONDS_DECIMALS),
        "outcome": result.outcome(),
    }
    record_step_timing(context, STEP_NAME, result.suite_seconds, stage="review", metadata=metadata)


def _superseded(context: FlowContext, result: BackgroundResult) -> bool:
    return not same_code_state(context.target_worktree, result.commit, git_head(context.target_worktree))


def _append_execution_row(context: FlowContext, row: dict[str, Any]) -> bool:
    return try_append_ledger_line(
        os.path.join(context.target_worktree, *_EXECUTIONS_LEDGER_REL),
        row,
        label="Stage 4 background test measurement",
        log_fn=context.log,
    )


def _append_rerun_event(context: FlowContext, commit: str, action: str, payload: Mapping[str, Any]) -> bool:
    rows = recorded_background_rows(context, commit)
    failed_row = latest_summary_row([row for row in rows if _row_class(row) == _ROW_FAILED and _measurement_id(row)])
    if failed_row is None:
        return False
    base = {
        "entry_type": "action",
        "action_id": f"ACT-BGRR-{uuid.uuid4().hex[:12]}",
        "execution_id": execution_id_of(context.execution_branch or ""),
        "category": _RERUN_CATEGORY,
        "action": action,
        "target": commit,
        "head_sha": commit,
        "rerun_of": failed_row["test_measurement_id"],
        "created_at": utc_now_z(),
    }
    return _append_execution_row(context, {**base, **payload})


def _record_rerun_started(context: FlowContext, commit: str, rerun_id: str, failing_ids: tuple[str, ...]) -> bool:
    payload = {"outcome": "pending", "rerun_id": rerun_id, "rerun_test_ids": list(failing_ids)}
    return _append_rerun_event(context, commit, _RERUN_STARTED, payload)


def _record_rerun_finished(context: FlowContext, commit: str, rerun_id: str, detail: Mapping[str, Any]) -> bool:
    not_passed = list(detail.get("not_passed") or ())
    payload = {
        "outcome": "failure" if not_passed else "success",
        "rerun_id": rerun_id,
        "rerun_test_ids": list(detail.get("failing_ids") or ()),
        "rerun_not_passed_ids": not_passed,
        "rerun_outcome": str(detail.get("outcome") or "unknown"),
    }
    return _append_rerun_event(context, commit, _RERUN_FAILED if not_passed else _RERUN_PASSED, payload)


def _record_rerun_outcome(context: FlowContext, result: BackgroundResult) -> None:
    context.log(f"[Review Loop] Background test measurement of {result.commit[:7]}: {result.outcome()}.")
    rows = recorded_background_rows(context, result.commit)
    failed_row = latest_summary_row([row for row in rows if is_complete_failed_row(row)])
    if failed_row is None or _superseded(context, result):
        return
    # why: one linked row per outcome; a recorded failed re-run is final and is written even next to a flaky pass.
    if result.rerun_failed_ids:
        if _failed_rerun_ids(failed_row, rows):
            return
        _append_execution_row(context, _failed_rerun_row(failed_row, result, utc_now_z()))
        return
    events = _worktree_rerun_events(context, result.commit)
    if _failed_rerun_ids(failed_row, rows, events) or _passed(_row_facts(failed_row, rows, events)):
        return
    _append_execution_row(context, flaky_summary_row(failed_row, result, utc_now_z()))


def record_background_result(context: FlowContext, result: BackgroundResult) -> None:
    if result.flaky_ids or result.rerun_failed_ids:
        _record_rerun_outcome(context, result)
        return
    _report_timings(context, result)
    # why: an unfinished run measured nothing, so the Stage 3 row stays the honest "not yet measured" record.
    if result.blocks or _already_recorded(context, result):
        return
    if _superseded(context, result):
        context.log(f"[Review Loop] No row for the superseded code state of {result.commit[:7]}.")
        return
    prior_row = latest_summary_row(worktree_execution_rows(context))
    if prior_row is None:
        context.log(f"Warning: no execution summary row to record the background test result of {result.commit[:7]}.")
        return
    _append_execution_row(context, background_summary_row(prior_row, result, utc_now_z()))
