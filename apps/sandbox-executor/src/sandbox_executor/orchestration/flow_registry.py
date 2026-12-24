from __future__ import annotations

import contextlib
import fcntl
import json
import os
import socket
from collections.abc import Callable, Generator
from dataclasses import asdict, dataclass
from pathlib import Path

from sandbox_executor.orchestration.flow_lease import flow_slot_id, pid_alive
from sandbox_executor.orchestration.flow_scope_match import HOLDS_EVERY_FILE, scope_overlap
from sandbox_executor.touch_set import normalise_touch_path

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
        holder = f"the launch overlaps running flow {record.slug}{issue} (pid {record.pid} on {record.host})"
        return f"{holder}, which holds {', '.join(self.files) or 'the same flow slug'}"


@dataclass(frozen=True)
class UnreadableRecord:
    path: Path
    pid: int | None = None
    host: str | None = None

    @property
    def describe(self) -> str:
        return (
            f"the flow record {self.path} is unreadable and may belong to a running flow; "
            f"remove {self.path} once no flow uses it"
        )


RecordBlocker = RecordOverlap | UnreadableRecord


def _load_payload(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def read_record(path: Path) -> FlowRecord | None:
    try:
        raw = _load_payload(path)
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


def _unreadable_record(path: Path) -> UnreadableRecord:
    try:
        raw = _load_payload(path)
    except (OSError, json.JSONDecodeError, ValueError):
        return UnreadableRecord(path)
    fields = raw if isinstance(raw, dict) else {}
    pid, host = fields.get("pid"), fields.get("host")
    known_pid = pid if isinstance(pid, int) and not isinstance(pid, bool) else None
    return UnreadableRecord(path, known_pid, host if isinstance(host, str) else None)


def read_entry(path: Path) -> FlowRecord | UnreadableRecord | None:
    if (record := read_record(path)) is not None:
        return record
    # why: a record released between the listing and the read is gone, not unreadable
    return _unreadable_record(path) if path.exists() else None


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
        return [entry for entry in self._live_entries() if isinstance(entry, FlowRecord)]

    def live_scope_entries(self) -> frozenset[str]:
        entries = self._live_entries()
        held = {
            normalise_touch_path(path) for entry in entries if isinstance(entry, FlowRecord) for path in entry.scope
        }
        # why: an unreadable record may belong to a running flow whose scope is unknown, so it holds every file
        if any(isinstance(entry, UnreadableRecord) for entry in entries):
            held.add(HOLDS_EVERY_FILE)
        return frozenset(held)

    def claim(self, record: FlowRecord, *, refuse_overlap: bool) -> list[RecordBlocker]:
        with registry_lock(self.directory):
            self._sweep_dead_records()
            if same_slug := self._live_same_slug_of_another_process(record):
                return [same_slug]
            blockers = self._blockers(record)
            if blockers and refuse_overlap:
                return blockers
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

    def _is_live(self, entry: FlowRecord | UnreadableRecord) -> bool:
        if entry.host != self.host or entry.pid is None:
            return True
        return self._alive(entry.pid)

    def _records(self) -> list[tuple[Path, FlowRecord | UnreadableRecord]]:
        if not self.directory.is_dir():
            return []
        found: list[tuple[Path, FlowRecord | UnreadableRecord]] = []
        for path in sorted(self.directory.glob(f"*{RECORD_SUFFIX}")):
            if (entry := read_entry(path)) is not None:
                found.append((path, entry))
        return found

    def _live_entries(self) -> list[FlowRecord | UnreadableRecord]:
        return [entry for _path, entry in self._records() if self._is_live(entry)]

    def _sweep_dead_records(self) -> None:
        for path, entry in self._records():
            if not self._is_live(entry):
                path.unlink(missing_ok=True)

    def _live_same_slug_of_another_process(self, record: FlowRecord) -> RecordOverlap | None:
        current = read_record(self.record_path(record.slug))
        if current is None or (current.pid, current.host) == (record.pid, record.host) or not self._is_live(current):
            return None
        return RecordOverlap(current, current.scope)

    def _blockers(self, record: FlowRecord) -> list[RecordBlocker]:
        blockers: list[RecordBlocker] = []
        for other in self._live_entries():
            if isinstance(other, UnreadableRecord):
                blockers.append(other)
            elif other.slug != record.slug and (files := scope_overlap(record.scope, other.scope)):
                blockers.append(RecordOverlap(other, tuple(files)))
        return blockers

    def _write(self, record: FlowRecord) -> None:
        path = self.record_path(record.slug)
        staged = path.with_name(f".{path.name}.{os.getpid()}.staging")
        try:
            staged.write_text(json.dumps(record.to_dict()), encoding="utf-8")
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)
