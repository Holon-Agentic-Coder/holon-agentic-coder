from __future__ import annotations

import contextlib
import logging
import os
import re
import socket
import time
from collections.abc import Callable, Generator, Mapping
from dataclasses import dataclass
from pathlib import Path

from sandbox_executor import local_llm
from sandbox_executor.env_resolve import env_value
from sandbox_executor.orchestration.slot_keeper import (
    SlotLease,
    SlotQueueItem,
    _lease_path,
    _read_lease,
    _read_lease_with_stamp,
    active_leases,
    claim_card_lease,
    release_card_lease,
)

logger = logging.getLogger(__name__)

RUNTIME_HOSTED = "hosted"
RUNTIME_LOCAL = "local"
DEFAULT_HOSTED_FLOW_CAP = 8
DEFAULT_LOCAL_FLOW_CAP = 1
LOCAL_FLOW_CAP_ENV = "HOLON_LOCAL_FLOW_CAP"
HOSTED_FLOW_CAP_ENV = "HOLON_HOSTED_FLOW_CAP"
# why: a backstop only; liveness is the owner pid, so a running flow keeps its lease however long it takes
FLOW_LEASE_TTL_SECONDS = 604800
_OWNER_PATTERN = re.compile(r"holon-flow pid=([1-9][0-9]*) runtime=(hosted|local) host=(\S+)")
_UNSAFE_SLUG_RUN = re.compile(r"[^A-Za-z0-9._-]+")


def default_lease_dir() -> Path:
    return Path.home() / ".holon" / "flow-leases"


def runtime_for_launch() -> str:
    return RUNTIME_LOCAL if local_llm.local_llm_requested() else RUNTIME_HOSTED


def default_cap(runtime: str) -> int:
    return DEFAULT_LOCAL_FLOW_CAP if runtime == RUNTIME_LOCAL else DEFAULT_HOSTED_FLOW_CAP


def _flow_cap_env_name(runtime: str) -> str:
    return LOCAL_FLOW_CAP_ENV if runtime == RUNTIME_LOCAL else HOSTED_FLOW_CAP_ENV


def resolve_flow_cap(runtime: str, flag_cap: int | None, env: Mapping[str, str] | None = None) -> int:
    if flag_cap is not None:
        return flag_cap
    name = _flow_cap_env_name(runtime)
    default = default_cap(runtime)
    raw = env_value(name, env=env)
    if raw is None:
        return default
    try:
        cap = int(raw.strip())
    except ValueError:
        cap = 0
    if cap < 1:
        logger.warning("%s=%r is not a positive integer flow cap; keeping %d.", name, raw, default)
        return default
    return cap


def flow_slot_id(slug: str) -> str:
    token = _UNSAFE_SLUG_RUN.sub("-", slug).strip("-")
    return f"flow-{token or 'task'}"


def owner_text(pid: int, runtime: str, host: str) -> str:
    return f"holon-flow pid={pid} runtime={runtime} host={host}"


def parse_owner(owner: str) -> tuple[int, str, str] | None:
    matched = _OWNER_PATTERN.fullmatch(owner)
    if matched is None:
        return None
    pid, runtime, host = matched.groups()
    return int(pid), runtime, host


def pid_alive(pid: int) -> bool:
    # why: os.kill with pid 0 or a negative pid probes a whole process group, never one flow
    if pid < 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class FlowLeaseRefused(RuntimeError):
    pass


@dataclass(frozen=True)
class FlowLeaseRequest:
    # why: ruff PLR0913 caps functions at 5 parameters, so the claim's identity travels as one value
    slug: str
    runtime: str
    cap: int
    host: str
    pid: int

    @property
    def slot_id(self) -> str:
        return flow_slot_id(self.slug)

    @property
    def owner(self) -> str:
        return owner_text(self.pid, self.runtime, self.host)


def _lease_runtime(lease: SlotLease) -> str:
    parsed = parse_owner(lease.owner)
    return RUNTIME_HOSTED if parsed is None else parsed[1]


def _holder_text(lease: SlotLease) -> str:
    parsed = parse_owner(lease.owner)
    if parsed is None:
        return f"{lease.slot_id} (owner {lease.owner})"
    pid, _runtime, host = parsed
    return f"{lease.slot_id} (pid {pid} on {host})"


def _release_if_unchanged(lease_dir: str | Path, lease: SlotLease) -> bool:
    # why: a concurrent launch may have replaced the dead lease with a live one, which must never be unlinked
    path = _lease_path(Path(lease_dir), lease.slot_id)
    current, stamp = _read_lease_with_stamp(path)
    if current != lease or stamp is None:
        return False
    try:
        latest = path.stat()
    except OSError:
        return False
    if (latest.st_ino, latest.st_mtime_ns) != stamp:
        return False
    path.unlink(missing_ok=True)
    return True


