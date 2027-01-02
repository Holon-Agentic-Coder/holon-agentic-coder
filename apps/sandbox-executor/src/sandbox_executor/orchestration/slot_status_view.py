from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path

from sandbox_executor.base_ci_wait_record import WaitingRecord
from sandbox_executor.orchestration.flow_exit import flow_state_path
from sandbox_executor.orchestration.slot_gate import read_gate
from sandbox_executor.orchestration.slot_status import (
    STATE_CLOSED,
    STATE_DRAINING,
    STATE_OPEN,
    STATE_RUNNING,
    STATE_WAITING,
    SlotStateRow,
    WaitingEntry,
)
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import WorkEntry

REASON_WAITING = "waiting"


def draining_slots(rows: tuple[SlotRow, ...], running: Mapping[str, WorkEntry]) -> set[str]:
    enabled = {row.slot_id for row in rows if row.enabled}
    # why: a removed or disabled slot keeps its flow running until it ends on its own; the slot only closes then
    return {slot_id for slot_id in running if slot_id not in enabled}


def _shown_as_waiting(row: SlotStateRow, flow_state_dir: Path) -> SlotStateRow:
    if row.state != STATE_RUNNING:
        return row
    # why: flow_lease loads the local model settings, and the launch check must import no LLM module
    from sandbox_executor.orchestration.flow_lease import pid_alive

    waiting = WaitingRecord(flow_state_path(flow_state_dir, row.slot_id)).read()
    # why: a killed flow leaves its record behind, so only the record of a live process counts
    if waiting is None or not pid_alive(waiting.pid):
        return row
    return replace(row, state=STATE_WAITING, reason=waiting.reason, waiting_since=waiting.waiting_since)


def status_slots(
    rows: tuple[SlotRow, ...],
    running: Mapping[str, WorkEntry],
    draining: set[str],
    state_dir: Path,
    flow_state_dir: Path,
) -> tuple[SlotStateRow, ...]:
    enabled_rows = tuple(row for row in rows if row.enabled)
    closed = closed_slot_ids(enabled_rows, state_dir)
    table_rows = [
        SlotStateRow(
            slot_id=row.slot_id,
            state=slot_state(row.slot_id, running, draining, closed),
            entry_id=running[row.slot_id].entry_id if row.slot_id in running else "",
            runner_class=row.runner_class,
        )
        for row in enabled_rows
    ]
    draining_rows = [
        SlotStateRow(slot_id=slot_id, state=STATE_DRAINING, entry_id=running[slot_id].entry_id)
        for slot_id in sorted(draining)
    ]
    return tuple(_shown_as_waiting(row, flow_state_dir) for row in table_rows) + tuple(draining_rows)


def closed_slot_ids(table_rows: tuple[SlotRow, ...], state_dir: Path) -> frozenset[str]:
    gate = read_gate(state_dir)
    if gate.all_closed:
        return frozenset(row.slot_id for row in table_rows)
    return gate.closed


def slot_state(slot_id: str, running: Mapping[str, WorkEntry], draining: set[str], closed: frozenset[str]) -> str:
    if slot_id in running:
        return STATE_DRAINING if slot_id in draining or slot_id in closed else STATE_RUNNING
    return STATE_CLOSED if slot_id in closed else STATE_OPEN


def status_queue(remaining: Iterable[WorkEntry], skipped: Iterable[tuple[str, str]]) -> tuple[WaitingEntry, ...]:
    reasons = dict(skipped)
    rows = [
        WaitingEntry(
            entry_id=entry.entry_id,
            pick_class=entry.pick_class,
            reason=reasons.get(entry.entry_id, REASON_WAITING),
        )
        for entry in remaining
    ]
    return tuple(rows)
