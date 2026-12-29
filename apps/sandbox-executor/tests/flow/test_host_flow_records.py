from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from pathlib import Path

import pytest
from sandbox_executor.flow.host_flow_records import (
    _HostRecord,
    _HostRecordError,
    _merge_record,
    _split_record,
)

from tests.flow.helpers import _git

PLAN = "I-100-recorded/P-200-A-B"
PARTS = (f"{PLAN}--301-first/_", f"{PLAN}--302-second/_")
MERGE = "c" * 40
RESOLVED = ("src/app.py", "tests/test_app.py")
SPLIT_KIND, MERGE_KIND = "split", "merge"
LISTED = {SPLIT_KIND: PARTS, MERGE_KIND: RESOLVED}
SUBJECT_FIELDS = {SPLIT_KIND: "plan_branch", MERGE_KIND: "merge_commit"}
SUBDIRS = {SPLIT_KIND: "flow-splits", MERGE_KIND: "flow-merges"}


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


def _record(kind: str, worktree: Path) -> _HostRecord:
    return _split_record(str(worktree), f"{PLAN}/_") if kind == SPLIT_KIND else _merge_record(str(worktree), MERGE)


def _record_dir(home: Path, kind: str) -> Path:
    return home / ".holon" / "flow-trust" / SUBDIRS[kind]


def _written_file(kind: str, home: Path, worktree: Path) -> Path:
    _record(kind, worktree).write(LISTED[kind])
    (record_file,) = _record_dir(home, kind).iterdir()
    return record_file


def _refusal(attempt: Callable[[], object], kind: str, home: Path) -> str:
    with pytest.raises(_HostRecordError) as raised:
        attempt()
    message = str(raised.value)
    assert (PLAN if kind == SPLIT_KIND else MERGE) in message
    assert "flow-trust" not in message
    assert str(home) not in message
    return message


