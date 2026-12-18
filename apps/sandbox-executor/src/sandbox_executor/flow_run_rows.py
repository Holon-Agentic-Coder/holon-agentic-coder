from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.flow_limits import LIMIT_PARKED_EXIT_CODE

RUN_ROWS_FILENAME = "runs.jsonl"

_ROW_FIELDS = ("slug", "attempt", "pid", "started_at", "ended_at", "exit_code", "halt_kind", "resume_of")


@dataclass(frozen=True)
class RunAttempt:
    slug: str
    pid: int
    started_at: str
    ended_at: str
    exit_code: int


def utc_clock_stamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def halt_kind_for_exit_code(exit_code: int) -> str:
    if exit_code == 0:
        return "none"
    if exit_code == LIMIT_PARKED_EXIT_CODE:
        return "limit_parked"
    return "halt"


def read_run_rows(log_dir: str) -> list[dict[str, Any]]:
    rows_path = os.path.join(log_dir, RUN_ROWS_FILENAME)
    try:
        with open(rows_path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in lines:
        row = _parse_row(line)
        if row is not None:
            rows.append(row)
    return rows


def append_run_row(log_dir: str, attempt: RunAttempt) -> dict[str, Any]:
    earlier_rows_for_slug = sum(1 for row in read_run_rows(log_dir) if row.get("slug") == attempt.slug)
    row = {
        "slug": attempt.slug,
        "attempt": 1 + earlier_rows_for_slug,
        "pid": attempt.pid,
        "started_at": attempt.started_at,
        "ended_at": attempt.ended_at,
        "exit_code": attempt.exit_code,
        "halt_kind": halt_kind_for_exit_code(attempt.exit_code),
        "resume_of": earlier_rows_for_slug or None,
    }
    os.makedirs(log_dir, exist_ok=True)
    rows_path = os.path.join(log_dir, RUN_ROWS_FILENAME)
    # why: one write call per row keeps concurrent flows from interleaving half-written rows in runs.jsonl.
    with open(rows_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")
    return row


def _parse_row(line: str) -> dict[str, Any] | None:
    try:
        row = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(row, dict) or any(field not in row for field in _ROW_FIELDS):
        return None
    return row
