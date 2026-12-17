from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LEDGER_PATH = REPO_ROOT / "holon-knowledge" / "ledger" / "executions.jsonl"
STAGE_3_SOURCE = "stage_3"
ALARM_STREAK_THRESHOLD = 2


def load_execution_rows(ledger_path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rows.append(json.loads(line))
    return rows


def stage_3_execution_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in rows if row.get("test_source") == STAGE_3_SOURCE]


def rows_oldest_first(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # why: legacy action rows carry no created_at at all, so the test_source filter must run before this sort
    return sorted(rows, key=lambda row: str(row["created_at"]))


def trailing_unmeasured_streak(rows: list[dict[str, Any]]) -> int:
    ordered = rows_oldest_first(stage_3_execution_rows(rows))
    streak = 0
    for row in reversed(ordered):
        if row.get("test_pass_rate") is not None:
            break
        streak += 1
    return streak


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Exit 1 when the two most recent stage_3 ledger rows both lack a measured test_pass_rate."
    )
    parser.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER_PATH)
    args = parser.parse_args(argv)
    rows = load_execution_rows(args.ledger)
    stage_3_rows = stage_3_execution_rows(rows)
    streak = trailing_unmeasured_streak(rows)
    print(f"ledger {args.ledger}: stage_3 rows {len(stage_3_rows)}, trailing unmeasured streak {streak}")
    return 1 if streak >= ALARM_STREAK_THRESHOLD else 0


if __name__ == "__main__":
    sys.exit(main())