def sweep_dead_leases(
    lease_dir: str | Path,
    *,
    host: str,
    alive: Callable[[int], bool] = pid_alive,
) -> list[str]:
    released: list[str] = []
    for lease in active_leases(lease_dir):
        parsed = parse_owner(lease.owner)
        if parsed is None or parsed[2] != host or alive(parsed[0]):
            continue
        if _release_if_unchanged(lease_dir, lease):
            released.append(lease.slot_id)
    return released


def _is_live_flow_lease(lease: SlotLease, host: str, alive: Callable[[int], bool]) -> bool:
    parsed = parse_owner(lease.owner)
    if parsed is None:
        return False
    pid, _runtime, lease_host = parsed
    return lease_host != host or alive(pid)


def live_flow_count(
    lease_dir: str | Path,
    *,
    host: str,
    alive: Callable[[int], bool] = pid_alive,
    now: float | None = None,
) -> int:
    return sum(1 for lease in active_leases(lease_dir, now=now) if _is_live_flow_lease(lease, host, alive))


def _runtime_leases(lease_dir: str | Path, runtime: str, now: float | None) -> list[SlotLease]:
    directory = Path(lease_dir)
    if not directory.is_dir():
        return []
    moment = time.time() if now is None else now
    ranked: list[tuple[int, str, SlotLease]] = []
    for path in directory.glob("*.lease.json"):
        try:
            published = path.stat().st_ctime_ns
        except OSError:
            continue
        lease = _read_lease(path)
        if lease is not None and not lease.is_expired(moment) and _lease_runtime(lease) == runtime:
            ranked.append((published, lease.slot_id, lease))
    # why: acquired_at is stamped before the lease is published, so only the publish time orders racing claimants
    # why: a claimant's ctime settles before its recount, so a later publisher always ranks behind an earlier one
    return [lease for _published, _slot_id, lease in sorted(ranked, key=lambda entry: entry[:2])]


def _cap_refusal(request: FlowLeaseRequest, holders: list[SlotLease]) -> FlowLeaseRefused:
    named = ", ".join(_holder_text(lease) for lease in holders)
    return FlowLeaseRefused(
        f"flow cap reached: {len(holders)} of {request.cap} {request.runtime} flows already running ({named}); "
        "wait for one to finish or raise --max-concurrent-flows"
    )


def _slug_refusal(lease_dir: str | Path, request: FlowLeaseRequest) -> FlowLeaseRefused:
    holders = [lease for lease in active_leases(lease_dir) if lease.slot_id == request.slot_id]
    holder = _holder_text(holders[0]) if holders else f"{request.slot_id} (lease being written)"
    return FlowLeaseRefused(f"a live flow already holds {request.slug} as {holder}")


def claim_flow_lease(
    lease_dir: str | Path,
    request: FlowLeaseRequest,
    *,
    alive: Callable[[int], bool] = pid_alive,
    now: float | None = None,
) -> SlotLease:
    sweep_dead_leases(lease_dir, host=request.host, alive=alive)
    holders = _runtime_leases(lease_dir, request.runtime, now)
    if len(holders) >= request.cap:
        raise _cap_refusal(request, holders)
    item = SlotQueueItem(slot_id=request.slot_id)
    lease = claim_card_lease(lease_dir, item, request.owner, ttl_seconds=FLOW_LEASE_TTL_SECONDS, now=now)
    if lease is None:
        raise _slug_refusal(lease_dir, request)
    winners = _runtime_leases(lease_dir, request.runtime, now)[: request.cap]
    if lease.slot_id not in {winner.slot_id for winner in winners}:
        release_card_lease(lease_dir, lease.slot_id)
        raise _cap_refusal(request, winners)
    return lease


@contextlib.contextmanager
def held_flow_lease(
    lease_dir: str | Path,
    request: FlowLeaseRequest,
    *,
    alive: Callable[[int], bool] = pid_alive,
) -> Generator[SlotLease]:
    lease = claim_flow_lease(lease_dir, request, alive=alive)
    try:
        yield lease
    finally:
        release_card_lease(lease_dir, lease.slot_id)


def flow_lease_scope(
    lease_dir: str | Path | None,
    slug: str,
    cap: int | None,
    *,
    dry_run: bool,
) -> contextlib.AbstractContextManager[SlotLease | None]:
    if dry_run:
        return contextlib.nullcontext()
    runtime = runtime_for_launch()
    directory = Path(lease_dir) if lease_dir is not None else default_lease_dir()
    resolved_cap = resolve_flow_cap(runtime, cap)
    request = FlowLeaseRequest(slug, runtime, resolved_cap, socket.gethostname(), os.getpid())
    return held_flow_lease(directory, request)
