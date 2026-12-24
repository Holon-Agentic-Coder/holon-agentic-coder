from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

from sandbox_executor.orchestration.flow_exit import LaunchedFlowState, slot_state_path
from sandbox_executor.orchestration.launch_ledger import FAILED_OUTCOME, LAUNCH_ROW, LAUNCHED_OUTCOME, LaunchRecord
from sandbox_executor.orchestration.slot_card_flows import CardFlowFinder, content_fingerprint, discovered_hold
from sandbox_executor.orchestration.slot_card_moves import card_id_for_entry
from sandbox_executor.orchestration.slot_card_parking import DEFAULT_CARD_MAX_ATTEMPTS, STAGE_CARD_PARKED, CardAttempt
from sandbox_executor.orchestration.slot_drafting import DRAFTING_PICK_CLASS
from sandbox_executor.orchestration.slot_exit_settlement import park_halted_card
from sandbox_executor.orchestration.slot_lifecycle import OUTCOME_STOPPED, StageRecord
from sandbox_executor.orchestration.slot_resume_parking import REASON_RESUME_PARKED as REASON_RESUME_PARKED
from sandbox_executor.orchestration.slot_resume_parking import (
    HeldSplit,
    HoldInputs,
    checkpoint_for_card,
    flow_checkpoint,
    hold_card,
    split_held_cards,
)
from sandbox_executor.orchestration.slot_resume_parking import checkpoint_beside as checkpoint_beside
from sandbox_executor.orchestration.slot_resume_records import RESUME_IDLE as RESUME_IDLE
from sandbox_executor.orchestration.slot_resume_records import RESUME_PARKED as RESUME_PARKED
from sandbox_executor.orchestration.slot_resume_records import RESUME_QUEUED as RESUME_QUEUED
from sandbox_executor.orchestration.slot_resume_records import SLOT_RESUMES_FILE as SLOT_RESUMES_FILE
from sandbox_executor.orchestration.slot_resume_records import ResumeRecord as ResumeRecord
from sandbox_executor.orchestration.slot_resume_records import ResumeRecordsUnreadable, update_resume_records
from sandbox_executor.orchestration.slot_resume_records import read_resume_records as read_resume_records
from sandbox_executor.orchestration.slot_resume_records import write_resume_records as write_resume_records
from sandbox_executor.orchestration.slot_stage_runner import CardStages
from sandbox_executor.orchestration.slot_status import WaitingEntry
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import (
    RESUME_PICK_CLASS,
    EligibilityContext,
    WorkEntry,
    build_running_context,
)

FINISHED_FLOW_CLASS = "ready"


def _launched_card_state(launch: LaunchedFlowState | None, slot_id: str, slug: str) -> Path | str:
    if launch is None:
        return f"resume refused: slot {slot_id} has no launch record"
    card_state_name = slot_state_path(launch.state_path.parent, slug).name
    if launch.state_path.name != card_state_name:
        return f"resume refused: slot {slot_id} last launched {launch.state_path.name}, not {card_state_name}"
    return launch.state_path


def resume_checkpoint_or_refusal(
    launch: LaunchedFlowState | None, slot_id: str, slug: str, launch_copy: Path, recorded_checkpoint: str = ""
) -> Path | str:
    # why: a checkpoint recorded when the card halted names its flow even after the slot launched another card
    card_state = None if recorded_checkpoint else _launched_card_state(launch, slot_id, slug)
    if isinstance(card_state, str):
        return card_state
    if not launch_copy.is_file():
        return f"resume refused: launch copy {launch_copy} is missing"
    if card_state is not None:
        return checkpoint_for_card(card_state, slug)
    recorded = Path(recorded_checkpoint)
    return recorded if recorded.is_file() else f"resume refused: checkpoint {recorded} is missing"


def resume_argv(
    row: SlotRow, launch_copy: Path, checkpoint: Path, target_worktree: Path, stage_options: Sequence[str] = ()
) -> list[str]:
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
        *stage_options,
    ]


def _waiting_reason(record: ResumeRecord) -> str:
    if record.state == RESUME_PARKED:
        return f"{REASON_RESUME_PARKED}; {record.reason}"
    return f"resume {record.resumes} of {DEFAULT_CARD_MAX_ATTEMPTS} waiting for slot {record.slot_id}"


def _unavailable_slot(slot_id: str, row: SlotRow | None) -> str | None:
    if row is None:
        return f"slot {slot_id} is no longer in the slot table"
    return None if row.enabled else f"slot {slot_id} is disabled"


def _resumes_of(earlier: ResumeRecord | None) -> int:
    return earlier.resumes if earlier is not None else 0


