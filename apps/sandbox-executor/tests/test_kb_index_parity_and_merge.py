from __future__ import annotations

import itertools
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.knowledge.wisdom import load_index
from sandbox_executor.knowledge.wisdom_store import persist_kb_fact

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

MERGE_TEST_IDENTITY = ("-c", "user.name=Holon Merge Test", "-c", "user.email=merge-test@holon.invalid")
CONFLICT_MARKERS = ("<" * 7, "=" * 7, ">" * 7)
BASE_FAILURE_MODE_ID = "KB-failure-base0001"
FAILURE_MODE_ID_BY_BRANCH = {"left": "KB-failure-left0001", "right": "KB-failure-right001"}
PATTERN_ID_BY_BRANCH = {"left": "KB-pattern-left0001", "right": "KB-pattern-right001"}
CREATED_TS_BY_BRANCH = {
    "main": "2026-01-01T00:00:00+00:00",
    "right": "2026-01-02T00:00:00+00:00",
    "left": "2026-01-03T00:00:00+00:00",
}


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


def _isolated_git_environment() -> dict[str, str]:
    # why: the suite exports a shared GIT_CONFIG_GLOBAL and a git hook exports GIT_DIR of the real checkout
    ambient = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    return ambient | {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}


def _git(repository: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *MERGE_TEST_IDENTITY, *arguments],
        cwd=repository,
        env=_isolated_git_environment(),
        capture_output=True,
        text=True,
        check=False,
    )


def _git_output(repository: Path, *arguments: str) -> str:
    completed = _git(repository, *arguments)
    assert completed.returncode == 0, f"git {' '.join(arguments)} failed:\n{completed.stdout}{completed.stderr}"
    return completed.stdout


def _persist_and_commit(repository: Path, branch: str, kb_type_by_id: dict[str, str]) -> None:
    for kb_id, kb_type in kb_type_by_id.items():
        fact = {"kb_id": kb_id, "kb_type": kb_type, "created_ts": CREATED_TS_BY_BRANCH[branch], "tags": [branch]}
        persist_kb_fact(fact, kb_dir=str(repository / "holon-knowledge" / "kb"))
    _git_output(repository, "add", "holon-knowledge")
    _git_output(repository, "commit", "-q", "-m", f"{branch} knowledge entries")


def _diverged_repository(parent: Path) -> Path:
    repository = parent / "repository"
    repository.mkdir()
    _git_output(repository, "init", "-q", "-b", "main")
    _persist_and_commit(repository, "main", {BASE_FAILURE_MODE_ID: "failure_mode"})
    for branch in ("left", "right"):
        _git_output(repository, "checkout", "-q", "-b", branch, "main")
        branch_entries = {FAILURE_MODE_ID_BY_BRANCH[branch]: "failure_mode", PATTERN_ID_BY_BRANCH[branch]: "pattern"}
        _persist_and_commit(repository, branch, branch_entries)
    return repository


def _is_json_without_conflict_markers(entry_file: Path) -> bool:
    text = entry_file.read_text(encoding="utf-8")
    json.loads(text)
    return not any(line.startswith(CONFLICT_MARKERS) for line in text.splitlines())


@pytest.mark.parametrize(("receiving_branch", "merged_branch"), [("left", "right"), ("right", "left")])
def test_branches_persisting_different_kb_entries_merge_cleanly_in_either_order(
    receiving_branch: str, merged_branch: str, tmp_path: Path
) -> None:
    repository = _diverged_repository(tmp_path)
    kb_dir = repository / "holon-knowledge" / "kb"
    _git_output(repository, "checkout", "-q", receiving_branch)
    assert not (kb_dir / "failure_modes" / f"{FAILURE_MODE_ID_BY_BRANCH[merged_branch]}.json").exists()

    merge = _git(repository, "merge", "--no-ff", "--no-edit", merged_branch)

    assert merge.returncode == 0, f"{merge.stdout}{merge.stderr}"
    assert _git_output(repository, "ls-files", "--unmerged") == ""
    assert _git_output(repository, "status", "--porcelain") == ""
    merge_commit_and_parents = _git_output(repository, "rev-list", "--parents", "-n", "1", "HEAD").split()
    assert len(merge_commit_and_parents) == 3
    entry_files = sorted(kb_dir.rglob("*.json"))
    assert len(entry_files) == 5
    assert all(_is_json_without_conflict_markers(entry_file) for entry_file in entry_files)
    assert [row["kb_id"] for row in load_index(str(kb_dir / "failure_modes"))] == [
        BASE_FAILURE_MODE_ID,
        FAILURE_MODE_ID_BY_BRANCH["right"],
        FAILURE_MODE_ID_BY_BRANCH["left"],
    ]
    assert [row["kb_id"] for row in load_index(str(kb_dir / "patterns"))] == [
        PATTERN_ID_BY_BRANCH["right"],
        PATTERN_ID_BY_BRANCH["left"],
    ]


def test_merge_repository_git_reads_identity_from_the_command_line_only(tmp_path: Path) -> None:
    _git_output(tmp_path, "init", "-q", "-b", "main")

    scoped_settings = [
        line.split("\t", 1) for line in _git_output(tmp_path, "config", "--list", "--show-scope").splitlines()
    ]

    assert {scope for scope, _ in scoped_settings}.isdisjoint({"global", "system"})
    assert {(scope, setting) for scope, setting in scoped_settings if setting.startswith("user.")} == {
        ("command", "user.name=Holon Merge Test"),
        ("command", "user.email=merge-test@holon.invalid"),
    }
