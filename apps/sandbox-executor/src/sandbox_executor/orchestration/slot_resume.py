from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Collection, Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from sandbox_executor.orchestration.flow_exit import LaunchedFlowState, slot_state_path
from sandbox_executor.orchestration.launch_ledger import FAILED_OUTCOME, LAUNCH_ROW, LAUNCHED_OUTCOME, LaunchRecord
from sandbox_executor.orchestration.slot_card_moves import card_id_for_entry
from sandbox_executor.orchestration.slot_card_parking import DEFAULT_CARD_MAX_ATTEMPTS, STAGE_CARD_PARKED, CardAttempt
from sandbox_executor.orchestration.slot_drafting import DRAFTING_PICK_CLASS
from sandbox_executor.orchestration.slot_exit_settlement import park_halted_card
from sandbox_executor.orchestration.slot_lifecycle import OUTCOME_STOPPED, StageRecord
from sandbox_executor.orchestration.slot_stage_runner import CardStages
from sandbox_executor.orchestration.slot_status import WaitingEntry
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import (
    RESUME_PICK_CLASS,
    EligibilityContext,
    WorkEntry,
    build_running_context,
)

SLOT_RESUMES_FILE = "slot-resumes.json"
RESUME_QUEUED = "queued"
RESUME_PARKED = "parked"
RESUME_IDLE = "idle"
REASON_RESUME_PARKED = "resume parked"
_RESUME_STATES = frozenset({RESUME_QUEUED, RESUME_PARKED, RESUME_IDLE})
_STATE_PREFIX = "state-"
_CHECKPOINT_PREFIX = "checkpoint-"
_FINISHED_FLOW_CLASS = "ready"


def checkpoint_beside(state_path: Path) -> Path:
    # why: the engine names a flow's state file and its checkpoint from one sanitised slug in one directory, and this
    # why: package cannot import the engine helper that says so
    checkpoint_name = _CHECKPOINT_PREFIX + state_path.name.removeprefix(_STATE_PREFIX)
    return state_path.with_name(checkpoint_name)


def resume_checkpoint_or_refusal(
    launch: LaunchedFlowState | None, slot_id: str, slug: str, launch_copy: Path
) -> Path | str:
    if launch is None:
        return f"resume refused: slot {slot_id} has no launch record"
    card_state_name = slot_state_path(launch.state_path.parent, slug).name
    if launch.state_path.name != card_state_name:
        return f"resume refused: slot {slot_id} last launched {launch.state_path.name}, not {card_state_name}"
    if not launch_copy.is_file():
        return f"resume refused: launch copy {launch_copy} is missing"
    checkpoint = checkpoint_beside(launch.state_path)
    if not checkpoint.is_file():
        return f"resume refused: checkpoint {checkpoint} is missing"
    return checkpoint


def resume_argv(row: SlotRow, launch_copy: Path, checkpoint: Path, target_worktree: Path) -> list[str]:
    return [
        "holon",
        "flow",
        str(launch_copy),
        "--checkpoint",
        str(checkpoint),
        "--agent",
        row.agent,
        "--model",
        row.model,
        "--target-worktree",
        str(target_worktree),
    ]


@dataclass(frozen=True)
class ResumeRecord:
    slot_id: str
    files: tuple[str, ...]
    resumes: int
    halt_cause: str
    state: str
    reason: str = ""


def _record_from_raw(raw: object) -> ResumeRecord | None:
    if not isinstance(raw, dict):
        return None
    slot_id, files, resumes = raw.get("slot_id"), raw.get("files"), raw.get("resumes")
    halt_cause, state, reason = raw.get("halt_cause"), raw.get("state"), raw.get("reason")
    if not (isinstance(slot_id, str) and isinstance(halt_cause, str) and isinstance(reason, str)):
        return None
    if not isinstance(state, str) or state not in _RESUME_STATES or type(resumes) is not int:
        return None
    if not isinstance(files, list):
        return None
    return ResumeRecord(slot_id, tuple(str(name) for name in files), resumes, halt_cause, state, reason)


