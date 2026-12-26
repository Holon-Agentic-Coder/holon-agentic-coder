from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sandbox_executor.calibration_rows import (
    INFRASTRUCTURE_FAILURE_PATTERNS,
    is_infrastructure_failure,
)
from sandbox_executor.provider_limits import limit_scope_in_text

_REPO_ROOT = Path(__file__).resolve().parents[3]
_LEDGER_PATH = _REPO_ROOT / "holon-knowledge" / "ledger" / "executions.jsonl"
_FAILURE_TEXT_FIELDS = ("summary", "error", "failure_reason")

_REAL_STORED_LIMIT_ROWS: dict[str, str] = {
    "REV-1794893314-d27bc56e-claude-agent": "resolver session limit",
    "REV-1794920909-2a89a2c5-claude-agent": "resolver session limit",
    "REV-1795769019-43b1f756-antigravity-agent": "resolver individual quota / 429",
    "REV-1795824504-066684e8-antigravity-agent": "resolver individual quota",
    "REV-1795835847-86528882-antigravity-agent": "resolver third-party quota",
    "REV-1796484159-52b155ad-claude-agent": "resolver org monthly spend limit",
    "REV-1798063756-df81da0e-claude-agent": "GitHub GraphQL API rate limit",
    "REV-1798063848-6a398f82-claude-agent": "GitHub GraphQL API rate limit",
    "REV-1798063894-540df058-claude-agent": "GitHub GraphQL API rate limit",
    "REV-1798064523-93442323-claude-agent": "GitHub GraphQL API rate limit",
}
_DELIVERY_FAILURE_ROWS_MENTIONING_LIMIT_FILES: frozenset[str] = frozenset(
    {
        "REV-1797865692-5e4f43d2-claude-agent",
    }
)


def _pre_change_is_infrastructure_failure(record: dict[str, Any]) -> bool:
    text = " ".join(str(record.get(field) or "") for field in _FAILURE_TEXT_FIELDS)
    if limit_scope_in_text(text) is not None:
        return True
    return any(pattern.search(text) for pattern in INFRASTRUCTURE_FAILURE_PATTERNS)


def _load_ledger_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with _LEDGER_PATH.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            row = json.loads(stripped)
            if isinstance(row, dict):
                rows.append(row)
    return rows


def test_real_stored_limit_rows_stay_infrastructure_failures() -> None:
    rows = _load_ledger_rows()
    by_id: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        execution_id = str(row.get("execution_id") or "")
        if execution_id:
            by_id.setdefault(execution_id, []).append(row)

    for execution_id, kind in _REAL_STORED_LIMIT_ROWS.items():
        matching = [row for row in by_id.get(execution_id, []) if row.get("summary")]
        assert matching, f"expected stored ledger row {execution_id} ({kind}) to exist"
        assert all(is_infrastructure_failure(row) for row in matching), (
            f"real limit row {execution_id} ({kind}) must stay an infrastructure failure"
        )

    for execution_id in _DELIVERY_FAILURE_ROWS_MENTIONING_LIMIT_FILES:
        matching = [row for row in by_id.get(execution_id, []) if row.get("summary")]
        assert matching, f"expected stored ledger row {execution_id} to exist"
        assert all(not is_infrastructure_failure(row) for row in matching), (
            f"delivery failure row {execution_id} must not be classified as an infrastructure failure"
        )


def test_stored_ledger_classification_diff_names_every_changed_row() -> None:
    rows = _load_ledger_rows()
    changed_to_delivery: list[tuple[str, bool, bool, str]] = []
    changed_to_infra: list[tuple[str, bool, bool, str]] = []

    for row in rows:
        before = _pre_change_is_infrastructure_failure(row)
        after = is_infrastructure_failure(row)
        if before == after:
            continue
        execution_id = str(row.get("execution_id") or "")
        excerpt = str(row.get("summary") or row.get("error") or row.get("failure_reason") or "")[:160]
        if before and not after:
            changed_to_delivery.append((execution_id, before, after, excerpt))
        else:
            changed_to_infra.append((execution_id, before, after, excerpt))

    for execution_id, _before, _after, excerpt in changed_to_delivery:
        assert execution_id not in _REAL_STORED_LIMIT_ROWS, (
            f"real limit row {execution_id} regressed to delivery failure: {excerpt}"
        )
        assert execution_id in _DELIVERY_FAILURE_ROWS_MENTIONING_LIMIT_FILES, (
            f"unexpected row transitioned infra->delivery: {execution_id}: {excerpt}"
        )

    for execution_id, _before, _after, excerpt in changed_to_infra:
        assert execution_id in _REAL_STORED_LIMIT_ROWS or is_infrastructure_failure(
            {"execution_id": execution_id, "summary": excerpt}
        )
