from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path

from sandbox_executor.orchestration.slot_gate import closed_slot_ids as gate_closed_slot_ids
from sandbox_executor.orchestration.slot_gate import is_all_closed
from sandbox_executor.orchestration.slot_status import (
    STATE_CLOSED,
    STATE_DRAINING,
    STATE_OPEN,
    STATE_RUNNING,
    SlotStateRow,
    WaitingEntry,
)
from sandbox_executor.orchestration.slot_table import SlotRow, enabled_rows
from sandbox_executor.orchestration.work_queue import WorkEntry

REASON_WAITING = "waiting"


def draining_slots(rows: tuple[SlotRow, ...], running: Mapping[str, WorkEntry]) -> set[str]:
    enabled = {row.slot_id for row in enabled_rows(rows)}
    # why: a removed or disabled slot keeps its flow running until it ends on its own; the slot only closes then
    return {slot_id for slot_id in running if slot_id not in enabled}


def status_slots(
    rows: tuple[SlotRow, ...], running: Mapping[str, WorkEntry], draining: set[str], state_dir: Path
) -> tuple[SlotStateRow, ...]:
    closed = closed_slot_ids(enabled_rows(rows), state_dir)
    table_rows = [
        SlotStateRow(
            slot_id=row.slot_id,
            state=slot_state(row.slot_id, running, draining, closed),
            entry_id=running[row.slot_id].entry_id if row.slot_id in running else "",
            runner_class=row.runner_class,
        )
        for row in enabled_rows(rows)
    ]
    draining_rows = [
        SlotStateRow(slot_id=slot_id, state=STATE_DRAINING, entry_id=running[slot_id].entry_id)
        for slot_id in sorted(draining)
    ]
    return tuple(table_rows) + tuple(draining_rows)


def closed_slot_ids(table_rows: tuple[SlotRow, ...], state_dir: Path) -> frozenset[str]:
    if is_all_closed(state_dir):
        return frozenset(row.slot_id for row in table_rows)
    return gate_closed_slot_ids(state_dir)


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
