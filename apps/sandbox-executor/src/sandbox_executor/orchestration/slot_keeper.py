from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.flow_scope_match import scope_holds

DEFAULT_LEASE_TTL_SECONDS = 3600.0
_LAUNCH_OWNER = "slot-keeper"
# why: a slot_id becomes a lease filename, so only a plain token may reach the path; anything else is rejected
_SAFE_SLOT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


@dataclass(frozen=True)
class SlotLease:
    slot_id: str
    owner: str
    acquired_at: float
    expires_at: float
    # why: the claimed files travel in the lease payload so a host without the queue entry still sees the overlap
    files: tuple[str, ...] = ()

    def is_expired(self, now: float) -> bool:
        return now >= self.expires_at

    def to_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["files"] = list(self.files)
        return data


@dataclass(frozen=True)
class SlotQueueItem:
    slot_id: str
    files: tuple[str, ...] = ()


@dataclass(frozen=True)
class SlotCapacity:
    # why: ruff PLR0913 caps functions at 5 parameters, so the concurrency window travels as one value
    cap: int
    active_count: int = 0
    # why: files running flows hold narrow the window as the cap does; a new parameter would exceed ruff PLR0913
    held_files: frozenset[str] = frozenset()


@dataclass(frozen=True)
class SlotLaunchOutcome:
    slot_id: str
    status: str
    detail: str = ""

    def to_dict(self) -> dict[str, object]:
        return {"slot_id": self.slot_id, "status": self.status, "detail": self.detail}


def _validate_slot_id(slot_id: str) -> None:
    if not _SAFE_SLOT_ID.fullmatch(slot_id):
        raise ValueError(f"slot_id must be a plain token of letters, digits, '.', '_' or '-': {slot_id!r}")


def _lease_path(lease_dir: Path, slot_id: str) -> Path:
    _validate_slot_id(slot_id)
    directory = lease_dir.resolve()
    path = directory / f"{slot_id}.lease.json"
    # why: defensive check that the tokenised slot_id can never resolve outside the lease directory
    if path.resolve().parent != directory:
        raise ValueError(f"slot_id {slot_id!r} resolves outside the lease directory")
    return path


