from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Generator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

from sandbox_executor.flow_limits import LIMIT_PARKED_EXIT_CODE

RUN_ROWS_FILENAME = "runs.jsonl"
RUN_ROWS_LOCK_FILENAME = "runs.lock"

_ROW_FIELDS = ("slug", "attempt", "pid", "started_at", "ended_at", "exit_code", "halt_kind", "resume_of")


@dataclass(frozen=True)
class RunAttempt:
    slug: str
    pid: int
    started_at: str
    ended_at: str
    exit_code: int
    authorisation: dict[str, Any] | None = None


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


@contextlib.contextmanager
def _run_rows_lock(log_dir: str) -> Generator[None]:
    # why: flock serialises the read-then-append so concurrent same-slug flows cannot duplicate attempt numbers.
    # why: without fcntl the append stays uncoordinated; a lock failure must never stop a flow from recording.
    if fcntl is None:
        yield
        return
    os.makedirs(log_dir, exist_ok=True)
    lock_path = os.path.join(log_dir, RUN_ROWS_LOCK_FILENAME)
    with open(lock_path, "a", encoding="utf-8") as lock_file:
        with contextlib.suppress(OSError):
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def append_run_row(log_dir: str, attempt: RunAttempt) -> dict[str, Any]:
    os.makedirs(log_dir, exist_ok=True)
    with _run_rows_lock(log_dir):
        return _append_row(log_dir, attempt)


def _append_row(log_dir: str, attempt: RunAttempt) -> dict[str, Any]:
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
    if attempt.authorisation is not None:
        row["authorisation"] = attempt.authorisation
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