@pytest.mark.parametrize("kind", LISTED)
def test_a_written_record_reads_back_owner_only_in_its_own_subdirectory(kind: str, home: Path, worktree: Path) -> None:
    record_file = _written_file(kind, home, worktree)
    data = json.loads(record_file.read_text())

    subject_field = SUBJECT_FIELDS[kind]
    listed_field = "intent_branches" if kind == SPLIT_KIND else "resolved_paths"
    assert set(data) == {"version", subject_field, listed_field, "recorded_at"}
    assert (data["version"], data[subject_field]) == (1, PLAN if kind == SPLIT_KIND else MERGE)
    assert tuple(data[listed_field]) == LISTED[kind]
    assert stat.S_IMODE(record_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(record_file.parent.stat().st_mode) == 0o700
    assert _record(kind, worktree).read() == LISTED[kind]


def test_a_split_is_found_by_the_bare_plan_branch_and_the_resolved_worktree(
    home: Path, worktree: Path, tmp_path: Path
) -> None:
    linked = tmp_path / "linked"
    linked.symlink_to(worktree)
    _split_record(str(worktree), f"{PLAN}/_").write(PARTS)

    assert _split_record(str(linked), PLAN).read() == PARTS
    assert _split_record(str(worktree), f"{PLAN}9/_").read() is None
    assert _split_record(str(tmp_path), PLAN).read() is None


def test_a_second_split_record_of_the_same_plan_branch_replaces_the_first(home: Path, worktree: Path) -> None:
    _written_file(SPLIT_KIND, home, worktree)
    _split_record(str(worktree), PLAN).write([f"{PLAN}--401-first/_"])

    assert len(list(_record_dir(home, SPLIT_KIND).iterdir())) == 1
    assert _split_record(str(worktree), PLAN).read() == (f"{PLAN}--401-first/_",)


@pytest.mark.parametrize("kind", LISTED)
def test_a_looser_record_directory_is_made_owner_only_by_the_next_write(kind: str, home: Path, worktree: Path) -> None:
    record_file = _written_file(kind, home, worktree)
    record_file.parent.chmod(0o755)
    _record(kind, worktree).write(LISTED[kind])

    assert stat.S_IMODE(record_file.parent.stat().st_mode) == 0o700


@pytest.mark.parametrize("kind", LISTED)
def test_only_a_record_that_does_not_exist_reads_as_none(kind: str, home: Path, worktree: Path) -> None:
    assert _record(kind, worktree).read() is None
    assert not (home / ".holon").exists()


def _changed(**fields: object) -> Callable[[Path], object]:
    def change(record_file: Path) -> None:
        data = json.loads(record_file.read_text())
        subject = "plan_branch" if "plan_branch" in data else "merge_commit"
        listed = "intent_branches" if "intent_branches" in data else "resolved_paths"
        names = {"subject": subject, "listed": listed}
        record_file.write_text(json.dumps({**data, **{names.get(key, key): value for key, value in fields.items()}}))

    return change


def _replaced_by_a_dangling_link(record_file: Path) -> None:
    record_file.unlink()
    record_file.symlink_to(record_file.with_name("gone"))


def _replaced_by_a_directory(record_file: Path) -> None:
    record_file.unlink()
    record_file.mkdir(mode=0o700)


UNREADABLE_RECORDS: dict[str, tuple[Callable[[Path], object], str]] = {
    "invalid json": (lambda file: file.write_text("{not json"), "no valid JSON"),
    "no text encoding": (lambda file: file.write_bytes(b"\xff\xfe"), "no valid JSON"),
    "list instead of object": (lambda file: file.write_text("[]"), "no JSON object"),
    "wrong version": (_changed(version=2), "version"),
    "true as version": (_changed(version=True), "version"),
    "another subject": (_changed(subject="another"), "is another one"),
    "number as subject": (_changed(subject=7), "is another one"),
    "text instead of a list": (_changed(listed="src/app.py"), "no list of non-empty texts"),
    "number in the list": (_changed(listed=["src/app.py", 7]), "no list of non-empty texts"),
    "empty text in the list": (_changed(listed=[""]), "no list of non-empty texts"),
    "group-readable file": (lambda file: file.chmod(0o640), "permission bits"),
    "world-readable file": (lambda file: file.chmod(0o604), "permission bits"),
    "group-readable directory": (lambda file: file.parent.chmod(0o750), "permission bits"),
    "dangling link": (_replaced_by_a_dangling_link, "no regular file"),
    "directory": (_replaced_by_a_directory, "no regular file"),
}


@pytest.mark.parametrize("kind", LISTED)
@pytest.mark.parametrize(("damage", "cause"), UNREADABLE_RECORDS.values(), ids=UNREADABLE_RECORDS.keys())
def test_a_record_that_exists_but_cannot_be_read_raises_with_the_cause_and_no_path(
    damage: Callable[[Path], object], cause: str, kind: str, home: Path, worktree: Path
) -> None:
    damage(_written_file(kind, home, worktree))

    message = _refusal(_record(kind, worktree).read, kind, home)

    assert "cannot be read" in message
    assert cause in message


@pytest.mark.parametrize("kind", LISTED)
def test_a_file_in_place_of_the_record_directory_refuses_both_directions(kind: str, home: Path, worktree: Path) -> None:
    record_dir = _record_dir(home, kind)
    record_dir.parent.mkdir(parents=True, mode=0o700)
    record_dir.write_text("not a directory")
    record = _record(kind, worktree)

    assert "cannot be read: Not a directory" in _refusal(record.read, kind, home)
    assert "cannot be written: " in _refusal(lambda: record.write(LISTED[kind]), kind, home)


@pytest.mark.parametrize("kind", LISTED)
def test_a_home_inside_the_worktree_refuses_both_directions(
    kind: str, home: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record, inside = _record(kind, worktree), worktree / "home"
    record_file = _written_file(kind, home, worktree)
    monkeypatch.setenv("HOME", str(inside))

    assert "not outside every mounted path" in _refusal(lambda: record.write(LISTED[kind]), kind, inside)
    assert not inside.exists()
    planted = _record_dir(inside, kind) / record_file.name
    planted.parent.mkdir(parents=True, mode=0o700)
    os.replace(record_file, planted)
    assert "not outside every mounted path" in _refusal(record.read, kind, inside)
