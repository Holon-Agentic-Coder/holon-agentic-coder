from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from sandbox_executor.calibration.branches import extract_branch_components
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.ledger.fragments import iter_fragment_files

_RECOVERY_ORIGINS = frozenset({"pr_review", "ci_fix", "recovery"})
_EXECUTION_MATCH_KEYS = ("parent_action_id", "action_id", "execution_branch")


def recorded_verdicts(ledger_path: str, execution_branch: str) -> list[str]:
    wanted = {"event_type": "reconciliation", "parent_action_id": execution_branch}
    return [str(row.get("verdict")) for row in read_merged_rows(ledger_path) if wanted.items() <= row.items()]


def _row_matches_execution(row: Mapping[str, Any], execution_branch: str, execution_id: str) -> bool:
    if any(row.get(key) == execution_branch for key in _EXECUTION_MATCH_KEYS):
        return True
    return bool(execution_id) and row.get("execution_id") == execution_id


def _is_failure_or_recovery_row(row: Mapping[str, Any]) -> bool:
    if row.get("outcome") == "failure" or row.get("verdict") == "failure":
        return True
    if row.get("action_origin") in _RECOVERY_ORIGINS:
        return True
    error_context = row.get("error_context")
    return bool(error_context.strip()) if isinstance(error_context, str) else bool(error_context)


def _has_failure_or_recovery_rows(ledger_path: str, execution_branch: str) -> bool:
    if not execution_branch:
        return False
    if not os.path.exists(ledger_path) and not iter_fragment_files(ledger_path):
        return False
    execution_id = extract_branch_components(execution_branch).get("execution_id", "")
    for row in read_merged_rows(ledger_path):
        if _row_matches_execution(row, execution_branch, execution_id) and _is_failure_or_recovery_row(row):
            return True
    return False
