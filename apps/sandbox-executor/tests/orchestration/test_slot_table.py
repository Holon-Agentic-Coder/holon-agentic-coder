from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor.orchestration.slot_table import (
    SlotRow,
    SlotTableError,
    draining_slot_ids,
    enabled_rows,
    load_slot_table,
)

VALID_ROW = {
    "slot_id": "slot-1",
    "agent": "pi-agent/test",
    "model": "m1",
    "runner_class": "local",
    "env_var_names": ["RUNNER_TOKEN"],
    "enabled": True,
}


def _write_table(tmp_path: Path, rows: list[object]) -> Path:
    path = tmp_path / "slots.json"
    path.write_text(json.dumps(rows), encoding="utf-8")
    return path


def test_valid_mixed_local_and_hosted_slots_load(tmp_path: Path) -> None:
    path = _write_table(
        tmp_path,
        [
            VALID_ROW,
            {**VALID_ROW, "slot_id": "slot-2", "runner_class": "hosted", "env_var_names": [], "max_cpu_load": 4.0},
            {**VALID_ROW, "slot_id": "slot-3", "enabled": False, "min_free_memory_mb": 1024.0},
        ],
    )
    rows = load_slot_table(path)
    assert [row.slot_id for row in rows] == ["slot-1", "slot-2", "slot-3"]
    assert rows[0].env_var_names == ("RUNNER_TOKEN",)
    assert rows[1].runner_class == "hosted" and rows[1].max_cpu_load == 4.0
    assert [row.slot_id for row in enabled_rows(rows)] == ["slot-1", "slot-2"]


@pytest.mark.parametrize(
    ("mutation", "expected_field"),
    [
        ({"slot_id": ""}, "slot_id"),
        ({"slot_id": "../../escape"}, "slot_id"),
        ({"agent": ""}, "agent"),
        ({"model": 7}, "model"),
        ({"runner_class": "quantum"}, "runner_class"),
        ({"env_var_names": "TOKEN"}, "env_var_names"),
        ({"env_var_names": ["lower-case"]}, "env_var_names"),
        ({"enabled": "yes"}, "enabled"),
        ({"max_cpu_load": -1.0}, "max_cpu_load"),
        ({"min_free_memory_mb": "lots"}, "min_free_memory_mb"),
    ],
)
def test_malformed_rows_are_refused_naming_slot_and_field(
    tmp_path: Path, mutation: dict[str, object], expected_field: str
) -> None:
    path = _write_table(tmp_path, [{**VALID_ROW, **mutation}])
    with pytest.raises(SlotTableError) as error:
        load_slot_table(path)
    assert "slot_id" in str(error.value) or expected_field in str(error.value)
    assert expected_field in str(error.value)


def test_unknown_keys_are_refused(tmp_path: Path) -> None:
    path = _write_table(tmp_path, [{**VALID_ROW, "surprise": 1}])
    with pytest.raises(SlotTableError) as error:
        load_slot_table(path)
    assert "unknown keys" in str(error.value)


def test_duplicate_slot_ids_are_refused(tmp_path: Path) -> None:
    path = _write_table(tmp_path, [VALID_ROW, VALID_ROW])
    with pytest.raises(SlotTableError) as error:
        load_slot_table(path)
    assert "duplicate slot id" in str(error.value)


def test_non_list_table_and_bad_json_are_refused(tmp_path: Path) -> None:
    path = tmp_path / "slots.json"
    path.write_text('{"slot_id": "slot-1"}', encoding="utf-8")
    with pytest.raises(SlotTableError, match="expected a JSON list"):
        load_slot_table(path)
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(SlotTableError, match="not valid JSON"):
        load_slot_table(path)
    with pytest.raises(SlotTableError, match="cannot be read"):
        load_slot_table(tmp_path / "absent.json")


def test_re_reading_the_table_picks_up_added_and_removed_slots(tmp_path: Path) -> None:
    path = _write_table(tmp_path, [VALID_ROW])
    assert [row.slot_id for row in load_slot_table(path)] == ["slot-1"]
    _write_table(
        tmp_path,
        [VALID_ROW, {**VALID_ROW, "slot_id": "slot-2", "runner_class": "hosted"}],
    )
    assert [row.slot_id for row in load_slot_table(path)] == ["slot-1", "slot-2"]
    _write_table(tmp_path, [{**VALID_ROW, "slot_id": "slot-2", "runner_class": "hosted"}])
    assert [row.slot_id for row in load_slot_table(path)] == ["slot-2"]


def test_draining_slot_ids_are_the_running_slots_no_longer_enabled(tmp_path: Path) -> None:
    disabled = {**VALID_ROW, "slot_id": "slot-2", "runner_class": "hosted", "enabled": False}
    path = _write_table(tmp_path, [VALID_ROW, disabled])
    rows = load_slot_table(path)
    assert draining_slot_ids(rows, ["slot-1", "slot-2", "slot-gone"]) == frozenset({"slot-2", "slot-gone"})


def test_slot_row_defaults_keep_the_optional_fields_unset() -> None:
    row = SlotRow(
        slot_id="slot-1",
        agent="pi-agent/test",
        model="m1",
        runner_class="local",
        env_var_names=(),
        enabled=True,
    )
    assert row.max_cpu_load is None and row.min_free_memory_mb is None
