from __future__ import annotations

import os
import uuid
from collections.abc import Mapping
from typing import Any

from sandbox_executor.calibration_outcome import latest_summary_row
from sandbox_executor.calibration_rows import is_execution_row
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.background_suite_process import (
    _read_record,
    _remove_record,
    _write_record,
    suite_record_path,
)
from sandbox_executor.flow.review.background_verdict import (
    _RERUN_CATEGORY,
    _RERUN_FAILED,
    _RERUN_PASSED,
    _RERUN_STARTED,
    _ROW_FAILED,
    _measurement_id,
    _row_class,
)
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.ledger.rows import ActionRecord, try_append_ledger_line
from sandbox_executor.ref_names import execution_id_of

_EXECUTIONS_LEDGER_REL = ("holon-knowledge", "ledger", "executions.jsonl")
_RUN_STATE_FILE = "holon-background-run-state.json"
_UNREADABLE_RECORD = "<unreadable>"
_STATE_STARTED = "started"
_STATE_RERUN_INTERRUPTED = "rerun_interrupted"
_BACKGROUND_ACTION_CATEGORY = "test"
_BACKGROUND_ACTION_ORIGIN = "pr_review"
_SUITE_STARTED = "background_suite_started"
_BACKGROUND_ACTIONS = frozenset({_SUITE_STARTED, _RERUN_STARTED, _RERUN_PASSED, _RERUN_FAILED})
_READABLE_CATEGORIES = frozenset({_BACKGROUND_ACTION_CATEGORY, _RERUN_CATEGORY})
_BACKGROUND_MARKER = "background"


def _run_state_path(repo_dir: str) -> str:
    suite_record = suite_record_path(repo_dir)
    return os.path.join(os.path.dirname(suite_record), _RUN_STATE_FILE) if suite_record else ""


def _read_run_state(repo_dir: str) -> dict[str, str] | None:
    path = _run_state_path(repo_dir)
    if not path or not os.path.lexists(path):
        return None
    raw = _read_record(path)
    if raw is None:
        return {"commit": _UNREADABLE_RECORD, "state": _STATE_STARTED}
    commit = raw.get("commit")
    state = raw.get("state")
    if not isinstance(commit, str) or not commit.strip() or not isinstance(state, str) or not state.strip():
        return {"commit": _UNREADABLE_RECORD, "state": _STATE_STARTED}
    return {"commit": commit.strip(), "state": state.strip()}


def _write_run_state(repo_dir: str, commit: str, state: str) -> bool:
    path = _run_state_path(repo_dir)
    return bool(path) and _write_record(path, {"commit": commit, "state": state})


def _clear_run_state(repo_dir: str) -> None:
    path = _run_state_path(repo_dir)
    if path:
        _remove_record(path)


def _left_behind_commit(record_path: str) -> str:
    if not record_path or not os.path.lexists(record_path):
        return ""
    raw = _read_record(record_path)
    if raw is None:
        return _UNREADABLE_RECORD
    commit = raw.get("commit")
    return commit.strip() if isinstance(commit, str) and commit.strip() else _UNREADABLE_RECORD


def _blocked_guidance(commit: str, detail: str = "") -> str:
    sha = commit[:7] if commit else "this commit"
    prefix = f"{detail}; " if detail else ""
    return (
        f"{prefix}the background test measurement of {sha} already started without a recorded complete pass; "
        "commit a new code state to run a fresh measurement"
    )


def _executions_ledger_path(context: FlowContext) -> str:
    return os.path.join(context.target_worktree, *_EXECUTIONS_LEDGER_REL)


def _append_background_action(
    context: FlowContext,
    action: str,
    commit: str,
    outcome: str,
    extra: Mapping[str, Any] | None = None,
) -> bool:
    execution_id = execution_id_of(context.execution_branch or "")
    if not execution_id:
        return False
    row: dict[str, Any] = {
        "entry_type": "action",
        "action_id": f"ACT-BGRR-{uuid.uuid4().hex[:12]}",
        "execution_id": execution_id,
        "category": _BACKGROUND_ACTION_CATEGORY,
        "action": action,
        "target": commit,
        "outcome": outcome,
        "action_origin": _BACKGROUND_ACTION_ORIGIN,
        "head_sha": commit,
        "created_at": utc_now_z(),
        **(dict(extra) if extra else {}),
    }
    ActionRecord.from_dict(row).validate()
    return try_append_ledger_line(
        _executions_ledger_path(context),
        row,
        label="Stage 4 background test measurement",
        log_fn=context.log,
    )


