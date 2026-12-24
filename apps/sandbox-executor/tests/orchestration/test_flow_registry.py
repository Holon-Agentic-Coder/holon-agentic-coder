from __future__ import annotations

import contextlib
import functools
import json
import os
from collections.abc import Generator
from pathlib import Path

import pytest
from sandbox_executor.orchestration import flow_registry
from sandbox_executor.orchestration.flow_lease import (
    FlowLeaseRequest,
    claim_flow_lease,
    live_flow_count,
)
from sandbox_executor.orchestration.flow_registry import (
    RECORD_SUFFIX,
    FlowRecord,
    FlowRegistry,
    RecordOverlap,
    UnreadableRecord,
    read_record,
)
from sandbox_executor.orchestration.flow_scope_match import HOLDS_EVERY_FILE, scope_overlap
from sandbox_executor.orchestration.slot_keeper import active_leases

_HOST = "host-a"
_LIVE_PID = 4242
_DEAD_PID = 4343


def _alive(pid: int) -> bool:
    return pid != _DEAD_PID


_registry = functools.partial(FlowRegistry, host=_HOST, alive=_alive)


def _record(slug: str, *scope: str, pid: int = _LIVE_PID, host: str = _HOST) -> FlowRecord:
    return FlowRecord(
        slug=slug,
        issue="acme/repo#7",
        pid=pid,
        host=host,
        worktree=f"/work/{slug}",
        intent_path=f"intents/{slug}.json",
        scope=scope,
        recorded_at=1000.0,
    )


def test_a_claim_writes_every_field_of_the_record(tmp_path: Path) -> None:
    record = _record("alpha", "src/a.py", "src/b.py")
    assert _registry(tmp_path).claim(record, refuse_overlap=True) == []
    path = tmp_path / f"flow-alpha{RECORD_SUFFIX}"
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "slug": "alpha",
        "issue": "acme/repo#7",
        "pid": _LIVE_PID,
        "host": _HOST,
        "worktree": "/work/alpha",
        "intent_path": "intents/alpha.json",
        "scope": ["src/a.py", "src/b.py"],
        "recorded_at": 1000.0,
    }
    assert read_record(path) == record


def test_the_lease_listing_ignores_records_beside_the_leases(tmp_path: Path) -> None:
    claim_flow_lease(tmp_path, FlowLeaseRequest("alpha", "hosted", 8, _HOST, os.getpid()))
    _registry(tmp_path).claim(_record("alpha", "src/a.py"), refuse_overlap=True)
    assert [lease.slot_id for lease in active_leases(tmp_path)] == ["flow-alpha"]
    assert live_flow_count(tmp_path, host=_HOST) == 1


def test_an_overlapping_claim_is_refused_and_names_the_flow_and_files(tmp_path: Path) -> None:
    _registry(tmp_path).claim(_record("alpha", "src/a.py", "src/b.py"), refuse_overlap=True)
    (overlap,) = _registry(tmp_path).claim(_record("beta", "src/b.py", "src/c.py"), refuse_overlap=True)
    assert isinstance(overlap, RecordOverlap)
    assert overlap.record.slug == "alpha"
    assert overlap.files == ("src/b.py",)
    assert "alpha" in overlap.describe
    assert "acme/repo#7" in overlap.describe
    assert f"pid {_LIVE_PID} on {_HOST}" in overlap.describe
    assert "src/b.py" in overlap.describe
    assert not (tmp_path / f"flow-beta{RECORD_SUFFIX}").exists()


