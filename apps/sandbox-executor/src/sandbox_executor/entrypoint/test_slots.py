from __future__ import annotations

import contextlib
import json
import math
import os
import shutil
import socket
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import TextIO

from sandbox_executor.env_resolve import env_value

SLOTS_ENV = "HOLON_TEST_SLOTS"
WAIT_ENV = "HOLON_TEST_SLOT_WAIT_SECONDS"
DEFAULT_SLOTS = 2
DEFAULT_WAIT_SECONDS = 3600.0
POLL_SECONDS = 2.0
LEASE_GRACE_SECONDS = 60.0
SLOT_DIR_NAME = "holon-test-slots"
OWNER_FILE = "owner.json"
STEP = "tests:slot-wait"
TIMED_OUT = "timeout, ran without a slot"
UNAVAILABLE = "slot dir unavailable, ran without a slot"


def pid_is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        return True
    return True


def _configured_count() -> int:
    try:
        return int(env_value(SLOTS_ENV, str(DEFAULT_SLOTS)))
    except ValueError:
        return DEFAULT_SLOTS


def _configured_wait_seconds() -> float:
    try:
        value = float(env_value(WAIT_ENV, str(DEFAULT_WAIT_SECONDS)))
    except ValueError:
        return DEFAULT_WAIT_SECONDS
    return value if math.isfinite(value) and value >= 0 else DEFAULT_WAIT_SECONDS


@dataclass(frozen=True)
class SlotSettings:
    count: int = DEFAULT_SLOTS
    wait_seconds: float = DEFAULT_WAIT_SECONDS
    poll_seconds: float = POLL_SECONDS
    clock: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    hostname: str = field(default_factory=socket.gethostname)
    pid: int = field(default_factory=os.getpid)
    pid_alive: Callable[[int], bool] = pid_is_alive
    stream: TextIO | None = None

    @classmethod
    def from_environment(cls) -> SlotSettings:
        return cls(count=_configured_count(), wait_seconds=_configured_wait_seconds())


@dataclass(frozen=True)
class _Claim:
    settings: SlotSettings
    token: str
    lease_seconds: float

    def owner_record(self) -> dict[str, object]:
        now = self.settings.clock()
        return {
            "pid": self.settings.pid,
            "hostname": self.settings.hostname,
            "token": self.token,
            "acquired_at": now,
            "expires_at": now + self.lease_seconds,
        }


def _pointer_target(path: str, prefix: str) -> str:
    with open(path, encoding="utf-8") as pointer:
        content = pointer.read().strip()
    target = content[len(prefix) :].strip() if content.startswith(prefix) else ""
    if not target:
        raise ValueError(f"{path} does not point at a git directory")
    return os.path.normpath(os.path.join(os.path.dirname(path), target))


def _common_dir(workspace: str) -> str:
    dot_git = os.path.join(workspace, ".git")
    if os.path.isdir(dot_git):
        return dot_git
    git_dir = _pointer_target(dot_git, "gitdir:")
    commondir_pointer = os.path.join(git_dir, "commondir")
    return _pointer_target(commondir_pointer, "") if os.path.isfile(commondir_pointer) else git_dir


def _slot_root(workspace: str) -> str | None:
    try:
        common_dir = _common_dir(workspace)
        if not os.path.isdir(common_dir):
            return None
        root = os.path.join(common_dir, SLOT_DIR_NAME)
        os.makedirs(root, exist_ok=True)
    except (OSError, ValueError):
        return None
    return root


def _write_owner(slot: str, owner: dict[str, object]) -> None:
    staging = os.path.join(slot, f".{OWNER_FILE}.{owner['token']}")
    with open(staging, "w", encoding="utf-8") as staged:
        json.dump(owner, staged)
    os.replace(staging, os.path.join(slot, OWNER_FILE))


def _try_take(root: str, index: int, claim: _Claim) -> str | None:
    slot = os.path.join(root, f"slot-{index}")
    try:
        os.mkdir(slot)
    except FileExistsError:
        return None
    try:
        _write_owner(slot, claim.owner_record())
    except OSError:
        shutil.rmtree(slot, ignore_errors=True)
        raise
    return slot


