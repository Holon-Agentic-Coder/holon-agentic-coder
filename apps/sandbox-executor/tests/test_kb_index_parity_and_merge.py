from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.knowledge.wisdom import load_index

RETIRED_INDEX_ROWS_FIXTURE = Path(__file__).parent / "fixtures" / "kb_index_retired_rows.json"
RETIRED_FAILURE_MODE_ROW_COUNT = 2552

DRIFTED_FAILURE_MODE_IDS = frozenset(
    {
        "KB-failure-06a9ff8d",
        "KB-failure-0bd2f3cd",
        "KB-failure-0de007a0",
        "KB-failure-10f599b8",
        "KB-failure-1337248c",
        "KB-failure-1cbf69cc",
        "KB-failure-1e94c247",
        "KB-failure-209f8ca4",
        "KB-failure-27658b69",
        "KB-failure-28b629e2",
        "KB-failure-29450dfd",
        "KB-failure-30a77af6",
        "KB-failure-389b56e5",
        "KB-failure-3912a171",
        "KB-failure-3a2da089",
        "KB-failure-49849703",
        "KB-failure-499e443c",
        "KB-failure-49b45cdc",
        "KB-failure-4fd5ea75",
        "KB-failure-538b3600",
        "KB-failure-5641cc19",
        "KB-failure-640c094c",
        "KB-failure-65798801",
        "KB-failure-6d29a126",
        "KB-failure-6d2b73a4",
        "KB-failure-6e0598ef",
        "KB-failure-72308d86",
        "KB-failure-762af7ff",
        "KB-failure-7d535db3",
        "KB-failure-8f49ad3a",
        "KB-failure-9197c4ac",
        "KB-failure-91e1a261",
        "KB-failure-9955c064",
        "KB-failure-9c424539",
        "KB-failure-9c6ddb66",
        "KB-failure-a674331e",
        "KB-failure-a7842c2f",
        "KB-failure-af8e4177",
        "KB-failure-b38d2d64",
        "KB-failure-b513f911",
        "KB-failure-ceff7638",
        "KB-failure-cfe74be3",
        "KB-failure-d025a4bf",
        "KB-failure-d06fe5d3",
        "KB-failure-d6eb6544",
        "KB-failure-db6bbdc3",
        "KB-failure-dd721293",
        "KB-failure-e44cc78d",
        "KB-failure-e88720c7",
        "KB-failure-ea2aea90",
        "KB-failure-ea7c4b67",
        "KB-failure-ed17ed10",
        "KB-failure-f71ad97d",
        "KB-failure-fd59a58c",
    }
)

RETIRED_OUT_OF_ORDER_NEIGHBOURS = [
    ("KB-failure-d3f4f75e", "KB-failure-3c89972e"),
    ("KB-failure-4570d9b3", "KB-failure-aa8b9cc8"),
]


@pytest.fixture(scope="module")
def retired_index() -> dict[str, Any]:
    return json.loads(RETIRED_INDEX_ROWS_FIXTURE.read_text(encoding="utf-8"))


def _row_id(row: dict[str, Any]) -> str:
    return row["kb_id"] if "kb_id" in row else row["wb_id"]


def _created_ts_then_id(row: dict[str, Any]) -> tuple[str, str]:
    return row["created_ts"], _row_id(row)


def _write_entry_files(
    rows: list[dict[str, Any]], directory: Path, entry_created_ts_by_drifted_id: dict[str, str]
) -> None:
    for row in rows:
        entry = {field: value for field, value in row.items() if field != "file"}
        entry["created_ts"] = entry_created_ts_by_drifted_id.get(_row_id(row), row["created_ts"])
        (directory / row["file"]).write_text(json.dumps(entry), encoding="utf-8")


def _differing_fields(derived_row: dict[str, Any], retired_row: dict[str, Any]) -> set[str]:
    return {
        field for field in derived_row.keys() | retired_row.keys() if derived_row.get(field) != retired_row.get(field)
    }