def _read_lease(path: Path) -> SlotLease | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    # why: a valid-JSON lease file that is not an object still counts as held instead of crashing the reader
    if not isinstance(raw, dict):
        return None
    try:
        files = raw.get("files", [])
        return SlotLease(
            slot_id=str(raw["slot_id"]),
            owner=str(raw["owner"]),
            acquired_at=float(raw["acquired_at"]),
            expires_at=float(raw["expires_at"]),
            files=tuple(str(entry) for entry in files) if isinstance(files, list) else (),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _read_lease_with_stamp(path: Path) -> tuple[SlotLease | None, tuple[int, int] | None]:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None, None
    # why: the identity stamp is captured before the read so a concurrent replacement is always detected
    return _read_lease(path), (stat.st_ino, stat.st_mtime_ns)


def claim_card_lease(
    lease_dir: str | Path,
    item: SlotQueueItem,
    owner: str,
    *,
    ttl_seconds: float = DEFAULT_LEASE_TTL_SECONDS,
    now: float | None = None,
) -> SlotLease | None:
    # why: ruff PLR0913 caps functions at 5 parameters, so the claimed slot travels as its queue item
    directory = Path(lease_dir)
    path = _lease_path(directory, item.slot_id)
    moment = time.time() if now is None else now
    directory.mkdir(parents=True, exist_ok=True)
    existing, stamp = _read_lease_with_stamp(path)
    if existing is not None and not existing.is_expired(moment):
        return None
    if existing is None and stamp is not None:
        # why: an existing-but-unreadable lease may be mid-write by a live claimant, so it counts as held
        return None
    if stamp is not None:
        # why: reclaim only when the on-disk lease is unchanged since it was observed
        # why: a second host's freshly reclaimed lease is never unlinked by a stale reader
        try:
            current = path.stat()
        except OSError:
            current = None
        if current is not None:
            if (current.st_ino, current.st_mtime_ns) != stamp:
                return None
            path.unlink(missing_ok=True)
    lease = SlotLease(
        slot_id=item.slot_id,
        owner=owner,
        acquired_at=moment,
        expires_at=moment + ttl_seconds,
        files=tuple(item.files),
    )
    staged = path.with_name(f".{path.name}.{os.getpid()}.staging")
    try:
        staged.write_text(json.dumps(lease.to_dict()), encoding="utf-8")
        # why: link publishes the fully written lease atomically and fails instead of clobbering
        # why: a concurrent claimant, so no host ever observes a partially written lease file
        os.link(staged, path)
    except OSError:
        return None
    finally:
        staged.unlink(missing_ok=True)
    return lease


def release_card_lease(lease_dir: str | Path, slot_id: str) -> bool:
    path = _lease_path(Path(lease_dir), slot_id)
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def active_leases(lease_dir: str | Path, *, now: float | None = None) -> list[SlotLease]:
    directory = Path(lease_dir)
    if not directory.is_dir():
        return []
    moment = time.time() if now is None else now
    leases: list[SlotLease] = []
    for path in sorted(directory.glob("*.lease.json")):
        lease = _read_lease(path)
        if lease is not None and not lease.is_expired(moment):
            leases.append(lease)
    return leases


def _attempt_launch(item: SlotQueueItem, launcher_fn: Callable[[SlotQueueItem], Any]) -> SlotLaunchOutcome:
    try:
        launched = launcher_fn(item)
    except (OSError, RuntimeError, ValueError) as exc:
        return SlotLaunchOutcome(item.slot_id, "failed", f"{type(exc).__name__}: {exc}")
    # why: a launcher reporting a non-zero exit code did not start the flow, so the slot is a failure, not a launch
    if isinstance(launched, int) and not isinstance(launched, bool) and launched != 0:
        return SlotLaunchOutcome(item.slot_id, "failed", f"launcher exited with code {launched}")
    # why: a failed launch keeps its lease so a broken slot is not relaunched on every poll; the TTL reclaims it
    return SlotLaunchOutcome(item.slot_id, "launched")


@dataclass
class _ScheduleState:
    capacity: SlotCapacity
    lease_dir: Path
    launcher_fn: Callable[[SlotQueueItem], Any]
    now: float
    claimed: set[str]
    claimed_files: set[str]
    active: int

    def schedule(self, item: SlotQueueItem) -> SlotLaunchOutcome:
        if item.slot_id in self.claimed:
            return SlotLaunchOutcome(item.slot_id, "skipped_leased")
        if self.active >= self.capacity.cap:
            return SlotLaunchOutcome(item.slot_id, "skipped_cap")
        if scope_holds(self.claimed_files, item.files):
            return SlotLaunchOutcome(item.slot_id, "skipped_overlap")
        lease = claim_card_lease(self.lease_dir, item, _LAUNCH_OWNER, now=self.now)
        if lease is None:
            return SlotLaunchOutcome(item.slot_id, "skipped_leased")
        self.claimed.add(item.slot_id)
        self.claimed_files.update(item.files)
        self.active += 1
        return _attempt_launch(item, self.launcher_fn)


def schedule_ready_slots(
    queue: Sequence[SlotQueueItem],
    *,
    capacity: SlotCapacity,
    lease_dir: str | Path,
    launcher_fn: Callable[[SlotQueueItem], Any],
    now: float | None = None,
) -> list[SlotLaunchOutcome]:
    directory = Path(lease_dir)
    moment = time.time() if now is None else now
    leases = active_leases(directory, now=moment)
    claimed = {lease.slot_id for lease in leases}
    ordered = sorted(queue, key=lambda entry: entry.slot_id)
    # why: files of already-leased items are being processed on another host, so they count as claimed here too
    # why: the lease payload carries them when the local queue has no entry for the slot
    claimed_files = {file for lease in leases for file in lease.files}
    claimed_files.update(file for entry in ordered for file in entry.files if entry.slot_id in claimed)
    claimed_files.update(capacity.held_files)
    state = _ScheduleState(
        capacity=capacity,
        lease_dir=directory,
        launcher_fn=launcher_fn,
        now=moment,
        claimed=claimed,
        claimed_files=claimed_files,
        active=capacity.active_count,
    )
    return [state.schedule(item) for item in ordered]
