from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.stages.flow_start_record import (
    _checkpoint_key,
    _FlowStartRecordError,
    _new_start_key,
    _read_flow_start_record,
    _record_dir_path,
    _record_file,
    _recorded_flow_start,
    _target_branch_difference,
    _write_flow_start_record,
)
from sandbox_executor.flow.trusted_widenings import _TrustedStateLocationError

from tests.flow.helpers import _git

ROOT_INTENT = {"slug": "recorded-flow", "branch": "I-100-recorded-flow"}


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    return home_dir


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    return repo


def _written_record(worktree: Path, target_branch: str = "release", intent: dict[str, Any] | None = None) -> Path:
    key = _new_start_key(str(worktree), intent or ROOT_INTENT)
    return Path(_write_flow_start_record(str(worktree), key, target_branch))


def _root_checkpoint(worktree: Path) -> str:
    return get_default_checkpoint_path(str(worktree), ROOT_INTENT["slug"])


def test_the_key_resolves_the_worktree_and_keeps_the_rest_as_written(worktree: Path, tmp_path: Path) -> None:
    linked_worktree = tmp_path / "linked"
    linked_worktree.symlink_to(worktree)
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "flow").mkdir(parents=True)
    expected = os.path.join(os.path.realpath(worktree), ".holon", "flow", "checkpoint-recorded-flow.json")

    assert _checkpoint_key(_root_checkpoint(worktree)) == expected
    assert _checkpoint_key(_root_checkpoint(linked_worktree)) == expected
    assert _new_start_key(str(linked_worktree), ROOT_INTENT) == expected

    (worktree / ".holon").symlink_to(elsewhere)
    assert _checkpoint_key(_root_checkpoint(worktree)) == expected


def test_a_checkpoint_outside_the_flow_directory_is_keyed_by_its_resolved_directory(tmp_path: Path) -> None:
    copies = tmp_path / "copies"
    copies.mkdir()
    linked_copies = tmp_path / "linked-copies"
    linked_copies.symlink_to(copies)

    key = _checkpoint_key(str(linked_copies / "copy.json"))

    assert key == os.path.join(os.path.realpath(copies), "copy.json")


