from __future__ import annotations

import os
import signal
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from sandbox_executor.orchestration.flow_lease import flow_slot_id, parse_owner, pid_alive
from sandbox_executor.orchestration.slot_keeper import SlotLease, active_leases

FLOW_SLOT_PREFIX = "flow-"
STOP_SIGNALLED = "signalled"
STOP_NOT_RUNNING = "not_running"
STOP_OTHER_HOST = "other_host"
STOP_UNKNOWN = "unknown"
STOP_DENIED = "denied"
STOP_EXIT_CODES = {STOP_SIGNALLED: 0, STOP_NOT_RUNNING: 1, STOP_OTHER_HOST: 1, STOP_UNKNOWN: 2, STOP_DENIED: 2}


@dataclass(frozen=True)
class SupervisedFlow:
    slug: str
    slot_id: str
    pid: int
    runtime: str
    host: str
    alive: bool

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class StopOutcome:
    slug: str
    pid: int
    outcome: str


def _slug_of(slot_id: str) -> str:
    if slot_id.startswith(FLOW_SLOT_PREFIX):
        return slot_id[len(FLOW_SLOT_PREFIX) :]
    return slot_id


def _supervised_flow(
    lease: SlotLease,
    parsed_owner: tuple[int, str, str],
    host: str,
    alive: Callable[[int], bool],
) -> SupervisedFlow:
    pid, runtime, owner_host = parsed_owner
    # why: another host's pid is not in this namespace, so a foreign lease cannot be probed and is reported alive
    liveness = True if owner_host != host else alive(pid)
    return SupervisedFlow(
        slug=_slug_of(lease.slot_id),
        slot_id=lease.slot_id,
        pid=pid,
        runtime=runtime,
        host=owner_host,
        alive=liveness,
    )


def list_supervised_flows(
    lease_dir: str | Path,
    *,
    host: str,
    alive: Callable[[int], bool] = pid_alive,
) -> tuple[SupervisedFlow, ...]:
    flows: list[SupervisedFlow] = []
    for lease in active_leases(lease_dir):
        parsed_owner = parse_owner(lease.owner)
        if parsed_owner is not None:
            flows.append(_supervised_flow(lease, parsed_owner, host, alive))
    return tuple(sorted(flows, key=lambda flow: flow.slot_id))


def _flow_lease(lease_dir: str | Path, slug: str) -> SlotLease | None:
    slot_id = flow_slot_id(slug)
    for lease in active_leases(lease_dir):
        if lease.slot_id == slot_id:
            return lease
    return None


def flow_lease_exists(lease_dir: str | Path, slug: str) -> bool:
    return _flow_lease(lease_dir, slug) is not None


def stop_supervised_flow(
    lease_dir: str | Path,
    slug: str,
    *,
    host: str,
    alive: Callable[[int], bool] = pid_alive,
    send_signal: Callable[[int, int], None] = os.kill,
) -> StopOutcome:
    lease = _flow_lease(lease_dir, slug)
    if lease is None:
        return StopOutcome(slug=slug, pid=0, outcome=STOP_UNKNOWN)
    parsed_owner = parse_owner(lease.owner)
    if parsed_owner is None:
        return StopOutcome(slug=slug, pid=0, outcome=STOP_UNKNOWN)
    pid, _runtime, owner_host = parsed_owner
    if owner_host != host:
        return StopOutcome(slug=slug, pid=pid, outcome=STOP_OTHER_HOST)
    if not alive(pid):
        return StopOutcome(slug=slug, pid=pid, outcome=STOP_NOT_RUNNING)
    # why: the pid can die between the liveness probe and the signal, so the lost race reports not_running instead of
    # why: letting os.kill raise into a CLI that only catches HolonExitError
    outcome = STOP_SIGNALLED
    try:
        send_signal(pid, signal.SIGTERM)
    except ProcessLookupError:
        outcome = STOP_NOT_RUNNING
    except PermissionError:
        # why: a denied signal leaves a live flow running under another owner, so it must never read as not_running
        outcome = STOP_DENIED
    return StopOutcome(slug=slug, pid=pid, outcome=outcome)
    return StopOutcome(slug=slug, pid=pid, outcome=STOP_SIGNALLED)
