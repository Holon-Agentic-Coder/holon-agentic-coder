from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

DEFAULT_LEASE_TTL_SECONDS = 3600.0
_LAUNCH_OWNER = "slot-keeper"


@dataclass(frozen=True)
class SlotLease:
    slot_id: str
    owner: str
    acquired_at: float
    expires_at: float

    def is_expired(self, now: float) -> bool:
        return now >= self.expires_at

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class SlotQueueItem:
    slot_id: str
    files: tuple[str, ...] = ()


@dataclass(frozen=True)
class SlotCapacity:
    # why: ruff PLR0913 caps functions at 5 parameters, so the concurrency window travels as one value
    cap: int
    active_count: int = 0


@dataclass(frozen=True)
class SlotLaunchOutcome:
    slot_id: str
    status: str
    detail: str = ""

    def to_dict(self) -> dict[str, object]:
        return {"slot_id": self.slot_id, "status": self.status, "detail": self.detail}


def _lease_path(lease_dir: Path, slot_id: str) -> Path:
    return lease_dir / f"{slot_id}.lease.json"


def _read_lease(path: Path) -> SlotLease | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    try:
        return SlotLease(
            slot_id=str(raw["slot_id"]),
            owner=str(raw["owner"]),
            acquired_at=float(raw["acquired_at"]),
            expires_at=float(raw["expires_at"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


def claim_card_lease(
    lease_dir: str | Path,
    slot_id: str,
    owner: str,
    *,
    ttl_seconds: float = DEFAULT_LEASE_TTL_SECONDS,
    now: float | None = None,
) -> SlotLease | None:
    directory = Path(lease_dir)
    path = _lease_path(directory, slot_id)
    moment = time.time() if now is None else now
    directory.mkdir(parents=True, exist_ok=True)
    for _attempt in range(2):
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            existing = _read_lease(path)
            if existing is not None and not existing.is_expired(moment):
                return None
            path.unlink(missing_ok=True)
            continue
        lease = SlotLease(slot_id=slot_id, owner=owner, acquired_at=moment, expires_at=moment + ttl_seconds)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(lease.to_dict(), handle)
        return lease
    return None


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


def _outcome(slot_id: str, status: str, detail: str = "") -> SlotLaunchOutcome:
    return SlotLaunchOutcome(slot_id=slot_id, status=status, detail=detail)


def _attempt_launch(item: SlotQueueItem, launcher_fn: Callable[[SlotQueueItem], Any]) -> SlotLaunchOutcome:
    try:
        launched = launcher_fn(item)
    except (OSError, RuntimeError, ValueError) as exc:
        return _outcome(item.slot_id, "failed", f"{type(exc).__name__}: {exc}")
    # why: a launcher reporting a non-zero exit code did not start the flow, so the slot is a failure, not a launch
    if isinstance(launched, int) and not isinstance(launched, bool) and launched != 0:
        return _outcome(item.slot_id, "failed", f"launcher exited with code {launched}")
    # why: a failed launch keeps its lease so a broken slot is not relaunched on every poll; the TTL reclaims it
    return _outcome(item.slot_id, "launched")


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
            return _outcome(item.slot_id, "skipped_leased")
        if self.active >= self.capacity.cap:
            return _outcome(item.slot_id, "skipped_cap")
        if self.claimed_files.intersection(item.files):
            return _outcome(item.slot_id, "skipped_overlap")
        lease = claim_card_lease(self.lease_dir, item.slot_id, _LAUNCH_OWNER, now=self.now)
        if lease is None:
            return _outcome(item.slot_id, "skipped_leased")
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
    claimed = {lease.slot_id for lease in active_leases(directory, now=moment)}
    ordered = sorted(queue, key=lambda entry: entry.slot_id)
    state = _ScheduleState(
        capacity=capacity,
        lease_dir=directory,
        launcher_fn=launcher_fn,
        now=moment,
        claimed=claimed,
        # why: files of already-leased items are being processed on another host, so they count as claimed here too
        claimed_files={file for entry in ordered for file in entry.files if entry.slot_id in claimed},
        active=capacity.active_count,
    )
    return [state.schedule(item) for item in ordered]