def read_resume_records(path: Path) -> dict[str, ResumeRecord]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    parsed = {card_id: _record_from_raw(item) for card_id, item in raw.items() if card_id_for_entry(card_id)}
    return {card_id: record for card_id, record in parsed.items() if record is not None}


def write_resume_records(path: Path, records: Mapping[str, ResumeRecord]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps({card_id: asdict(record) for card_id, record in records.items()}, sort_keys=True)
    # why: a pass and a later --once process share this file, and a half-written one reads as no resumes at all,
    # why: which would drop a queued resume without a trace
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False, prefix=f".{path.name}.", suffix=".tmp"
    ) as handle:
        temp_path = Path(handle.name)
        try:
            handle.write(content)
            handle.flush()
            os.replace(temp_path, path)
        finally:
            temp_path.unlink(missing_ok=True)


def _waiting_reason(record: ResumeRecord) -> str:
    if record.state == RESUME_PARKED:
        return f"{REASON_RESUME_PARKED}; {record.reason}"
    return f"resume {record.resumes} of {DEFAULT_CARD_MAX_ATTEMPTS} waiting for slot {record.slot_id}"


def _unavailable_slot(slot_id: str, row: SlotRow | None) -> str | None:
    if row is None:
        return f"slot {slot_id} is no longer in the slot table"
    return None if row.enabled else f"slot {slot_id} is disabled"


