from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from scripts.check_stage3_unmeasured_streak import (
    load_execution_rows,
    main,
    stage_3_execution_rows,
    trailing_unmeasured_streak,
)


def write_ledger(tmp_path: Path, rows: list[dict[str, Any]]) -> Path:
    ledger = tmp_path / "executions.jsonl"
    ledger.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    return ledger


def stage_3_row(created_at: str, pass_rate: float | None) -> dict[str, Any]:
    return {"created_at": created_at, "test_source": "stage_3", "test_pass_rate": pass_rate}


def test_main_exits_one_when_two_latest_stage_3_rows_are_unmeasured(tmp_path: Path, capsys: Any) -> None:
    ledger = write_ledger(
        tmp_path,
        [
            stage_3_row("2026-12-01T00:00:00.000000Z", 1.0),
            stage_3_row("2026-12-02T00:00:00.000000Z", None),
            stage_3_row("2026-12-03T00:00:00.000000Z", None),
        ],
    )
    assert main(["--ledger", str(ledger)]) == 1
    assert "trailing unmeasured streak 2" in capsys.readouterr().out


def test_main_exits_zero_when_latest_stage_3_row_is_measured(tmp_path: Path) -> None:
    ledger = write_ledger(
        tmp_path,
        [
            stage_3_row("2026-12-02T00:00:00.000000Z", None),
            stage_3_row("2026-12-03T00:00:00.000000Z", 1.0),
        ],
    )
    assert main(["--ledger", str(ledger)]) == 0


def test_main_exits_zero_when_only_one_unmeasured_row_trails(tmp_path: Path) -> None:
    ledger = write_ledger(
        tmp_path,
        [
            stage_3_row("2026-12-02T00:00:00.000000Z", 1.0),
            stage_3_row("2026-12-03T00:00:00.000000Z", None),
        ],
    )
    assert main(["--ledger", str(ledger)]) == 0


def test_rows_with_other_test_source_are_ignored(tmp_path: Path) -> None:
    ledger = write_ledger(
        tmp_path,
        [
            stage_3_row("2026-12-01T00:00:00.000000Z", 1.0),
            {"created_at": "2026-12-02T00:00:00.000000Z", "test_source": "stage_5", "test_pass_rate": None},
            {"created_at": "2026-12-03T00:00:00.000000Z", "test_pass_rate": None},
        ],
    )
    assert main(["--ledger", str(ledger)]) == 0


def test_rows_are_ordered_by_created_at_not_file_position() -> None:
    rows = [
        stage_3_row("2026-12-03T00:00:00.000000Z", None),
        stage_3_row("2026-12-01T00:00:00.000000Z", 1.0),
    ]
    assert trailing_unmeasured_streak(rows) == 1


def test_ordering_inversion_still_reaches_alarm(tmp_path: Path) -> None:
    ledger = write_ledger(
        tmp_path,
        [
            stage_3_row("2026-12-03T00:00:00.000000Z", None),
            stage_3_row("2026-12-04T00:00:00.000000Z", None),
            stage_3_row("2026-12-01T00:00:00.000000Z", 1.0),
        ],
    )
    assert main(["--ledger", str(ledger)]) == 1


def test_empty_ledger_exits_zero(tmp_path: Path) -> None:
    ledger = write_ledger(tmp_path, [])
    assert main(["--ledger", str(ledger)]) == 0


def test_ledger_without_stage_3_rows_exits_zero(tmp_path: Path) -> None:
    ledger = write_ledger(
        tmp_path,
        [{"created_at": "2026-12-03T00:00:00.000000Z", "test_source": "action"}],
    )
    assert main(["--ledger", str(ledger)]) == 0


def test_legacy_row_without_created_at_does_not_raise(tmp_path: Path) -> None:
    ledger = write_ledger(tmp_path, [{"execution_id": "legacy"}, stage_3_row("2026-12-01T00:00:00.000000Z", 1.0)])
    assert main(["--ledger", str(ledger)]) == 0


def test_load_execution_rows_skips_blank_lines(tmp_path: Path) -> None:
    ledger = tmp_path / "executions.jsonl"
    ledger.write_text(
        json.dumps(stage_3_row("2026-12-01T00:00:00.000000Z", 1.0)) + "\n\n",
        encoding="utf-8",
    )
    assert len(load_execution_rows(ledger)) == 1


def test_stage_3_execution_rows_keeps_only_stage_3_source() -> None:
    kept = stage_3_execution_rows([stage_3_row("2026-12-01T00:00:00.000000Z", 1.0), {"test_source": "stage_5"}])
    assert kept == [stage_3_row("2026-12-01T00:00:00.000000Z", 1.0)]


def test_streak_over_newest_first_rows_stops_at_the_older_measured_row() -> None:
    rows = [
        {**stage_3_row("2026-12-02T00:00:00.000000Z", None), "execution_id": "newest"},
        {"execution_id": "legacy action row"},
        {**stage_3_row("2026-12-01T00:00:00.000000Z", 1.0), "execution_id": "older"},
    ]
    assert trailing_unmeasured_streak(rows) == 1