def _read_owner(slot: str) -> dict[str, object] | None:
    try:
        with open(os.path.join(slot, OWNER_FILE), encoding="utf-8") as owner_file:
            owner = json.load(owner_file)
    except (OSError, ValueError):
        return None
    return owner if isinstance(owner, dict) else None


def _lease_terms(owner: dict[str, object] | None) -> tuple[float, int] | None:
    if owner is None:
        return None
    expires_at, pid = owner.get("expires_at"), owner.get("pid")
    if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
        return None
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    return float(expires_at), pid


def _older_than_grace(slot: str, now: float) -> bool:
    try:
        return now - os.stat(slot).st_mtime > LEASE_GRACE_SECONDS
    except OSError:
        return False


def _is_stale(slot: str, settings: SlotSettings, now: float) -> bool:
    owner = _read_owner(slot)
    terms = _lease_terms(owner)
    if owner is None or terms is None:
        return _older_than_grace(slot, now)
    expires_at, pid = terms
    if expires_at < now:
        return True
    return owner.get("hostname") == settings.hostname and not settings.pid_alive(pid)


def _discard(slot: str) -> None:
    # why: rename first so only one of several racing reclaimers or releasers removes the slot
    doomed = os.path.join(os.path.dirname(slot), f"reclaimed-{uuid.uuid4().hex}")
    try:
        os.rename(slot, doomed)
    except OSError:
        return
    shutil.rmtree(doomed, ignore_errors=True)


def _first_free_slot(root: str, claim: _Claim) -> str | None:
    settings = claim.settings
    for index in range(settings.count):
        slot = _try_take(root, index, claim)
        if slot is None and _is_stale(os.path.join(root, f"slot-{index}"), settings, settings.clock()):
            _discard(os.path.join(root, f"slot-{index}"))
            slot = _try_take(root, index, claim)
        if slot is not None:
            return slot
    return None


def _acquire(root: str, claim: _Claim) -> str | None:
    settings = claim.settings
    deadline = settings.clock() + settings.wait_seconds
    while True:
        slot = _first_free_slot(root, claim)
        if slot is not None or settings.clock() >= deadline:
            return slot
        settings.sleep(settings.poll_seconds)


def _acquire_outcome(workspace: str, claim: _Claim) -> tuple[str | None, str]:
    root = _slot_root(workspace)
    if root is None:
        return None, UNAVAILABLE
    try:
        slot = _acquire(root, claim)
    except OSError:
        return None, UNAVAILABLE
    return slot, os.path.basename(slot) if slot is not None else TIMED_OUT


def _report(settings: SlotSettings, line: str) -> None:
    with contextlib.suppress(OSError, ValueError):
        print(line, file=settings.stream or sys.stderr, flush=True)


def _wait_for_slot(workspace: str, claim: _Claim) -> str | None:
    settings = claim.settings
    started = settings.clock()
    _report(settings, f"step start: {STEP}")
    slot, outcome = _acquire_outcome(workspace, claim)
    _report(settings, f"step end: {STEP} ({outcome}, {round(settings.clock() - started)} s)")
    return slot


def _release(slot: str, token: str) -> None:
    owner = _read_owner(slot)
    if owner is not None and owner.get("token") == token:
        _discard(slot)


# why: mkdir leases, not flock, because flock is unreliable across the Docker Desktop bind mount of the common dir
# why: every failure runs the suite without a slot; an unmeasured run costs more than an over-subscribed host
@contextlib.contextmanager
def full_suite_slot(
    workspace: str, run_timeout_seconds: float, settings: SlotSettings | None = None
) -> Iterator[str | None]:
    chosen = settings or SlotSettings.from_environment()
    if chosen.count <= 0:
        yield None
        return
    claim = _Claim(chosen, uuid.uuid4().hex, run_timeout_seconds + LEASE_GRACE_SECONDS)
    slot = _wait_for_slot(workspace, claim)
    try:
        yield slot
    finally:
        if slot is not None:
            _release(slot, claim.token)