def _worktree_background_events(context: FlowContext, commit: str) -> list[dict[str, Any]]:
    execution_id = execution_id_of(context.execution_branch or "")
    if not execution_id:
        return []
    return [
        row
        for row in read_merged_rows(_executions_ledger_path(context))
        if row.get("entry_type") == "action"
        and row.get("category") in _READABLE_CATEGORIES
        and row.get("action") in _BACKGROUND_ACTIONS
        and str(row.get("execution_id") or "") == execution_id
        and row.get("head_sha") == commit
    ]


def _latest_failed_background_row(context: FlowContext, commit: str) -> dict[str, Any] | None:
    execution_id = execution_id_of(context.execution_branch or "")
    if not execution_id:
        return None
    rows = [
        row
        for row in read_merged_rows(_executions_ledger_path(context))
        if row.get("entry_type", "summary") == "summary"
        and str(row.get("execution_id") or "") == execution_id
        and is_execution_row(row, execution_id)
        and row.get("test_measurement") == _BACKGROUND_MARKER
        and row.get("head_sha") == commit
        and _row_class(row) == _ROW_FAILED
        and _measurement_id(row)
    ]
    return latest_summary_row(rows)


def _record_suite_started(context: FlowContext, repo_dir: str, commit: str) -> bool:
    state_ok = _write_run_state(repo_dir, commit, _STATE_STARTED)
    ledger_ok = _append_background_action(context, _SUITE_STARTED, commit, "blocked")
    return state_ok and ledger_ok


def _record_rerun_started(context: FlowContext, commit: str, rerun_id: str, failing_ids: tuple[str, ...]) -> bool:
    failed_row = _latest_failed_background_row(context, commit)
    if failed_row is None:
        return False
    extra = {
        "rerun_of": failed_row["test_measurement_id"],
        "rerun_id": rerun_id,
        "rerun_test_ids": list(failing_ids),
    }
    return _append_background_action(context, _RERUN_STARTED, commit, "blocked", extra)


def _record_rerun_finished(context: FlowContext, commit: str, rerun_id: str, detail: Mapping[str, Any]) -> bool:
    failed_row = _latest_failed_background_row(context, commit)
    if failed_row is None:
        return False
    not_passed = list(detail.get("not_passed") or ())
    extra = {
        "rerun_of": failed_row["test_measurement_id"],
        "rerun_id": rerun_id,
        "rerun_test_ids": list(detail.get("failing_ids") or ()),
        "rerun_not_passed_ids": not_passed,
        "rerun_outcome": str(detail.get("outcome") or "unknown"),
    }
    action = _RERUN_FAILED if not_passed else _RERUN_PASSED
    outcome = "failure" if not_passed else "success"
    return _append_background_action(context, action, commit, outcome, extra)


def _record_legacy_rerun_interrupted(context: FlowContext, repo_dir: str, commit: str) -> None:
    _write_run_state(repo_dir, commit, _STATE_RERUN_INTERRUPTED)
    failed_row = _latest_failed_background_row(context, commit)
    if failed_row is None:
        return
    failing_ids = list(failed_row.get("test_failing_ids") or ())
    extra = {
        "rerun_of": failed_row["test_measurement_id"],
        "rerun_id": f"legacy-{uuid.uuid4().hex[:8]}",
        "rerun_test_ids": failing_ids,
        "rerun_not_passed_ids": failing_ids,
        "rerun_outcome": "interrupted",
    }
    _append_background_action(context, _RERUN_FAILED, commit, "failure", extra)


def _record_legacy_suite_interrupted(context: FlowContext, repo_dir: str, commit: str) -> None:
    _write_run_state(repo_dir, commit, _STATE_STARTED)
    if not any(event.get("action") == _SUITE_STARTED for event in _worktree_background_events(context, commit)):
        _append_background_action(context, _SUITE_STARTED, commit, "blocked")
