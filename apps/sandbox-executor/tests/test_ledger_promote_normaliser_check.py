from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor.ledger import promote

from scripts.normalise_ledgers import main as check_main
from tests.shallow_wrapper_helpers import write_json_lines

LEDGER_REL = "holon-knowledge/ledger"
LEDGER = "plans.jsonl"

OLD_ROW: dict[str, object] = {"plan_id": "P-1", "intent_branch": "I-1/_", "created_at": "2026-01-01T00:00:00Z"}
MIDDLE_ROW: dict[str, object] = {"plan_id": "P-2", "intent_branch": "I-2/_", "created_at": "2026-01-03T00:00:00Z"}
NEW_ROW: dict[str, object] = {"plan_id": "P-3", "intent_branch": "I-3/_", "created_at": "2026-01-05T00:00:00Z"}
LATE_INSTANT = "2026-01-02T00:00:00Z"
# why: a non-canonical spelling here would fail the check on spelling and hide the ordering claim this file proves
LATE_ROW: dict[str, object] = {"plan_id": "P-9", "intent_branch": "I-9-late/_", "created_at": LATE_INSTANT}
LATE_FRAGMENT_REL = f"{LEDGER_REL}/pending/plans/I-9-late.jsonl"
UNTIMED_ROW: dict[str, object] = {"plan_id": "P-0", "intent_branch": "I-0-untimed/_"}
ORDER_VIOLATION = "is earlier than a row before it"


def _append_line_to_canonical_ledger(root: Path, line: str) -> None:
    with (root / LEDGER_REL / LEDGER).open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def _keeps_seeded_rows_in_order(seeded_rows: list[bytes], lines: list[str]) -> bool:
    pointer = 0
    for line in lines:
        if pointer < len(seeded_rows) and line.encode("utf-8") == seeded_rows[pointer]:
            pointer += 1
    return pointer == len(seeded_rows)


def test_promotion_of_a_late_older_fragment_keeps_the_normaliser_check_green(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    canonical = tmp_path / LEDGER_REL / LEDGER
    seeded = write_json_lines(canonical, [OLD_ROW, MIDDLE_ROW, NEW_ROW]).encode("utf-8")
    write_json_lines(tmp_path / LATE_FRAGMENT_REL, [LATE_ROW])
    result = promote(str(tmp_path), force=True, environ={})
    assert result.appended == {LEDGER: 1}
    lines = canonical.read_text(encoding="utf-8").splitlines()
    assert lines == [
        json.dumps(OLD_ROW),
        json.dumps(LATE_ROW),
        json.dumps(MIDDLE_ROW),
        json.dumps(NEW_ROW),
    ]
    assert _keeps_seeded_rows_in_order(seeded.split(b"\n")[:-1], lines)
    assert check_main(["--check", str(canonical)]) == 0
    assert capsys.readouterr().err == ""
    after_first_promotion = canonical.read_bytes()
    assert promote(str(tmp_path), force=True, environ={}).appended == {}
    assert canonical.read_bytes() == after_first_promotion
    assert check_main(["--check", str(canonical)]) == 0
    assert capsys.readouterr().err == ""


def test_check_refuses_the_same_late_row_appended_at_the_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # why: appending bypasses promotion on purpose; it is the only way to build the disordered ledger for this control
    canonical = tmp_path / LEDGER_REL / LEDGER
    write_json_lines(canonical, [OLD_ROW, MIDDLE_ROW, NEW_ROW])
    _append_line_to_canonical_ledger(tmp_path, json.dumps(LATE_ROW))
    assert check_main(["--check", str(canonical)]) == 1
    reported = capsys.readouterr().err
    assert ORDER_VIOLATION in reported
    assert f"created_at {LATE_INSTANT!r}" in reported
    assert "non-canonical" not in reported


def test_promotion_never_moves_or_restamps_a_canonical_row(tmp_path: Path) -> None:
    canonical = tmp_path / LEDGER_REL / LEDGER
    seeded = write_json_lines(canonical, [UNTIMED_ROW, OLD_ROW, MIDDLE_ROW, NEW_ROW]).encode("utf-8")
    write_json_lines(tmp_path / LATE_FRAGMENT_REL, [LATE_ROW])
    promote(str(tmp_path), force=True, environ={})
    lines = canonical.read_text(encoding="utf-8").splitlines()
    assert lines == [
        json.dumps(UNTIMED_ROW),
        json.dumps(OLD_ROW),
        json.dumps(LATE_ROW),
        json.dumps(MIDDLE_ROW),
        json.dumps(NEW_ROW),
    ]
    assert _keeps_seeded_rows_in_order(seeded.split(b"\n")[:-1], lines)
    assert check_main(["--check", str(canonical)]) == 0