def test_a_written_record_reads_back_owner_only_in_its_own_subdirectory(home: Path, worktree: Path) -> None:
    trusted_dir = home / ".holon" / "flow-trust"

    record_file = _written_record(worktree, "release")

    assert _recorded_flow_start(_root_checkpoint(worktree)).target_branch == "release"
    assert record_file.parent == trusted_dir / "flow-starts" == Path(_record_dir_path())
    assert stat.S_IMODE(record_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(record_file.parent.stat().st_mode) == 0o700
    assert [entry.name for entry in trusted_dir.iterdir() if entry.name.endswith(".json")] == []
    assert sorted(json.loads(record_file.read_text())) == ["checkpoint_path", "recorded_at", "target_branch", "version"]


def test_slug_intent_id_and_remote_are_not_part_of_the_key(home: Path, worktree: Path) -> None:
    record_file = _written_record(worktree, "release")
    _git(worktree, "remote", "add", "origin", "https://github.com/acme/widgets.git")
    renamed = {"context": {"target_worktree": str(worktree), "intent_data": {"slug": "other", "branch": "I-9-other"}}}

    record = _recorded_flow_start(_root_checkpoint(worktree), renamed)

    assert (record.target_branch, record.record_file) == ("release", str(record_file))


def test_a_second_write_for_the_same_key_replaces_the_record(home: Path, worktree: Path) -> None:
    first = _written_record(worktree, "release")
    second = _written_record(worktree, "hotfix")

    assert first == second
    assert _recorded_flow_start(_root_checkpoint(worktree)).target_branch == "hotfix"


def test_an_unknown_field_is_ignored(home: Path, worktree: Path) -> None:
    record_file = _written_record(worktree, "release")
    record_file.write_text(json.dumps({**json.loads(record_file.read_text()), "later_fact": [1, 2]}))

    assert _recorded_flow_start(_root_checkpoint(worktree)).target_branch == "release"


def test_no_file_and_no_record_directory_read_as_no_record(home: Path, worktree: Path) -> None:
    assert _recorded_flow_start(_root_checkpoint(worktree)) is None
    _written_record(worktree, "release", {"slug": "another-flow"})
    assert _recorded_flow_start(_root_checkpoint(worktree)) is None


def _with_fields(**changed: Any) -> Callable[[Path], None]:
    def rewrite(record_file: Path) -> None:
        record_file.write_text(json.dumps({**json.loads(record_file.read_text()), **changed}))

    return rewrite


def _without_field(name: str) -> Callable[[Path], None]:
    def rewrite(record_file: Path) -> None:
        kept = {key: value for key, value in json.loads(record_file.read_text()).items() if key != name}
        record_file.write_text(json.dumps(kept))

    return rewrite


def _replaced_by_link(record_file: Path) -> None:
    moved = record_file.with_name("moved-record")
    record_file.rename(moved)
    record_file.symlink_to(moved)


UNREADABLE_RECORDS: dict[str, Callable[[Path], None]] = {
    "wrong version": _with_fields(version=2),
    "missing target branch": _without_field("target_branch"),
    "missing checkpoint path": _without_field("checkpoint_path"),
    "empty target branch": _with_fields(target_branch=""),
    "number as target branch": _with_fields(target_branch=7),
    "list instead of object": lambda record_file: record_file.write_text("[]"),
    "invalid json": lambda record_file: record_file.write_text("{not json"),
    "no text encoding": lambda record_file: record_file.write_bytes(b"\xff\xfe"),
    "group-readable file": lambda record_file: record_file.chmod(0o640),
    "world-readable file": lambda record_file: record_file.chmod(0o604),
    "group-readable directory": lambda record_file: record_file.parent.chmod(0o750),
    "symbolic link": _replaced_by_link,
}


@pytest.mark.parametrize("damage", UNREADABLE_RECORDS.values(), ids=UNREADABLE_RECORDS.keys())
def test_a_record_that_exists_but_cannot_be_trusted_raises_and_names_the_record_file(
    damage: Callable[[Path], None], home: Path, worktree: Path
) -> None:
    record_file = _written_record(worktree, "release")
    damage(record_file)

    with pytest.raises(_FlowStartRecordError, match="cannot be read") as raised:
        _recorded_flow_start(_root_checkpoint(worktree))

    assert str(record_file) in str(raised.value)


def test_a_regular_file_in_place_of_the_record_directory_is_no_missing_record(home: Path, worktree: Path) -> None:
    record_dir = Path(_record_dir_path())
    record_dir.parent.mkdir(parents=True)
    record_dir.write_text("not a directory")
    key = _new_start_key(str(worktree), ROOT_INTENT)

    with pytest.raises(_FlowStartRecordError) as raised:
        _read_flow_start_record(key)
    assert _record_file(key) in str(raised.value)
    with pytest.raises(OSError, match="flow-starts"):
        _write_flow_start_record(str(worktree), key, "release")


def test_a_home_inside_the_worktree_refuses_the_write(worktree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(worktree / "home"))

    with pytest.raises(_TrustedStateLocationError, match="lies in the mounted path"):
        _written_record(worktree)

    assert not (worktree / "home").exists()


def test_a_record_directory_linked_into_the_worktree_refuses_the_write(home: Path, worktree: Path) -> None:
    inside_worktree = worktree / "records"
    inside_worktree.mkdir()
    record_dir = Path(_record_dir_path())
    record_dir.parent.mkdir(parents=True, mode=0o700)
    record_dir.symlink_to(inside_worktree)

    with pytest.raises(_TrustedStateLocationError, match="lies in the mounted path"):
        _written_record(worktree)

    assert list(inside_worktree.iterdir()) == []


def test_a_copy_from_another_place_is_found_under_the_default_path_it_names(
    home: Path, worktree: Path, tmp_path: Path
) -> None:
    record_file = _written_record(worktree, "release")
    copied_checkpoint = str(tmp_path / "copy.json")
    names = {"context": {"target_worktree": str(worktree), "intent_data": dict(ROOT_INTENT)}}

    assert _recorded_flow_start(copied_checkpoint) is None
    assert _recorded_flow_start(copied_checkpoint, names).record_file == str(record_file)


def test_a_part_is_found_under_its_intent_id(home: Path, worktree: Path, tmp_path: Path) -> None:
    part = {"slug": "recorded-flow", "branch": "I-100-recorded-flow--1-part", "parent_intent_id": "I-100-recorded-flow"}
    record_file = _written_record(worktree, "I-100-recorded-flow/P-1/_", part)
    part_checkpoint = get_default_checkpoint_path(str(worktree), "I-100-recorded-flow--1-part")
    names = {"context": {"target_worktree": str(worktree), "intent_data": part}}

    assert _recorded_flow_start(part_checkpoint).record_file == str(record_file)
    assert _recorded_flow_start(str(tmp_path / "copy.json"), names).target_branch == "I-100-recorded-flow/P-1/_"


@pytest.mark.parametrize(
    "checkpoint_data",
    [
        {},
        {"context": []},
        {"context": {"target_worktree": 7, "intent_data": {}}},
        {"context": {"target_worktree": "", "intent_data": {}}},
        {"context": {"target_worktree": "/nowhere", "intent_data": "text"}},
        {"context": {"target_worktree": "/nowhere", "intent_data": {"slug": 7, "branch": ["x"]}}},
    ],
)
def test_names_that_cannot_be_used_give_no_record_and_no_error(
    checkpoint_data: dict[str, Any], home: Path, worktree: Path, tmp_path: Path
) -> None:
    _written_record(worktree, "release")

    assert _recorded_flow_start(str(tmp_path / "copy.json"), checkpoint_data) is None


def test_the_difference_message_names_both_branches_and_both_files(home: Path, worktree: Path) -> None:
    record_file = _written_record(worktree, "release")
    checkpoint = _root_checkpoint(worktree)
    record = _recorded_flow_start(checkpoint)

    message = _target_branch_difference(checkpoint, "main", record)

    assert _target_branch_difference(checkpoint, "release", record) is None
    assert all(named in message for named in ("'main'", "'release'", checkpoint, str(record_file)))
