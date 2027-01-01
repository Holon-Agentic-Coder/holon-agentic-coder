from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.card_moves import EVENT_PARK
from sandbox_executor.orchestration.flow_exit import (
    LAUNCHED,
    FlowExitClassification,
    launch_record_path,
    read_flow_state,
    recorded_launch,
    settle_launch,
    slot_state_path,
)
from sandbox_executor.orchestration.launch_ledger import BusyRecord, LaunchLedger, ParkNotificationRecord
from sandbox_executor.orchestration.slot_card_flows import card_flow_slug
from sandbox_executor.orchestration.slot_card_moves import SlotCardMoves
from sandbox_executor.orchestration.slot_resume_parking import checkpoint_beside, sub_intent_checkpoint
from sandbox_executor.orchestration.work_queue import WorkEntry

_HALT_CAUSE_KEYS = ("halt_cause", "error", "reason", "detail", "cause")
ALREADY_APPLIED_CAUSE = "already_applied"
_NO_CHANGES_MARKER = "produced no changes"
_STATE_PREFIX = "state-"


def _file_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def _checkpoint_mtime_ns_for_state(state_path: Path, slug: str) -> int:
    beside = checkpoint_beside(state_path)
    sub = sub_intent_checkpoint(state_path.parent, slug)
    candidates = [beside] if sub is None else [beside, sub]
    return max((_file_mtime_ns(candidate) for candidate in candidates), default=0)


def checkpoint_mtime_ns(
    flow_state_dir: Path,
    slot_id: str,
    entry_id: str | None = None,
    *,
    recorded_checkpoint: str | Path | None = None,
) -> int:
    if entry_id is not None:
        card_slug = card_flow_slug(slot_id, entry_id)
        newest = _checkpoint_mtime_ns_for_state(slot_state_path(flow_state_dir, card_slug), card_slug)
        launch = recorded_launch(flow_state_dir, slot_id)
        if launch is not None and launch.state_path.stem.removeprefix(_STATE_PREFIX) == card_slug:
            newest = max(newest, _checkpoint_mtime_ns_for_state(launch.state_path, card_slug))
        if recorded_checkpoint:
            checkpoint_path = Path(recorded_checkpoint)
            newest = max(
                newest,
                _file_mtime_ns(checkpoint_path),
                _checkpoint_mtime_ns_for_state(slot_state_path(checkpoint_path.parent, card_slug), card_slug),
            )
        return newest
    launch = recorded_launch(flow_state_dir, slot_id)
    if launch is None:
        return 0
    slug = launch.state_path.stem.removeprefix(_STATE_PREFIX)
    return _checkpoint_mtime_ns_for_state(launch.state_path, slug)


def checkpoint_written_since(flow_state_dir: Path, slot_id: str, baseline_ns: int | None = None) -> bool:
    if baseline_ns is None:
        baseline_ns = _file_mtime_ns(launch_record_path(flow_state_dir, slot_id, LAUNCHED))
    return checkpoint_mtime_ns(flow_state_dir, slot_id) > baseline_ns


def halt_cause_from_state(state: Mapping[str, Any], classification: FlowExitClassification) -> str:
    for key in _HALT_CAUSE_KEYS:
        raw = state.get(key)
        if isinstance(raw, str):
            collapsed = " ".join(raw.split())
            if collapsed:
                if _NO_CHANGES_MARKER in collapsed.lower():
                    return ALREADY_APPLIED_CAUSE
                return collapsed
    return f"{classification.flow_class} (exit_code={classification.exit_code})"


def resolve_exit_state(
    flow_state_dir: Path,
    slot_id: str,
    exit_codes: Mapping[str, int],
    *,
    checkpoint_before_ns: int | None = None,
) -> dict[str, Any] | None:
    existing = read_flow_state(flow_state_dir, slot_id)
    if existing is not None:
        settle_launch(flow_state_dir, slot_id, existing)
        return existing
    if slot_id not in exit_codes:
        return None
    exit_code = exit_codes[slot_id]
    checkpoint_written = checkpoint_written_since(flow_state_dir, slot_id, checkpoint_before_ns)
    synthetic: dict[str, Any] = {
        "status": "parked",
        "stage": "flow",
        "exit_code": exit_code,
        "halt_cause": f"process exited with code {exit_code} without flow-state",
        "without_flow_state": True,
        "checkpoint_written": checkpoint_written,
    }
    path = slot_state_path(flow_state_dir, slot_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    # why: persisting synthetic state stops _running_slots from treating the settled slot as alive on later passes
    path.write_text(json.dumps(synthetic, sort_keys=True), encoding="utf-8")
    # why: removed only after the write, so a crash in between leaves the record and the next pass settles again
    launch_record_path(flow_state_dir, slot_id, LAUNCHED).unlink(missing_ok=True)
    return synthetic


def park_halted_card(
    ledger: LaunchLedger, card_moves: SlotCardMoves, slot_id: str, entry: WorkEntry | None, now: float
) -> None:
    if slot_id not in ledger.park_notified_slot_ids():
        ledger.append_row(ParkNotificationRecord(slot_id, f"park:{slot_id}", now).to_row())
    # why: notify rows never clear, so a relaunched slot parks again; the card move dedupes on the launch
    if not card_moves.park_recorded_since_launch(slot_id):
        card_moves.record(EVENT_PARK, entry.entry_id if entry else f"park:{slot_id}", slot_id, now)


def record_busy_slots(ledger: LaunchLedger, running: Mapping[str, WorkEntry], now: float) -> None:
    for slot_id, entry in running.items():
        ledger.append_row(BusyRecord(slot_id, entry.entry_id, now).to_row())
