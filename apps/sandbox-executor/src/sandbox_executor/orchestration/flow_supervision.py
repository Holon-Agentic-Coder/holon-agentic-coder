from __future__ import annotations

import os
import signal
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from sandbox_executor.orchestration.flow_lease import flow_slot_id, parse_owner, pid_alive
from sandbox_executor.orchestration.slot_keeper import active_leases

FLOW_SLOT_PREFIX = "flow-"

STOP_OUTCOME_SIGNALLED = "signalled"
STOP_OUTCOME_NOT_RUNNING = "not_running"
STOP_OUTCOME_OTHER_HOST = "other_host"
STOP_OUTCOME_UNKNOWN = "unknown"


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


def _slug_from_slot_id(slot_id: str) -> str:
    if slot_id.startswith(FLOW_SLOT_PREFIX):
        return slot_id[len(FLOW_SLOT_PREFIX) :]
    return slot_id


def _alive_for_host(pid: int, lease_host: str, host: str, alive: Callable[[int], bool]) -> bool:
    # why: a lease owned by another host cannot be probed from this shell, so it is reported alive instead of unknown
    return alive(pid) if lease_host == host else True


def _supervised_flow(lease_owner: str, slot_id: str, host: str, alive: Callable[[int], bool]) -> SupervisedFlow | None:
    parsed = parse_owner(lease_owner)
    if parsed is None:
        return None
    pid, runtime, lease_host = parsed
    return SupervisedFlow(
        slug=_slug_from_slot_id(slot_id),
        slot_id=slot_id,
        pid=pid,
        runtime=runtime,
        host=lease_host,
        alive=_alive_for_host(pid, lease_host, host, alive),
    )


def list_supervised_flows(
    lease_dir: str | Path,
    *,
    host: str,
    alive: Callable[[int], bool] = pid_alive,
) -> tuple[SupervisedFlow, ...]:
    supervised = [
        flow
        for flow in (_supervised_flow(lease.owner, lease.slot_id, host, alive) for lease in active_leases(lease_dir))
        if flow is not None
    ]
    return tuple(sorted(supervised, key=lambda flow: flow.slot_id))


def _lease_for_slug(lease_dir: str | Path, slug: str) -> tuple[int, str, str] | None:
    slot_id = flow_slot_id(slug)
    for lease in active_leases(lease_dir):
        if lease.slot_id != slot_id:
            continue
        return parse_owner(lease.owner)
    return None


def _stop_outcome(
    parsed: tuple[int, str, str] | None, slug: str, host: str, alive: Callable[[int], bool]
) -> StopOutcome:
    if parsed is None:
        return StopOutcome(slug=slug, pid=0, outcome=STOP_OUTCOME_UNKNOWN)
    pid, _runtime, lease_host = parsed
    if lease_host != host:
        return StopOutcome(slug=slug, pid=pid, outcome=STOP_OUTCOME_OTHER_HOST)
    if not alive(pid):
        return StopOutcome(slug=slug, pid=pid, outcome=STOP_OUTCOME_NOT_RUNNING)
    return StopOutcome(slug=slug, pid=pid, outcome=STOP_OUTCOME_SIGNALLED)


def stop_supervised_flow(
    lease_dir: str | Path,
    slug: str,
    *,
    host: str,
    alive: Callable[[int], bool] = pid_alive,
    send_signal: Callable[[int, int], None] = os.kill,
) -> StopOutcome:
    parsed = _lease_for_slug(lease_dir, slug)
    outcome = _stop_outcome(parsed, slug, host, alive)
    if outcome.outcome == STOP_OUTCOME_SIGNALLED:
        try:
            send_signal(outcome.pid, signal.SIGTERM)
        except ProcessLookupError:
            # why: the flow can exit between the alive probe and the signal, which is the same not-running outcome
            return StopOutcome(slug=slug, pid=outcome.pid, outcome=STOP_OUTCOME_NOT_RUNNING)
    return outcome
