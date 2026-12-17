from __future__ import annotations

import json
import os
from importlib import import_module
from pathlib import Path

import pytest
from sandbox_executor.ledger import promote
from sandbox_executor.ledger.lock import LedgerLock

from scripts.check_ledger_rows_append_only import compare_rows, out_of_order_rows

promote_ledger = import_module("sandbox_executor.ledger.promote")

LEDGER_REL = "holon-knowledge/ledger"
LEDGER = "plans.jsonl"

OLD_ROW = {"plan_id": "P-1", "intent_branch": "I-1/_", "created_at": "2026-01-01T00:00:00Z"}
MIDDLE_ROW = {"plan_id": "P-2", "intent_branch": "I-2/_", "created_at": "2026-01-03T00:00:00Z"}
NEW_ROW = {"plan_id": "P-3", "intent_branch": "I-3/_", "created_at": "2026-01-05T00:00:00Z"}
LATE_ROW = {"plan_id": "P-9", "intent_branch": "I-9-late/_", "created_at": "2026-01-02T00:00:00Z"}
UNTIMED_ROW = {"plan_id": "P-8", "intent_branch": "I-8-untimed/_"}
NEWER_ROW = {"plan_id": "P-7", "intent_branch": "I-7-newer/_", "created_at": "2026-01-07T00:00:00Z"}


def _line(row: dict) -> str:
    return json.dumps(row)


def _seed_canonical(root: Path, rows: list[dict]) -> bytes:
    ledger_dir = root / LEDGER_REL
    ledger_dir.mkdir(parents=True)
    data = "".join(_line(row) + "\n" for row in rows).encode("utf-8")
    (ledger_dir / LEDGER).write_bytes(data)
    return data


def _write_fragment(root: Path, fragment_root: str, rows: list[dict]) -> None:
    path = root / LEDGER_REL / "pending" / "plans" / f"{fragment_root}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write("".join(_line(row) + "\n" for row in rows))


def _canonical_lines(root: Path) -> list[str]:
    return (root / LEDGER_REL / LEDGER).read_text(encoding="utf-8").splitlines()


def _byte_rows(lines: list[str]) -> list[bytes]:
    return [line.encode("utf-8") for line in lines if line.strip()]


def test_late_older_fragment_is_inserted_between_canonical_rows(tmp_path: Path) -> None:
    seeded = _seed_canonical(tmp_path, [OLD_ROW, MIDDLE_ROW, NEW_ROW])
    _write_fragment(tmp_path, "I-9-late", [LATE_ROW])
    result = promote(str(tmp_path), force=True, environ={})
    assert result.appended == {LEDGER: 1}
    lines = _canonical_lines(tmp_path)
    assert lines == [_line(OLD_ROW), _line(LATE_ROW), _line(MIDDLE_ROW), _line(NEW_ROW)]
    assert _byte_rows([_line(OLD_ROW), _line(MIDDLE_ROW), _line(NEW_ROW)]) == seeded.split(b"\n")[:-1]
    assert compare_rows(LEDGER, _byte_rows(seeded.decode().splitlines()), _byte_rows(lines)) == []


def test_append_only_gate_and_ordering_hold_after_insertion(tmp_path: Path) -> None:
    _seed_canonical(tmp_path, [OLD_ROW, MIDDLE_ROW, NEW_ROW])
    _write_fragment(tmp_path, "I-9-late", [LATE_ROW])
    promote(str(tmp_path), force=True, environ={})
    head_rows = _byte_rows(_canonical_lines(tmp_path))
    assert out_of_order_rows(LEDGER, head_rows) == []


def test_newer_fragment_and_untimed_row_land_after_the_canonical_tail(tmp_path: Path) -> None:
    _seed_canonical(tmp_path, [OLD_ROW, MIDDLE_ROW])
    _write_fragment(tmp_path, "I-7-newer", [NEWER_ROW])
    _write_fragment(tmp_path, "I-8-untimed", [UNTIMED_ROW])
    result = promote(str(tmp_path), force=True, environ={})
    assert result.appended == {LEDGER: 2}
    assert _canonical_lines(tmp_path) == [_line(OLD_ROW), _line(MIDDLE_ROW), _line(NEWER_ROW), _line(UNTIMED_ROW)]


def test_second_promotion_after_an_insertion_changes_zero_bytes(tmp_path: Path) -> None:
    _seed_canonical(tmp_path, [OLD_ROW, MIDDLE_ROW, NEW_ROW])
    _write_fragment(tmp_path, "I-9-late", [LATE_ROW])
    promote(str(tmp_path), force=True, environ={})
    after_first = (tmp_path / LEDGER_REL / LEDGER).read_bytes()
    result = promote(str(tmp_path), force=True, environ={})
    assert result.appended == {}
    assert (tmp_path / LEDGER_REL / LEDGER).read_bytes() == after_first


def test_untimed_canonical_row_is_never_moved(tmp_path: Path) -> None:
    untimed_first = {"plan_id": "P-0", "intent_branch": "I-0-untimed/_"}
    _seed_canonical(tmp_path, [untimed_first, MIDDLE_ROW])
    _write_fragment(tmp_path, "I-9-late", [LATE_ROW])
    promote(str(tmp_path), force=True, environ={})
    lines = _canonical_lines(tmp_path)
    assert lines[0] == _line(untimed_first)
    assert lines == [_line(untimed_first), _line(LATE_ROW), _line(MIDDLE_ROW)]


def test_insertion_promotion_preserves_the_ledger_mode(tmp_path: Path) -> None:
    _seed_canonical(tmp_path, [OLD_ROW, MIDDLE_ROW, NEW_ROW])
    _write_fragment(tmp_path, "I-9-late", [LATE_ROW])
    canonical_path = tmp_path / LEDGER_REL / LEDGER
    os.chmod(canonical_path, 0o640)
    promote(str(tmp_path), force=True, environ={})
    assert canonical_path.stat().st_mode & 0o7777 == 0o640


def test_stale_lock_descriptor_writer_reopens_after_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_canonical(tmp_path, [OLD_ROW, MIDDLE_ROW])
    _write_fragment(tmp_path, "I-7-newer", [NEWER_ROW])
    canonical_path = tmp_path / LEDGER_REL / LEDGER
    swapped = tmp_path / "swapped-ledger.jsonl"
    swapped.write_bytes(canonical_path.read_bytes())
    replaced = False

    class _LockThatReplacesUnderTheLock(LedgerLock):
        def __enter__(self):
            handle = super().__enter__()
            nonlocal replaced
            if not replaced:
                replaced = True
                os.replace(swapped, canonical_path)
            return handle

    monkeypatch.setattr(promote_ledger, "LedgerLock", _LockThatReplacesUnderTheLock)
    result = promote(str(tmp_path), force=True, environ={})
    assert result.appended == {LEDGER: 1}
    assert _canonical_lines(tmp_path) == [_line(OLD_ROW), _line(MIDDLE_ROW), _line(NEWER_ROW)]