def test_a_claim_without_overlap_is_written(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    registry.claim(_record("alpha", "src/a.py"), refuse_overlap=True)
    assert registry.claim(_record("beta", "src/c.py"), refuse_overlap=True) == []
    assert sorted(record.slug for record in registry.live_records()) == ["alpha", "beta"]


def test_an_admitted_overlap_is_written_despite_the_overlap(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    registry.claim(_record("alpha", "src/a.py"), refuse_overlap=True)
    assert registry.claim(_record("beta", "src/a.py"), refuse_overlap=False) == []
    assert sorted(record.slug for record in registry.live_records()) == ["alpha", "beta"]


@pytest.mark.parametrize(
    ("own", "other", "expected"),
    [
        (("src/a.py",), ("src/a.py",), ["src/a.py"]),
        (("./src/a.py",), ("src/a.py",), ["src/a.py"]),
        (("src/*.py",), ("src/a.py", "docs/x.md"), ["src/*.py", "src/a.py"]),
        (("src/a.py",), ("src/**",), ["src/**", "src/a.py"]),
        (("src/",), ("src/deep/a.py",), ["src/", "src/deep/a.py"]),
        (("src/pkg",), ("src/pkg/",), ["src/pkg", "src/pkg/"]),
        (("src/*.py",), ("src/*.py",), ["src/*.py"]),
        (("src/pkg/*.py",), ("src/",), ["src/", "src/pkg/*.py"]),
        (("src/a.py",), ("src/b.py",), []),
        ((), ("src/a.py",), []),
    ],
)
def test_scope_overlap_covers_exact_glob_and_directory_entries(
    own: tuple[str, ...], other: tuple[str, ...], expected: list[str]
) -> None:
    assert scope_overlap(own, other) == expected


def test_a_dead_pid_on_this_host_is_ignored_and_swept_by_the_next_claim(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    registry.claim(_record("alpha", "src/a.py", pid=_DEAD_PID), refuse_overlap=True)
    assert registry.live_records() == []
    assert registry.live_scope_entries() == frozenset()
    assert registry.claim(_record("beta", "src/a.py"), refuse_overlap=True) == []
    assert not (tmp_path / f"flow-alpha{RECORD_SUFFIX}").exists()


def test_a_record_from_another_host_stays_live_whatever_its_pid(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    registry.claim(_record("alpha", "src/a.py", pid=_DEAD_PID, host="host-b"), refuse_overlap=True)
    assert [record.slug for record in registry.live_records()] == ["alpha"]
    (overlap,) = registry.claim(_record("beta", "src/a.py"), refuse_overlap=True)
    assert isinstance(overlap, RecordOverlap)
    assert overlap.record.host == "host-b"


def test_directory_and_glob_scoped_records_hold_back_the_files_they_cover(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    registry.claim(_record("alpha", "./src/a.py", "src/*.md", "docs/"), refuse_overlap=True)
    assert registry.live_scope_entries() == frozenset({"src/a.py", "src/*.md", "docs/"})
    (overlap,) = registry.claim(_record("beta", "docs/guide/x.md"), refuse_overlap=True)
    assert isinstance(overlap, RecordOverlap)
    assert overlap.files == ("docs/", "docs/guide/x.md")
    (glob_overlap,) = registry.claim(_record("gamma", "src/notes.md"), refuse_overlap=True)
    assert isinstance(glob_overlap, RecordOverlap)
    assert glob_overlap.files == ("src/*.md", "src/notes.md")


def test_release_removes_only_the_record_of_the_same_process(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    registry.claim(_record("alpha", "src/a.py"), refuse_overlap=True)
    assert registry.release(_record("alpha", "src/a.py", pid=_LIVE_PID + 1)) is False
    assert [record.slug for record in registry.live_records()] == ["alpha"]
    assert registry.release(_record("alpha", "src/a.py")) is True
    assert registry.live_records() == []
    assert registry.release(_record("alpha", "src/a.py")) is False


def test_two_handles_claiming_overlapping_scopes_admit_exactly_one(tmp_path: Path) -> None:
    first, second = _registry(tmp_path), _registry(tmp_path)
    outcomes = [
        first.claim(_record("alpha", "src/a.py"), refuse_overlap=True),
        second.claim(_record("beta", "src/a.py"), refuse_overlap=True),
    ]
    assert [bool(overlaps) for overlaps in outcomes] == [False, True]
    assert [record.slug for record in first.live_records()] == ["alpha"]


def test_the_overlap_read_and_the_record_write_share_one_lock_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    registry = _registry(tmp_path)
    real_records = registry._records

    def recording_records() -> list[tuple[Path, FlowRecord]]:
        events.append("read")
        return real_records()

    @contextlib.contextmanager
    def recording_lock(directory: Path) -> Generator[None]:
        events.append("lock")
        directory.mkdir(parents=True, exist_ok=True)
        yield
        events.append(f"unlock written={(directory / f'flow-alpha{RECORD_SUFFIX}').exists()}")

    monkeypatch.setattr(flow_registry, "registry_lock", recording_lock)
    monkeypatch.setattr(registry, "_records", recording_records)
    registry.claim(_record("alpha", "src/a.py"), refuse_overlap=True)
    assert events[0] == "lock"
    assert events[-1] == "unlock written=True"
    assert events.count("lock") == 1
    assert "read" in events[1:-1]


def _write_corrupt_record(directory: Path, payload: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"flow-broken{RECORD_SUFFIX}"
    path.write_text(payload, encoding="utf-8")
    return path


def test_a_corrupt_record_of_a_live_pid_blocks_a_fresh_claim_naming_the_file(tmp_path: Path) -> None:
    path = _write_corrupt_record(tmp_path, json.dumps({"slug": "broken", "pid": _LIVE_PID, "host": _HOST}))
    registry = _registry(tmp_path)
    (blocker,) = registry.claim(_record("beta", "docs/unrelated.md"), refuse_overlap=True)
    assert blocker == UnreadableRecord(path, _LIVE_PID, _HOST)
    assert f"remove {path} once no flow uses it" in blocker.describe
    assert not (tmp_path / f"flow-beta{RECORD_SUFFIX}").exists()
    assert registry.live_scope_entries() == frozenset({HOLDS_EVERY_FILE})
    assert path.exists()


@pytest.mark.parametrize("payload", ["[1, 2]", '{"slug": "x"}', '{"pid": 4343', '{"pid": 4343, "host": "host-b"}'])
def test_a_corrupt_record_whose_process_is_undeterminable_blocks_a_fresh_claim(tmp_path: Path, payload: str) -> None:
    path = _write_corrupt_record(tmp_path, payload)
    (blocker,) = _registry(tmp_path).claim(_record("beta", "src/a.py"), refuse_overlap=True)
    assert isinstance(blocker, UnreadableRecord)
    assert blocker.path == path
    assert path.exists()


def test_a_corrupt_record_of_a_dead_pid_is_swept_and_blocks_nothing(tmp_path: Path) -> None:
    path = _write_corrupt_record(tmp_path, json.dumps({"slug": "broken", "pid": _DEAD_PID, "host": _HOST}))
    registry = _registry(tmp_path)
    assert registry.live_scope_entries() == frozenset()
    assert registry.claim(_record("beta", "src/a.py"), refuse_overlap=True) == []
    assert not path.exists()


def test_an_admitted_claim_is_written_despite_a_corrupt_record(tmp_path: Path) -> None:
    _write_corrupt_record(tmp_path, "{")
    assert _registry(tmp_path).claim(_record("beta", "src/a.py"), refuse_overlap=False) == []
    assert (tmp_path / f"flow-beta{RECORD_SUFFIX}").exists()


@pytest.mark.parametrize("refuse_overlap", [True, False])
def test_a_same_slug_claim_never_overwrites_a_live_other_process_record(tmp_path: Path, refuse_overlap: bool) -> None:
    registry = _registry(tmp_path)
    registry.claim(_record("alpha", "src/a.py"), refuse_overlap=True)
    path = tmp_path / f"flow-alpha{RECORD_SUFFIX}"
    before = path.read_bytes()
    (overlap,) = registry.claim(_record("alpha", "docs/b.md", pid=_LIVE_PID + 1), refuse_overlap=refuse_overlap)
    assert isinstance(overlap, RecordOverlap)
    assert overlap.record.pid == _LIVE_PID
    assert path.read_bytes() == before
    assert registry.release(_record("alpha", "docs/b.md", pid=_LIVE_PID + 1)) is False
    assert path.read_bytes() == before


def test_a_same_slug_record_of_the_same_process_is_rewritten(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    registry.claim(_record("alpha", "src/a.py"), refuse_overlap=True)
    assert registry.claim(_record("alpha", "src/b.py"), refuse_overlap=True) == []
    assert [record.scope for record in registry.live_records()] == [("src/b.py",)]


def test_an_unscoped_record_is_written_and_blocks_no_claim(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    assert registry.claim(_record("alpha"), refuse_overlap=True) == []
    assert [record.slug for record in registry.live_records()] == ["alpha"]
    assert registry.live_scope_entries() == frozenset()
    assert registry.claim(_record("beta", "src/a.py"), refuse_overlap=True) == []
    assert registry.claim(_record("gamma"), refuse_overlap=True) == []