def _queue_halt(records: dict[str, ResumeRecord], card_id: str, halt: ResumeRecord, row: SlotRow | None) -> str | None:
    resumes = _resumes_of(records.get(card_id))
    # why: a pass launches a resume only on its own slot while the table lists it enabled, so a resume queued for
    # why: any other slot would wait for ever
    parked_for = halt.halt_cause if resumes >= DEFAULT_CARD_MAX_ATTEMPTS else _unavailable_slot(halt.slot_id, row)
    if parked_for is None:
        records[card_id] = replace(halt, resumes=resumes + 1)
    return parked_for


def _record_launched(records: dict[str, ResumeRecord], card_id: str) -> None:
    record = records.get(card_id)
    if record is not None and record.state != RESUME_IDLE:
        records[card_id] = replace(record, state=RESUME_IDLE, reason="")


def _record_flow_end(records: dict[str, ResumeRecord], card_id: str, flow_class: str) -> None:
    record = records.pop(card_id, None)
    if record is not None and flow_class != FINISHED_FLOW_CLASS:
        # why: a process that died between a resume's spawn and its launch note left the record queued, and a
        # why: flow that then ends any other way must not be resumed
        records[card_id] = replace(record, state=RESUME_IDLE, reason="")


def _reset_resumes(records: dict[str, ResumeRecord], card_id: str) -> None:
    record = records.get(card_id)
    if record is not None and record.resumes:
        records[card_id] = replace(record, resumes=0)


