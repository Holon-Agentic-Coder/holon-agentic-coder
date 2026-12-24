from __future__ import annotations

import contextlib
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
    read_record,
    scope_overlap,
)
from sandbox_executor.orchestration.slot_keeper import active_leases

_HOST = "host-a"
_LIVE_PID = 4242
_DEAD_PID = 4343


def _alive(pid: int) -> bool:
    return pid != _DEAD_PID


def _registry(directory: Path, host: str = _HOST) -> FlowRegistry:
    return FlowRegistry(directory, host=host, alive=_alive)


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
        (("src/*.py",), ("src/a.py", "docs/x.md"), ["src/a.py"]),
        (("src/a.py",), ("src/**",), ["src/a.py"]),
        (("src/",), ("src/deep/a.py",), ["src/deep/a.py"]),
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
    assert registry.live_files() == frozenset()
    assert registry.claim(_record("beta", "src/a.py"), refuse_overlap=True) == []
    assert not (tmp_path / f"flow-alpha{RECORD_SUFFIX}").exists()


def test_a_record_from_another_host_stays_live_whatever_its_pid(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    registry.claim(_record("alpha", "src/a.py", pid=_DEAD_PID, host="host-b"), refuse_overlap=True)
    assert [record.slug for record in registry.live_records()] == ["alpha"]
    (overlap,) = registry.claim(_record("beta", "src/a.py"), refuse_overlap=True)
    assert overlap.record.host == "host-b"


def test_live_files_holds_only_literal_paths(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    registry.claim(_record("alpha", "src/a.py", "src/*.md", "docs/"), refuse_overlap=True)
    assert registry.live_files() == frozenset({"src/a.py"})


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


def test_an_unreadable_record_is_ignored(tmp_path: Path) -> None:
    (tmp_path / f"flow-broken{RECORD_SUFFIX}").write_text("[1, 2]", encoding="utf-8")
    (tmp_path / f"flow-partial{RECORD_SUFFIX}").write_text('{"slug": "x"}', encoding="utf-8")
    assert _registry(tmp_path).live_records() == []