class SlotResumes:
    def __init__(self, state_dir: str | Path, card_stages: CardStages, card_launches_wired: bool) -> None:
        self._path = Path(state_dir) / SLOT_RESUMES_FILE
        self._card_stages = card_stages
        self._card_launches_wired = card_launches_wired

    def halted(self, slot_id: str, row: SlotRow | None, entry: WorkEntry | None, halt_cause: str, now: float) -> bool:
        if not self._card_launches_wired:
            return False
        if entry is None or card_id_for_entry(entry.entry_id) is None:
            # why: only a card flow leaves a launch copy and a checkpoint, and a launch without a card would hand the
            # why: slot id to the flow as its intent file
            park_halted_card(self._card_stages.ledger, self._card_stages.card_moves, slot_id, entry, now)
            return True
        earlier = read_resume_records(self._path).get(entry.entry_id)
        resumes = earlier.resumes if earlier is not None else 0
        halt = ResumeRecord(slot_id, entry.files, resumes, halt_cause, RESUME_QUEUED)
        # why: a pass launches a resume only on its own slot while the table lists it enabled, so a resume queued for
        # why: any other slot would wait for ever
        parked_for = halt_cause if resumes >= DEFAULT_CARD_MAX_ATTEMPTS else _unavailable_slot(slot_id, row)
        if parked_for is not None:
            self._park(entry.entry_id, row, replace(halt, reason=parked_for), now)
        else:
            self._store(entry.entry_id, replace(halt, resumes=resumes + 1))
        return True

    def park_unlaunchable(self, rows: Mapping[str, SlotRow], running: Collection[str], now: float) -> None:
        if not self._card_launches_wired:
            return
        for card_id, record in read_resume_records(self._path).items():
            row = rows.get(record.slot_id)
            parked_for = _unavailable_slot(record.slot_id, row)
            # why: a process that died between a resume's spawn and its launch note left the record queued over a
            # why: running flow, and that flow settles the card when it ends
            if record.state == RESUME_QUEUED and parked_for is not None and record.slot_id not in running:
                self._park(card_id, row, replace(record, reason=parked_for), now)

    def refused(self, attempt: CardAttempt, detail: str) -> None:
        row, entry = attempt.row, attempt.entry
        earlier = read_resume_records(self._path).get(entry.entry_id)
        # why: another process can clear the record between the queued read and this refusal
        record = earlier or ResumeRecord(row.slot_id, entry.files, 0, "", RESUME_QUEUED)
        self._park(entry.entry_id, row, replace(record, slot_id=row.slot_id, reason=detail), attempt.now)

    def card_launched(self, card_id: str) -> None:
        record = read_resume_records(self._path).get(card_id)
        if record is not None and record.state != RESUME_IDLE:
            self._store(card_id, replace(record, state=RESUME_IDLE, reason=""))

    def flow_ended(self, entry: WorkEntry | None, flow_class: str) -> None:
        records = read_resume_records(self._path)
        record = records.pop(entry.entry_id, None) if entry is not None else None
        if entry is None or record is None:
            return
        if flow_class != _FINISHED_FLOW_CLASS:
            # why: a process that died between a resume's spawn and its launch note left the record queued, and a
            # why: flow that then ends any other way must not be resumed
            records[entry.entry_id] = replace(record, state=RESUME_IDLE, reason="")
        write_resume_records(self._path, records)

    def queued_by_slot(self) -> dict[str, WorkEntry]:
        queued: dict[str, WorkEntry] = {}
        if self._card_launches_wired:
            for card_id, record in read_resume_records(self._path).items():
                if record.state == RESUME_QUEUED:
                    queued.setdefault(record.slot_id, WorkEntry(card_id, RESUME_PICK_CLASS, record.files))
        return queued

    def running_context(
        self, running: Mapping[str, WorkEntry], open_pr_files: frozenset[str] | None
    ) -> EligibilityContext:
        # why: a queued resume launches on its own slot ahead of the queue, so a card picked meanwhile for another
        # why: slot would end up running beside it
        return build_running_context({**self.queued_by_slot(), **running}, open_pr_files)

    def holds_finished_flow(self, slot_id: str) -> bool:
        if not self._card_launches_wired:
            return False
        # why: a resume refused for a missing launch record parks the card with no flow state left to read, and the
        # why: card's own record turns idle once another slot launches it, so the parked slot is read from the ledger
        return slot_id in self.queued_by_slot() or self._resume_failed_since_launch(slot_id)

    def waiting_rows(self) -> tuple[WaitingEntry, ...]:
        if not self._card_launches_wired:
            return ()
        rows = [
            WaitingEntry(card_id, RESUME_PICK_CLASS, _waiting_reason(record))
            for card_id, record in sorted(read_resume_records(self._path).items())
            if record.state != RESUME_IDLE
        ]
        return tuple(rows)

    def _resume_failed_since_launch(self, slot_id: str) -> bool:
        failed = False
        for row in self._card_stages.ledger.rows():
            if row.get("kind") != LAUNCH_ROW or row.get("slot_id") != slot_id:
                continue
            if row.get("outcome") == LAUNCHED_OUTCOME:
                # why: a draft row records a finished job with no flow child, so it leaves the slot's flow as it was
                failed = failed and row.get("entry_class") == DRAFTING_PICK_CLASS
            elif row.get("entry_class") == RESUME_PICK_CLASS:
                failed = True
        return failed

    def _park(self, card_id: str, row: SlotRow | None, record: ResumeRecord, now: float) -> None:
        agent, model = (row.agent, row.model) if row is not None else ("", "")
        parked = StageRecord(record.slot_id, card_id, STAGE_CARD_PARKED, agent, model, OUTCOME_STOPPED, record.reason)
        self._card_stages.log.append(parked, now)
        entry = WorkEntry(card_id, RESUME_PICK_CLASS, record.files)
        park_halted_card(self._card_stages.ledger, self._card_stages.card_moves, record.slot_id, entry, now)
        # why: the slot is read as holding a finished flow from this row, which only a refused launch wrote already
        if not self._resume_failed_since_launch(record.slot_id):
            unlaunched = LaunchRecord(
                record.slot_id, card_id, RESUME_PICK_CLASS, FAILED_OUTCOME, now, (), record.files, agent, model
            )
            self._card_stages.ledger.append_row(unlaunched.to_row())
        self._store(card_id, replace(record, state=RESUME_PARKED))

    def _store(self, card_id: str, record: ResumeRecord) -> None:
        records = read_resume_records(self._path)
        records[card_id] = record
        write_resume_records(self._path, records)
