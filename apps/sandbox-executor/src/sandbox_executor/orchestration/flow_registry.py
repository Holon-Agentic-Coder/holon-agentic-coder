from __future__ import annotations

import contextlib
import fcntl
import json
import os
import socket
from collections.abc import Callable, Generator, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from sandbox_executor.orchestration.flow_lease import flow_slot_id, pid_alive
from sandbox_executor.touch_set import TouchSet, TouchSetEntry, is_literal_entry, normalise_touch_path
from sandbox_executor.touch_set_overlap import declared_overlap

# why: the suffix never matches the lease glob *.lease.json, so the lease listing ignores the records beside it
RECORD_SUFFIX = ".flow-record.json"
REGISTRY_LOCK_NAME = ".flow-registry.lock"


@dataclass(frozen=True)
class FlowRecord:
    slug: str
    issue: str
    pid: int
    host: str
    worktree: str
    intent_path: str
    scope: tuple[str, ...]
    recorded_at: float

    def to_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["scope"] = list(self.scope)
        return data


@dataclass(frozen=True)
class RecordOverlap:
    record: FlowRecord
    files: tuple[str, ...]

    @property
    def describe(self) -> str:
        record = self.record
        issue = f" for {record.issue}" if record.issue else ""
        holder = f"running flow {record.slug}{issue} (pid {record.pid} on {record.host})"
        return f"{holder} holds {', '.join(self.files)}"


def read_record(path: Path) -> FlowRecord | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        scope = raw["scope"]
        if not isinstance(scope, list):
            return None
        return FlowRecord(
            slug=str(raw["slug"]),
            issue=str(raw["issue"]),
            pid=int(raw["pid"]),
            host=str(raw["host"]),
            worktree=str(raw["worktree"]),
            intent_path=str(raw["intent_path"]),
            scope=tuple(str(entry) for entry in scope),
            recorded_at=float(raw["recorded_at"]),
        )
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        return None


def scope_overlap(own: Sequence[str], other: Sequence[str]) -> list[str]:
    own_set, other_set = (
        TouchSet(tuple(TouchSetEntry(normalise_touch_path(path)) for path in scope)) for scope in (own, other)
    )
    # why: the base branch is not listed; the literal paths of both sides are the files a glob entry can match
    literal_paths = frozenset(entry.path for entry in (*own_set.entries, *other_set.entries) if is_literal_entry(entry))
    return declared_overlap(own_set, other_set, literal_paths)


@contextlib.contextmanager
def registry_lock(directory: Path) -> Generator[None]:
    directory.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(directory / REGISTRY_LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        # why: a dead holder releases the flock with its descriptor, so no stale lock can block later launches
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


class FlowRegistry:
    def __init__(
        self,
        directory: str | Path,
        *,
        host: str | None = None,
        alive: Callable[[int], bool] | None = None,
    ) -> None:
        self.directory = Path(directory)
        self.host = host or socket.gethostname()
        self._alive = alive or pid_alive

    def record_path(self, slug: str) -> Path:
        directory = self.directory.resolve()
        path = directory / f"{flow_slot_id(slug)}{RECORD_SUFFIX}"
        if path.resolve().parent != directory:
            raise ValueError(f"flow slug {slug!r} resolves outside the flow registry")
        return path

    def live_records(self) -> list[FlowRecord]:
        return [record for _path, record in self._records() if self._is_live(record)]

    def live_files(self) -> frozenset[str]:
        entries = [TouchSetEntry(normalise_touch_path(path)) for record in self.live_records() for path in record.scope]
        return frozenset(entry.path for entry in entries if is_literal_entry(entry))

    def claim(self, record: FlowRecord, *, refuse_overlap: bool) -> list[RecordOverlap]:
        with registry_lock(self.directory):
            self._sweep_dead_records()
            overlaps = self._overlaps(record)
            if overlaps and refuse_overlap:
                return overlaps
            self._write(record)
        return []

    def release(self, record: FlowRecord) -> bool:
        with registry_lock(self.directory):
            path = self.record_path(record.slug)
            current = read_record(path)
            if current is None or (current.pid, current.host) != (record.pid, record.host):
                return False
            path.unlink(missing_ok=True)
        return True

    def _is_live(self, record: FlowRecord) -> bool:
        if record.host != self.host:
            return True
        return self._alive(record.pid)

    def _records(self) -> list[tuple[Path, FlowRecord]]:
        if not self.directory.is_dir():
            return []
        found: list[tuple[Path, FlowRecord]] = []
        for path in sorted(self.directory.glob(f"*{RECORD_SUFFIX}")):
            if (record := read_record(path)) is not None:
                found.append((path, record))
        return found

    def _sweep_dead_records(self) -> None:
        for path, record in self._records():
            if not self._is_live(record):
                path.unlink(missing_ok=True)

    def _overlaps(self, record: FlowRecord) -> list[RecordOverlap]:
        overlaps: list[RecordOverlap] = []
        for other in self.live_records():
            if other.slug == record.slug:
                continue
            if files := scope_overlap(record.scope, other.scope):
                overlaps.append(RecordOverlap(other, tuple(files)))
        return overlaps

    def _write(self, record: FlowRecord) -> None:
        path = self.record_path(record.slug)
        staged = path.with_name(f".{path.name}.{os.getpid()}.staging")
        try:
            staged.write_text(json.dumps(record.to_dict()), encoding="utf-8")
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)
