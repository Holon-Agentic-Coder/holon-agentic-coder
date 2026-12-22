from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

import pytest
from sandbox_executor.orchestration import slot_gate
from sandbox_executor.orchestration.slot_gate import (
    GATE_FILE_NAME,
    SlotGate,
    SlotGateError,
    close_all_slots,
    close_slots,
    open_rows,
    read_gate,
    reopen_slots,
    write_gate,
)
from tests.orchestration.slot_rigs import SLOT_A


def _write_raw_gate(state_dir: Path, content: str) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / GATE_FILE_NAME
    path.write_text(content, encoding="utf-8")
    return path


def test_a_missing_gate_file_means_every_slot_is_open(tmp_path: Path) -> None:
    assert read_gate(tmp_path / "state").closed == frozenset()
    assert read_gate(tmp_path / "state").all_closed is False
    rows = (replace(SLOT_A, slot_id="slot-1"), replace(SLOT_A, slot_id="slot-2"))
    assert open_rows(rows, tmp_path / "state") == rows


def test_closing_and_reopening_named_slots_persists_across_fresh_reads(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    close_slots(state_dir, ["slot-2", "slot-1"])
    close_slots(state_dir, ["slot-3"])
    assert read_gate(state_dir).closed == {"slot-1", "slot-2", "slot-3"}
    assert json.loads((state_dir / GATE_FILE_NAME).read_text(encoding="utf-8")) == {
        "closed": ["slot-1", "slot-2", "slot-3"],
        "all": False,
    }
    reopen_slots(state_dir, ["slot-2"])
    assert read_gate(state_dir).closed == {"slot-1", "slot-3"}
    assert read_gate(state_dir).all_closed is False


def test_close_all_closes_a_slot_added_to_the_table_later_and_reopen_all_resets(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    close_slots(state_dir, ["slot-1"])
    close_all_slots(state_dir)
    assert read_gate(state_dir).all_closed is True
    assert read_gate(state_dir).closed == {"slot-1"}
    new_row = replace(SLOT_A, slot_id="slot-new")
    assert open_rows((replace(SLOT_A, slot_id="slot-1"), new_row), state_dir) == ()
    write_gate(state_dir, SlotGate(closed=frozenset(), all_closed=False))
    assert json.loads((state_dir / GATE_FILE_NAME).read_text(encoding="utf-8")) == {"closed": [], "all": False}
    assert open_rows((new_row,), state_dir) == (new_row,)


def test_reopening_one_slot_while_all_are_closed_is_refused(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    close_all_slots(state_dir)
    with pytest.raises(SlotGateError, match="reopen all"):
        reopen_slots(state_dir, ["slot-1"])
    assert read_gate(state_dir).all_closed is True


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        json.dumps({"closed": [], "all": False, "extra": 1}),
        json.dumps({"closed": [], "all": 1}),
        json.dumps({"closed": ["slot-1", 2], "all": False}),
        json.dumps(["slot-1"]),
    ],
)
def test_a_corrupt_or_unknown_shape_gate_file_raises_naming_the_path(tmp_path: Path, content: str) -> None:
    path = _write_raw_gate(tmp_path / "state", content)
    with pytest.raises(SlotGateError, match=re.escape(str(path))):
        read_gate(tmp_path / "state")


def test_a_gate_file_that_is_not_utf8_raises_naming_the_path(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    path = state_dir / GATE_FILE_NAME
    path.write_bytes(b"\xff\xfe\xfa")
    with pytest.raises(SlotGateError, match=re.escape(str(path))):
        read_gate(state_dir)


def test_writes_leave_only_the_gate_file_behind(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    close_slots(state_dir, ["slot-1"])
    close_all_slots(state_dir)
    write_gate(state_dir, SlotGate(closed=frozenset(), all_closed=False))
    assert [path.name for path in state_dir.iterdir()] == [GATE_FILE_NAME]


def test_a_failed_replace_keeps_the_old_gate_and_leaves_no_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    close_slots(state_dir, ["slot-1"])
    before = (state_dir / GATE_FILE_NAME).read_text(encoding="utf-8")

    def failing_replace(source: object, target: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(slot_gate.os, "replace", failing_replace)
    with pytest.raises(OSError, match="disk full"):
        close_slots(state_dir, ["slot-2"])
    assert (state_dir / GATE_FILE_NAME).read_text(encoding="utf-8") == before
    assert [path.name for path in state_dir.iterdir()] == [GATE_FILE_NAME]


def test_open_rows_drops_disabled_and_closed_rows_in_table_order(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    close_slots(state_dir, ["slot-2"])
    enabled = [replace(SLOT_A, slot_id=slot_id) for slot_id in ("slot-1", "slot-2", "slot-4")]
    rows = (*enabled[:2], replace(SLOT_A, slot_id="slot-3", enabled=False), enabled[2])
    assert [row.slot_id for row in open_rows(rows, state_dir)] == ["slot-1", "slot-4"]