@pytest.fixture(scope="module")
def derived_failure_mode_rows(
    retired_index: dict[str, Any], tmp_path_factory: pytest.TempPathFactory
) -> list[dict[str, Any]]:
    failure_modes = retired_index["failure_modes"]
    directory = tmp_path_factory.mktemp("retired_failure_modes")
    _write_entry_files(failure_modes["rows"], directory, failure_modes["entry_created_ts_by_drifted_id"])
    return load_index(str(directory))


@pytest.mark.parametrize(("folder", "retired_row_count"), [("patterns", 7), ("heuristics", 4)])
def test_load_index_reproduces_retired_rows_in_committed_order(
    folder: str, retired_row_count: int, retired_index: dict[str, Any], tmp_path: Path
) -> None:
    retired_rows = retired_index[folder]["rows"]
    _write_entry_files(retired_rows, tmp_path, {})

    assert len(retired_rows) == retired_row_count
    assert load_index(str(tmp_path)) == retired_rows


def test_fixture_names_exactly_the_54_drifted_failure_mode_ids(retired_index: dict[str, Any]) -> None:
    assert len(DRIFTED_FAILURE_MODE_IDS) == 54
    assert set(retired_index["failure_modes"]["entry_created_ts_by_drifted_id"]) == DRIFTED_FAILURE_MODE_IDS


def test_load_index_differs_from_retired_failure_mode_rows_only_in_created_ts_of_the_drifted_ids(
    retired_index: dict[str, Any], derived_failure_mode_rows: list[dict[str, Any]]
) -> None:
    failure_modes = retired_index["failure_modes"]
    retired_row_by_id = {_row_id(row): row for row in failure_modes["rows"]}
    derived_row_by_id = {_row_id(row): row for row in derived_failure_mode_rows}

    assert len(derived_failure_mode_rows) == len(failure_modes["rows"]) == RETIRED_FAILURE_MODE_ROW_COUNT
    assert derived_row_by_id.keys() == retired_row_by_id.keys()

    differing_fields_by_id = {
        kb_id: _differing_fields(derived_row_by_id[kb_id], retired_row)
        for kb_id, retired_row in retired_row_by_id.items()
    }
    assert {kb_id: fields for kb_id, fields in differing_fields_by_id.items() if fields} == {
        kb_id: {"created_ts"} for kb_id in DRIFTED_FAILURE_MODE_IDS
    }
    assert {kb_id: derived_row_by_id[kb_id]["created_ts"] for kb_id in DRIFTED_FAILURE_MODE_IDS} == failure_modes[
        "entry_created_ts_by_drifted_id"
    ]


def test_load_index_orders_failure_modes_by_entry_created_ts_then_id(
    retired_index: dict[str, Any], derived_failure_mode_rows: list[dict[str, Any]]
) -> None:
    failure_modes = retired_index["failure_modes"]
    entry_created_ts_by_id = {_row_id(row): row["created_ts"] for row in failure_modes["rows"]} | failure_modes[
        "entry_created_ts_by_drifted_id"
    ]
    ids_by_entry_created_ts_then_id = sorted(
        entry_created_ts_by_id, key=lambda kb_id: (entry_created_ts_by_id[kb_id], kb_id)
    )

    assert [_row_id(row) for row in derived_failure_mode_rows] == ids_by_entry_created_ts_then_id


def test_retired_failure_mode_order_departs_from_created_ts_then_id_only_at_the_two_named_neighbours(
    retired_index: dict[str, Any],
) -> None:
    out_of_order_neighbours = [
        (_row_id(preceding), _row_id(following))
        for preceding, following in itertools.pairwise(retired_index["failure_modes"]["rows"])
        if _created_ts_then_id(preceding) > _created_ts_then_id(following)
    ]

    assert out_of_order_neighbours == RETIRED_OUT_OF_ORDER_NEIGHBOURS
