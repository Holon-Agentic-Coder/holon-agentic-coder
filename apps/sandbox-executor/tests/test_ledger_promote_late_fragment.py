from __future__ import annotations

import json
import os
from importlib import import_module
from pathlib import Path

import pytest
from sandbox_executor.ledger import promote
from sandbox_executor.ledger.lock import LedgerLock

from scripts.check_ledger_rows_append_only import compare_rows, out_of_order_rows
from tests.shallow_wrapper_helpers import write_json_lines

promote_ledger = import_module("sandbox_executor.ledger.promote")

LEDGER_REL = "holon-knowledge/ledger"
LEDGER = "plans.jsonl"

OLD_ROW = {"plan_id": "P-1", "intent_branch": "I-1/_", "created_at": "2026-01-01T00:00:00Z"}
MIDDLE_ROW = {"plan_id": "P-2", "intent_branch": "I-2/_", "created_at": "2026-01-03T00:00:00Z"}
NEW_ROW = {"plan_id": "P-3", "intent_branch": "I-3/_", "created_at": "2026-01-05T00:00:00Z"}
LATE_ROW = {"plan_id": "P-9", "intent_branch": "I-9-late/_", "created_at": "2026-01-02T00:00:00Z"}
UNTIMED_ROW = {"plan_id": "P-8", "intent_branch": "I-8-untimed/_"}
NEWER_ROW = {"plan_id": "P-7", "intent_branch": "I-7-newer/_", "created_at": "2026-01-07T00:00:00Z"}


def _write_fragment(root: Path, fragment_root: str, rows: list[dict]) -> None:
    path = root / LEDGER_REL / "pending" / "plans" / f"{fragment_root}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write("".join(json.dumps(row) + "\n" for row in rows))


def _byte_rows(lines: list[str]) -> list[bytes]:
    return [line.encode("utf-8") for line in lines if line.strip()]


def test_late_older_fragment_is_inserted_between_canonical_rows(tmp_path: Path) -> None:
    canonical = tmp_path / LEDGER_REL / LEDGER
    seeded = write_json_lines(canonical, [OLD_ROW, MIDDLE_ROW, NEW_ROW]).encode("utf-8")
    _write_fragment(tmp_path, "I-9-late", [LATE_ROW])
    result = promote(str(tmp_path), force=True, environ={})
    assert result.appended == {LEDGER: 1}
    lines = canonical.read_text(encoding="utf-8").splitlines()
    assert lines == [json.dumps(OLD_ROW), json.dumps(LATE_ROW), json.dumps(MIDDLE_ROW), json.dumps(NEW_ROW)]
    assert _byte_rows([json.dumps(OLD_ROW), json.dumps(MIDDLE_ROW), json.dumps(NEW_ROW)]) == seeded.split(b"\n")[:-1]
    assert compare_rows(LEDGER, _byte_rows(seeded.decode().splitlines()), _byte_rows(lines)) == []


def test_append_only_gate_and_ordering_hold_after_insertion(tmp_path: Path) -> None:
    canonical = tmp_path / LEDGER_REL / LEDGER
    write_json_lines(canonical, [OLD_ROW, MIDDLE_ROW, NEW_ROW])
    _write_fragment(tmp_path, "I-9-late", [LATE_ROW])
    promote(str(tmp_path), force=True, environ={})
    head_rows = _byte_rows(canonical.read_text(encoding="utf-8").splitlines())
    assert out_of_order_rows(LEDGER, head_rows) == []


def test_newer_fragment_and_untimed_row_land_after_the_canonical_tail(tmp_path: Path) -> None:
    canonical = tmp_path / LEDGER_REL / LEDGER
    write_json_lines(canonical, [OLD_ROW, MIDDLE_ROW])
    _write_fragment(tmp_path, "I-7-newer", [NEWER_ROW])
    _write_fragment(tmp_path, "I-8-untimed", [UNTIMED_ROW])
    result = promote(str(tmp_path), force=True, environ={})
    assert result.appended == {LEDGER: 2}
    assert canonical.read_text(encoding="utf-8").splitlines() == [
        json.dumps(OLD_ROW),
        json.dumps(MIDDLE_ROW),
        json.dumps(NEWER_ROW),
        json.dumps(UNTIMED_ROW),
    ]


def test_second_promotion_after_an_insertion_changes_zero_bytes(tmp_path: Path) -> None:
    canonical = tmp_path / LEDGER_REL / LEDGER
    write_json_lines(canonical, [OLD_ROW, MIDDLE_ROW, NEW_ROW])
    _write_fragment(tmp_path, "I-9-late", [LATE_ROW])
    promote(str(tmp_path), force=True, environ={})
    after_first = canonical.read_bytes()
    result = promote(str(tmp_path), force=True, environ={})
    assert result.appended == {}
    assert canonical.read_bytes() == after_first


def test_untimed_canonical_row_is_never_moved(tmp_path: Path) -> None:
    untimed_first = {"plan_id": "P-0", "intent_branch": "I-0-untimed/_"}
    canonical = tmp_path / LEDGER_REL / LEDGER
    write_json_lines(canonical, [untimed_first, MIDDLE_ROW])
    _write_fragment(tmp_path, "I-9-late", [LATE_ROW])
    promote(str(tmp_path), force=True, environ={})
    lines = canonical.read_text(encoding="utf-8").splitlines()
    assert lines[0] == json.dumps(untimed_first)
    assert lines == [json.dumps(untimed_first), json.dumps(LATE_ROW), json.dumps(MIDDLE_ROW)]


def test_insertion_promotion_preserves_the_ledger_mode(tmp_path: Path) -> None:
    canonical = tmp_path / LEDGER_REL / LEDGER
    write_json_lines(canonical, [OLD_ROW, MIDDLE_ROW, NEW_ROW])
    _write_fragment(tmp_path, "I-9-late", [LATE_ROW])
    os.chmod(canonical, 0o640)
    promote(str(tmp_path), force=True, environ={})
    assert canonical.stat().st_mode & 0o7777 == 0o640


def test_stale_lock_descriptor_writer_reopens_after_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    canonical = tmp_path / LEDGER_REL / LEDGER
    write_json_lines(canonical, [OLD_ROW, MIDDLE_ROW])
    _write_fragment(tmp_path, "I-7-newer", [NEWER_ROW])
    swapped = tmp_path / "swapped-ledger.jsonl"
    swapped.write_bytes(canonical.read_bytes())
    replaced = False

    class _LockThatReplacesUnderTheLock(LedgerLock):
        def __enter__(self):
            handle = super().__enter__()
            nonlocal replaced
            if not replaced:
                replaced = True
                os.replace(swapped, canonical)
            return handle

    monkeypatch.setattr(promote_ledger, "LedgerLock", _LockThatReplacesUnderTheLock)
    result = promote(str(tmp_path), force=True, environ={})
    assert result.appended == {LEDGER: 1}
    assert canonical.read_text(encoding="utf-8").splitlines() == [
        json.dumps(OLD_ROW),
        json.dumps(MIDDLE_ROW),
        json.dumps(NEWER_ROW),
    ]
