from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor.ledger import promote

from scripts.normalise_ledgers import main as check_main

LEDGER_REL = "holon-knowledge/ledger"
LEDGER = "plans.jsonl"

OLD_ROW: dict[str, object] = {"plan_id": "P-1", "intent_branch": "I-1/_", "created_at": "2026-01-01T00:00:00Z"}
MIDDLE_ROW: dict[str, object] = {"plan_id": "P-2", "intent_branch": "I-2/_", "created_at": "2026-01-03T00:00:00Z"}
NEW_ROW: dict[str, object] = {"plan_id": "P-3", "intent_branch": "I-3/_", "created_at": "2026-01-05T00:00:00Z"}
LATE_INSTANT = "2026-01-02T00:00:00Z"
# why: the promoted line is copied verbatim, so a non-canonical spelling here would fail the check on spelling and
# hide the ordering claim the file exists to prove
LATE_ROW: dict[str, object] = {"plan_id": "P-9", "intent_branch": "I-9-late/_", "created_at": LATE_INSTANT}
UNTIMED_ROW: dict[str, object] = {"plan_id": "P-0", "intent_branch": "I-0-untimed/_"}
ORDER_VIOLATION = "is earlier than a row before it"


def _row_line(row: dict[str, object]) -> str:
    return json.dumps(row)


def _seed_canonical_ledger(root: Path, rows: list[dict[str, object]]) -> bytes:
    ledger_dir = root / LEDGER_REL
    ledger_dir.mkdir(parents=True, exist_ok=True)
    data = "".join(_row_line(row) + "\n" for row in rows).encode("utf-8")
    (ledger_dir / LEDGER).write_bytes(data)
    return data


def _write_pending_fragment(root: Path, fragment_root: str, rows: list[dict[str, object]]) -> None:
    path = root / LEDGER_REL / "pending" / "plans" / f"{fragment_root}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(_row_line(row) + "\n" for row in rows), encoding="utf-8")


def _append_line_to_canonical_ledger(root: Path, line: str) -> None:
    with (root / LEDGER_REL / LEDGER).open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def _canonical_lines(root: Path) -> list[str]:
    return (root / LEDGER_REL / LEDGER).read_text(encoding="utf-8").splitlines()


def _canonical_bytes(root: Path) -> bytes:
    return (root / LEDGER_REL / LEDGER).read_bytes()


def _check_promoted_ledger(root: Path) -> int:
    return check_main(["--check", str(root / LEDGER_REL / LEDGER)])


def _seeded_row_bytes(seeded: bytes) -> list[bytes]:
    return seeded.split(b"\n")[:-1]


def _keeps_seeded_rows_in_order(seeded_rows: list[bytes], lines: list[str]) -> bool:
    pointer = 0
    for line in lines:
        if pointer < len(seeded_rows) and line.encode("utf-8") == seeded_rows[pointer]:
            pointer += 1
    return pointer == len(seeded_rows)


def test_promotion_of_a_late_older_fragment_keeps_the_normaliser_check_green(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded = _seed_canonical_ledger(tmp_path, [OLD_ROW, MIDDLE_ROW, NEW_ROW])
    _write_pending_fragment(tmp_path, "I-9-late", [LATE_ROW])
    result = promote(str(tmp_path), force=True, environ={})
    assert result.appended == {LEDGER: 1}
    assert _canonical_lines(tmp_path) == [
        _row_line(OLD_ROW),
        _row_line(LATE_ROW),
        _row_line(MIDDLE_ROW),
        _row_line(NEW_ROW),
    ]
    assert _keeps_seeded_rows_in_order(_seeded_row_bytes(seeded), _canonical_lines(tmp_path))
    assert _check_promoted_ledger(tmp_path) == 0
    assert capsys.readouterr().err == ""
    after_first_promotion = _canonical_bytes(tmp_path)
    assert promote(str(tmp_path), force=True, environ={}).appended == {}
    assert _canonical_bytes(tmp_path) == after_first_promotion
    assert _check_promoted_ledger(tmp_path) == 0
    assert capsys.readouterr().err == ""


def test_check_refuses_the_same_late_row_appended_at_the_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # why: promotion is bypassed on purpose here, because appending is the only way to build the disordered ledger the
    # negative control needs
    _seed_canonical_ledger(tmp_path, [OLD_ROW, MIDDLE_ROW, NEW_ROW])
    _append_line_to_canonical_ledger(tmp_path, _row_line(LATE_ROW))
    assert _check_promoted_ledger(tmp_path) == 1
    reported = capsys.readouterr().err
    assert ORDER_VIOLATION in reported
    assert f"created_at {LATE_INSTANT!r}" in reported
    assert "non-canonical" not in reported


def test_promotion_never_moves_or_restamps_a_canonical_row(tmp_path: Path) -> None:
    seeded = _seed_canonical_ledger(tmp_path, [UNTIMED_ROW, OLD_ROW, MIDDLE_ROW, NEW_ROW])
    _write_pending_fragment(tmp_path, "I-9-late", [LATE_ROW])
    promote(str(tmp_path), force=True, environ={})
    lines = _canonical_lines(tmp_path)
    assert lines == [
        _row_line(UNTIMED_ROW),
        _row_line(OLD_ROW),
        _row_line(LATE_ROW),
        _row_line(MIDDLE_ROW),
        _row_line(NEW_ROW),
    ]
    assert _keeps_seeded_rows_in_order(_seeded_row_bytes(seeded), lines)
    assert _check_promoted_ledger(tmp_path) == 0
