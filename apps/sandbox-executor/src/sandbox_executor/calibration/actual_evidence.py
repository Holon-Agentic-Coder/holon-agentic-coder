from __future__ import annotations

import contextlib
import math
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.calibration.branches import extract_branch_components
from sandbox_executor.calibration.predicted import PredictedMetrics
from sandbox_executor.calibration.refs import read_git_file
from sandbox_executor.calibration_diff import execution_patch_numstat, parse_patch_numstat
from sandbox_executor.calibration_ev import is_matching_record, parse_summary_records
from sandbox_executor.calibration_evaluated_sha import LEDGER_EXECUTIONS_REL
from sandbox_executor.calibration_outcome import latest_summary_row
from sandbox_executor.calibration_rows import is_execution_row
from sandbox_executor.ledger import read_merged_text, with_ref_fragments


@dataclass(frozen=True)
class ExecutionEvidence:
    execution_id: str
    plan_branch: str
    predicted: PredictedMetrics
    target_worktree: str
    records: list[dict[str, Any]]
    best_record: dict[str, Any] | None
    numstat_stdout: str
    patch_meta: dict[str, Any]
    duration_seconds: float | None
    tokens: int | None
    tool_call_failures: int | None


_DIRECT_TOKEN_KEYS = ("input_tokens", "output_tokens")
_USAGE_TOKEN_KEYS = (*_DIRECT_TOKEN_KEYS, "cache_read_input_tokens", "cache_creation_input_tokens")
# why: Stage 3 summary rows record elapsed_seconds, while duration survives only on rows written before that
_DURATION_KEYS = ("elapsed_seconds", "duration")


def _non_negative_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) and number >= 0.0 else None


def _non_negative_count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _summed_counts(counts: Iterable[int | None]) -> int | None:
    measured = [count for count in counts if count is not None]
    # why: None means unmeasured, so token economics never average in a fabricated 0
    return sum(measured) if measured else None


def _usage_token_count(usage: Any, keys: tuple[str, ...]) -> int | None:
    if not isinstance(usage, dict):
        return None
    return _summed_counts(_non_negative_count(usage.get(key)) for key in keys)


def _row_token_count(row: dict[str, Any]) -> int | None:
    candidates = (
        _non_negative_count(row.get("tokens")),
        _usage_token_count(row, _DIRECT_TOKEN_KEYS),
        _usage_token_count(row.get("usage"), _USAGE_TOKEN_KEYS),
    )
    return next((count for count in candidates if count is not None), None)


def measured_tokens(rows: list[dict[str, Any]]) -> int | None:
    return _summed_counts(_row_token_count(row) for row in rows)


def measured_tool_call_failures(rows: list[dict[str, Any]]) -> int | None:
    return _summed_counts(_non_negative_count(row.get("tool_call_failures")) for row in rows)


def _created_at(row: dict[str, Any]) -> datetime | None:
    raw = str(row.get("created_at", "") or "").strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        instant = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return instant if instant.tzinfo is not None else instant.replace(tzinfo=UTC)


def _created_at_span_seconds(rows: list[dict[str, Any]]) -> float | None:
    instants = {instant for row in rows if (instant := _created_at(row)) is not None}
    if len(instants) < 2:
        return None
    return (max(instants) - min(instants)).total_seconds()


def measured_duration_seconds(best_record: dict[str, Any] | None, execution_rows: list[dict[str, Any]]) -> float | None:
    record = best_record or {}
    recorded = (_non_negative_number(record.get(key)) for key in _DURATION_KEYS)
    explicit = next((seconds for seconds in recorded if seconds is not None), None)
    return explicit if explicit is not None else _created_at_span_seconds(execution_rows)


def _summary_records(
    execution_id: str, plan_branch: str, target_ref: str, target_worktree: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    canonical_content = read_git_file(target_ref, LEDGER_EXECUTIONS_REL, target_worktree)
    jsonl_content = with_ref_fragments(canonical_content, target_worktree, target_ref, "executions.jsonl")
    records = parse_summary_records(jsonl_content) if jsonl_content else []
    matching = [r for r in records if is_matching_record(r, execution_id, plan_branch)]
    if not matching and (disk_content := read_merged_text(os.path.join(target_worktree, LEDGER_EXECUTIONS_REL))):
        with contextlib.suppress(Exception):
            disk_records = parse_summary_records(disk_content)
            disk_matching = [r for r in disk_records if is_matching_record(r, execution_id, plan_branch)]
            if disk_matching:
                records = disk_records
                matching = disk_matching
    return records, matching


def _patch_numstat(
    plan_branch: str, execution_branch: str, target_ref: str, target_worktree: str
) -> tuple[str, dict[str, Any]]:
    intent_branch = extract_branch_components(plan_branch)["intent_branch"] if plan_branch else ""
    res, patch_meta = execution_patch_numstat(plan_branch, execution_branch, target_ref, target_worktree, intent_branch)
    return res.stdout, patch_meta


def gather_execution_evidence(
    execution_id: str,
    plan_branch: str,
    predicted: PredictedMetrics,
    execution_branch: str = "",
    target_worktree: str = ".",
) -> ExecutionEvidence:
    target_ref = execution_branch if execution_branch else "HEAD"
    records, matching = _summary_records(execution_id, plan_branch, target_ref, target_worktree)
    # why: Stage 4 and Stage 5 rows describe later stages, so only the Stage 3 row sets exit_code and p_success
    execution_rows = [r for r in matching if is_execution_row(r, execution_id)]
    best_record = latest_summary_row(execution_rows)
    numstat_stdout, patch_meta = _patch_numstat(plan_branch, execution_branch, target_ref, target_worktree)
    return ExecutionEvidence(
        execution_id=execution_id,
        plan_branch=plan_branch,
        predicted=predicted,
        target_worktree=target_worktree,
        records=records,
        best_record=best_record,
        numstat_stdout=numstat_stdout,
        patch_meta=patch_meta,
        duration_seconds=measured_duration_seconds(best_record, execution_rows),
        tokens=measured_tokens(execution_rows),
        tool_call_failures=measured_tool_call_failures(execution_rows),
    )


def parse_numstat(text: str) -> tuple[list[str], int, int, int]:
    return parse_patch_numstat(text)


def parse_shortstat(text: str) -> tuple[int, int, int]:
    fc_m = re.search(r"(\d+)\s+file", text)
    ins_m = re.search(r"(\d+)\s+insertion", text)
    del_m = re.search(r"(\d+)\s+deletion", text)
    return (
        int(fc_m.group(1)) if fc_m else 0,
        int(ins_m.group(1)) if ins_m else 0,
        int(del_m.group(1)) if del_m else 0,
    )