class SlotResumes:
    def __init__(
        self,
        state_dir: str | Path,
        card_stages: CardStages,
        card_launches_wired: bool,
        *,
        flow_state_dir: str | Path | None = None,
        flows: CardFlowFinder | None = None,
    ) -> None:
        self._path = Path(state_dir) / SLOT_RESUMES_FILE
        self._card_stages = card_stages
        self._card_launches_wired = card_launches_wired
        self._flow_state_dir = Path(flow_state_dir if flow_state_dir is not None else state_dir)
        self._flows = flows
        self._held_unreadable: tuple[str, ...] = ()

    def halted(self, slot_id: str, row: SlotRow | None, entry: WorkEntry | None, halt_cause: str, now: float) -> bool:
        if not self._card_launches_wired:
            return False
        if entry is None or card_id_for_entry(entry.entry_id) is None:
            # why: only a card flow leaves a launch copy and a checkpoint, and a launch without a card would hand the
            # why: slot id to the flow as its intent file
            park_halted_card(self._card_stages.ledger, self._card_stages.card_moves, slot_id, entry, now)
            return True
        checkpoint = flow_checkpoint(self._flow_state_dir, slot_id)
        halt = ResumeRecord(slot_id, entry.files, 0, halt_cause, RESUME_QUEUED, checkpoint=checkpoint)
        try:
            parked_for = update_resume_records(
                self._path, lambda records: _queue_halt(records, entry.entry_id, halt, row)
            )
        except ResumeRecordsUnreadable:
            park_halted_card(self._card_stages.ledger, self._card_stages.card_moves, slot_id, entry, now)
            return True
        if parked_for is not None:
            self._park(
                entry.entry_id, row, lambda earlier: replace(halt, resumes=_resumes_of(earlier), reason=parked_for), now
            )
        return True

    def park_unlaunchable(self, rows: Mapping[str, SlotRow], running: Collection[str], now: float) -> None:
        if not self._card_launches_wired:
            return
        for card_id, record in (self._readable_records() or {}).items():
            row = rows.get(record.slot_id)
            parked_for = _unavailable_slot(record.slot_id, row)
            # why: a process that died between a resume's spawn and its launch note left the record queued over a
            # why: running flow, and that flow settles the card when it ends
            if record.state == RESUME_QUEUED and parked_for is not None and record.slot_id not in running:
                self._park(
                    card_id,
                    row,
                    lambda earlier, unparked=record, cause=parked_for: replace(earlier or unparked, reason=cause),
                    now,
                )

    def refused(self, attempt: CardAttempt, detail: str) -> None:
        row, entry = attempt.row, attempt.entry
        # why: another process can clear the record between the queued read and this refusal
        cleared = ResumeRecord(row.slot_id, entry.files, 0, "", RESUME_QUEUED)
        self._park(
            entry.entry_id,
            row,
            lambda earlier: replace(earlier or cleared, slot_id=row.slot_id, reason=detail),
            attempt.now,
        )

    def card_launched(self, card_id: str) -> None:
        with suppress(ResumeRecordsUnreadable):
            update_resume_records(self._path, lambda records: _record_launched(records, card_id))

    def flow_ended(self, entry: WorkEntry | None, flow_class: str) -> None:
        if entry is not None:
            with suppress(ResumeRecordsUnreadable):
                update_resume_records(self._path, lambda records: _record_flow_end(records, entry.entry_id, flow_class))

    def flow_held(self, entry: WorkEntry | None, slot_id: str, halt_cause: str, *, reached_ready: bool = False) -> None:
        if not self._card_launches_wired or entry is None or card_id_for_entry(entry.entry_id) is None:
            return
        checkpoint = flow_checkpoint(self._flow_state_dir, slot_id)
        held = ResumeRecord(slot_id, entry.files, 0, halt_cause, RESUME_PARKED, halt_cause, checkpoint)
        # why: a flow that reached ready used its resumes well, so its next halt starts a fresh count
        kept_resumes = (lambda earlier: 0) if reached_ready else _resumes_of
        with suppress(ResumeRecordsUnreadable):
            hold_card(self._path, entry.entry_id, lambda earlier: replace(held, resumes=kept_resumes(earlier)))

    def flow_reached_ready(self, entry: WorkEntry | None) -> None:
        if entry is not None:
            with suppress(ResumeRecordsUnreadable):
                update_resume_records(self._path, lambda records: _reset_resumes(records, entry.entry_id))

    def split_held(
        self,
        entries: Iterable[WorkEntry],
        cards_by_id: Mapping[str, Mapping[str, object]],
        running: Mapping[str, WorkEntry],
        *,
        persist: bool,
    ) -> HeldSplit:
        entries = list(entries)
        if not self._card_launches_wired:
            return HeldSplit(entries, ())
        launch_rows = self._card_stages.ledger.rows() if self._flows is not None else []
        inputs = HoldInputs(
            fingerprint_of=lambda entry: self._hold_fingerprint(entry, cards_by_id.get(entry.entry_id)),
            flow_hold_of=lambda entry, earlier: self._flow_hold(entry, earlier, launch_rows, cards_by_id),
            running=frozenset(entry.entry_id for entry in running.values()),
        )
        try:
            split = split_held_cards(self._path, entries, inputs, persist=persist)
        except ResumeRecordsUnreadable:
            self._held_unreadable = tuple(entry.entry_id for entry in entries)
            return HeldSplit([], self._held_unreadable)
        self._held_unreadable = ()
        return split

    def queued_by_slot(self) -> dict[str, WorkEntry]:
        queued: dict[str, WorkEntry] = {}
        if self._card_launches_wired:
            for card_id, record in (self._readable_records() or {}).items():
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
        try:
            records = read_resume_records(self._path)
        except ResumeRecordsUnreadable as exc:
            stopped = f"{exc}; no card launches or resumes"
            return tuple(WaitingEntry(card_id, RESUME_PICK_CLASS, stopped) for card_id in self._held_unreadable)
        rows = [
            WaitingEntry(card_id, RESUME_PICK_CLASS, _waiting_reason(record))
            for card_id, record in sorted(records.items())
            if record.state != RESUME_IDLE
        ]
        return tuple(rows)

    def _readable_records(self) -> dict[str, ResumeRecord] | None:
        try:
            return read_resume_records(self._path)
        except ResumeRecordsUnreadable:
            return None

    def _hold_fingerprint(self, entry: WorkEntry, card_payload: Mapping[str, object] | None) -> str:
        if self._flows is not None:
            return self._flows.hold_fingerprint(entry, card_payload)
        return content_fingerprint(entry, card_payload.get("body") if card_payload is not None else None, ())

    def _flow_hold(
        self,
        entry: WorkEntry,
        earlier: ResumeRecord | None,
        launch_rows: Sequence[Mapping[str, object]],
        cards_by_id: Mapping[str, Mapping[str, object]],
    ) -> ResumeRecord | None:
        if self._flows is None:
            return None
        set_aside = frozenset(earlier.set_aside_branches) if earlier is not None else frozenset()
        evidence = self._flows.existing_flow(entry, launch_rows, earlier is not None, set_aside=set_aside)
        if not evidence.found:
            return None
        return discovered_hold(
            evidence, earlier, entry.files, self._hold_fingerprint(entry, cards_by_id.get(entry.entry_id))
        )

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

    def _park(
        self, card_id: str, row: SlotRow | None, parked_from: Callable[[ResumeRecord | None], ResumeRecord], now: float
    ) -> None:
        agent, model = (row.agent, row.model) if row is not None else ("", "")
        # why: the hold is written before the card moves, so a process stopped in between never leaves it unheld
        try:
            record = hold_card(self._path, card_id, parked_from)
        except ResumeRecordsUnreadable:
            record = parked_from(None)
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
