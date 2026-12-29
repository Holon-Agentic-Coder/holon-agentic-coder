from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.flow_exit import recorded_launch
from sandbox_executor.orchestration.slot_card_moves import card_id_for_entry
from sandbox_executor.orchestration.slot_resume_records import (
    LAUNCH_LINEAGE_KEYS,
    RESUME_IDLE,
    RESUME_PARKED,
    RESUME_QUEUED,
    ResumeRecord,
    drafted_fields,
    read_resume_records,
    recorded_checkpoint_intent,
    update_resume_records,
)
from sandbox_executor.orchestration.slot_resume_records import SLOT_RESUMES_FILE as SLOT_RESUMES_FILE
from sandbox_executor.orchestration.slot_resume_records import ResumeRecordsUnreadable as ResumeRecordsUnreadable
from sandbox_executor.orchestration.slot_resume_records import write_resume_records as write_resume_records
from sandbox_executor.orchestration.slot_status import WaitingEntry
from sandbox_executor.orchestration.work_queue import RESUME_PICK_CLASS, WorkEntry

REASON_RESUME_PARKED = "resume parked"
HOLD_FINGERPRINT_FORM = "content-v3:"
RESUME_FROM_COMPLETED_STAGE = "review"
_STATE_PREFIX = "state-"
_CHECKPOINT_PREFIX = "checkpoint-"
_CHECKPOINT_PATTERN = "checkpoint-*.json"
_COMPLETED_STAGE = "completed"
_CURRENT_STAGE_KEY = "current_stage"
_INTENT_SLUG_KEY = "intent_slug"
_TARGET_BRANCH_KEY = "target_branch"


def checkpoint_beside(state_path: Path) -> Path:
    # why: the engine names a flow's state file and its checkpoint from one sanitised slug in one directory, and this
    # why: package cannot import the engine helper that says so
    checkpoint_name = _CHECKPOINT_PREFIX + state_path.name.removeprefix(_STATE_PREFIX)
    return state_path.with_name(checkpoint_name)


def read_checkpoint_data(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return raw if isinstance(raw, dict) else None


def _modified_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return -1


def sub_intent_checkpoint(directory: Path, slug: str) -> Path | None:
    recording_slug = [
        candidate
        for candidate in sorted(directory.glob(_CHECKPOINT_PATTERN))
        if (read_checkpoint_data(candidate) or {}).get(_INTENT_SLUG_KEY) == slug
    ]
    # why: a launch slug names one card on one slot, so two checkpoints recording it are one flow saved twice and the
    # why: newest is the one it continues
    return max(recording_slug, key=_modified_ns, default=None)


def checkpoint_for_card(state_path: Path, slug: str) -> Path | str:
    beside = checkpoint_beside(state_path)
    if beside.is_file():
        return beside
    # why: the engine names a sub-intent's checkpoint after its intent branch, which the launch copy does not record
    found = sub_intent_checkpoint(state_path.parent, slug)
    if found is not None:
        return found
    return (
        f"resume refused: checkpoint {beside} is missing and no checkpoint in {state_path.parent} "
        f"records intent slug {slug}"
    )


def flow_checkpoint(flow_state_dir: Path, slot_id: str) -> str:
    launch = recorded_launch(flow_state_dir, slot_id)
    if launch is None:
        return ""
    slug = launch.state_path.stem.removeprefix(_STATE_PREFIX)
    found = checkpoint_for_card(launch.state_path, slug)
    return str(found) if isinstance(found, Path) else ""


def resume_stage_options(checkpoint_data: Mapping[str, Any] | None) -> tuple[str, ...]:
    # why: the engine restarts a completed checkpoint from Stage 1 unless a start stage is named
    if checkpoint_data is not None and checkpoint_data.get(_CURRENT_STAGE_KEY) == _COMPLETED_STAGE:
        return ("--from-stage", RESUME_FROM_COMPLETED_STAGE)
    return ()


def _recorded_target_branch(checkpoint_data: Mapping[str, Any] | None, default_branch: str) -> str:
    branch = (recorded_checkpoint_intent(checkpoint_data) or {}).get(_TARGET_BRANCH_KEY)
    return branch if isinstance(branch, str) and branch else default_branch


class _FlowStartUnconfirmed(Exception):
    pass


def _target_branch_of_the_flow_start(
    checkpoint: Path, checkpoint_data: Mapping[str, Any] | None, default_branch: str
) -> str:
    # why: the launch check imports this package and must load no flow module, so the record module loads at a resume
    from sandbox_executor.flow.stages.flow_start_record import _FlowStartRecordError, _recorded_flow_start

    try:
        host_record = _recorded_flow_start(str(checkpoint), checkpoint_data)
    except _FlowStartRecordError as unreadable_record:
        raise _FlowStartUnconfirmed(str(unreadable_record)) from unreadable_record
    if host_record is not None:
        return host_record.target_branch
    return _recorded_target_branch(checkpoint_data, default_branch)


def launch_copy_with_target_branch(
    launch_copy: Path, checkpoint_data: Mapping[str, Any] | None, default_branch: str, checkpoint: Path
) -> str | None:
    launched_intent = read_checkpoint_data(launch_copy)
    if launched_intent is None:
        return f"resume refused: launch copy {launch_copy} cannot be read to fill {_TARGET_BRANCH_KEY}"
    if _TARGET_BRANCH_KEY in launched_intent:
        return None
    # why: the engine refuses a resume whose intent file lacks a field its checkpoint records
    try:
        launched_intent[_TARGET_BRANCH_KEY] = _target_branch_of_the_flow_start(
            checkpoint, checkpoint_data, default_branch
        )
    except _FlowStartUnconfirmed as unreadable_record:
        return f"resume refused: {unreadable_record}"
    try:
        launch_copy.write_text(json.dumps(launched_intent, indent=2), encoding="utf-8")
    except OSError:
        return f"resume refused: launch copy {launch_copy} lacks {_TARGET_BRANCH_KEY} and cannot be written"
    return None


def launch_copy_with_amended_intent(launch_copy: Path, drafted_intent: Mapping[str, Any] | None) -> bool | str:
    launched_intent = read_checkpoint_data(launch_copy)
    if drafted_intent is None or launched_intent is None:
        return False
    if drafted_fields(drafted_intent) == drafted_fields(launched_intent):
        return False
    kept = {key: launched_intent[key] for key in LAUNCH_LINEAGE_KEYS if key in launched_intent}
    try:
        launch_copy.write_text(json.dumps({**drafted_intent, **kept}, indent=2), encoding="utf-8")
    except OSError:
        return f"resume refused: launch copy {launch_copy} cannot be rewritten with the amended intent"
    return True


def hold_card(
    records_path: Path, card_id: str, held_from: Callable[[ResumeRecord | None], ResumeRecord]
) -> ResumeRecord:
    def hold(records: dict[str, ResumeRecord]) -> ResumeRecord:
        record = held_from(records.get(card_id))
        kept_checkpoint = record.checkpoint if record.checkpoint and Path(record.checkpoint).is_file() else ""
        records[card_id] = replace(record, state=RESUME_PARKED, checkpoint=kept_checkpoint, fingerprint="")
        return records[card_id]

    return update_resume_records(records_path, hold)


@dataclass(frozen=True)
class HoldInputs:
    fingerprint_of: Callable[[WorkEntry], str]
    flow_hold_of: Callable[[WorkEntry, ResumeRecord | None], ResumeRecord | None]
    running: frozenset[str] = frozenset()


@dataclass(frozen=True)
class HeldSplit:
    launchable: list[WorkEntry]
    held: tuple[str, ...]
    discovered: tuple[WaitingEntry, ...] = ()


def _released_on_changed_inputs(
    record: ResumeRecord, flow_hold: Callable[[], ResumeRecord | None], fingerprint: str
) -> ResumeRecord:
    released = replace(record, reason="", fingerprint="", resumes=0)
    if record.checkpoint and Path(record.checkpoint).is_file():
        return replace(released, state=RESUME_QUEUED)
    hold = flow_hold()
    if hold is None:
        return replace(released, state=RESUME_IDLE, found="")
    if hold.checkpoint:
        return replace(
            released, state=RESUME_QUEUED, slot_id=hold.slot_id, checkpoint=hold.checkpoint, found=hold.found
        )
    # why: a flow whose checkpoint, launch copy or slot is missing cannot resume and must not start a second flow
    return replace(
        record,
        reason=hold.reason,
        found=hold.found,
        held_branches=hold.held_branches,
        fingerprint=fingerprint,
        resumes=0,
    )


@dataclass
class _HeldSplitPass:
    records: dict[str, ResumeRecord]
    inputs: HoldInputs
    persist: bool
    launchable: list[WorkEntry] = field(default_factory=list)
    held: list[str] = field(default_factory=list)
    discovered: list[WaitingEntry] = field(default_factory=list)

    def split(self, entries: Iterable[WorkEntry]) -> HeldSplit:
        for entry in entries:
            self.place(entry)
        return HeldSplit(self.launchable, tuple(self.held), tuple(self.discovered))

    def place(self, entry: WorkEntry) -> None:
        record = self.records.get(entry.entry_id)
        # why: a queued resume launches only on its own slot, so the card must not start fresh on another one
        if record is not None and record.state == RESUME_QUEUED:
            return
        if record is not None and record.state == RESUME_PARKED:
            self._place_parked(entry, record)
        elif card_id_for_entry(entry.entry_id) is None or entry.entry_id in self.inputs.running:
            self.launchable.append(entry)
        else:
            self._place_untracked(entry, record)

    def _place_untracked(self, entry: WorkEntry, record: ResumeRecord | None) -> None:
        hold = self.inputs.flow_hold_of(entry, record)
        if hold is None:
            self.launchable.append(entry)
            return
        self.held.append(entry.entry_id)
        if self.persist:
            self.records[entry.entry_id] = hold
        else:
            self.discovered.append(
                WaitingEntry(entry.entry_id, RESUME_PICK_CLASS, f"{REASON_RESUME_PARKED}; {hold.reason}")
            )

    def _place_parked(self, entry: WorkEntry, record: ResumeRecord) -> None:
        fingerprint = self.inputs.fingerprint_of(entry)
        if not self.persist or record.fingerprint == fingerprint:
            self.held.append(entry.entry_id)
            return
        if not record.fingerprint.startswith(HOLD_FINGERPRINT_FORM):
            # why: a fingerprint of an earlier form cannot tell a changed input from a changed form, so it is recorded
            self.records[entry.entry_id] = replace(record, fingerprint=fingerprint)
            self.held.append(entry.entry_id)
            return
        released = _released_on_changed_inputs(record, lambda: self.inputs.flow_hold_of(entry, record), fingerprint)
        self.records[entry.entry_id] = released
        if released.state == RESUME_IDLE:
            self.launchable.append(entry)
        elif released.state == RESUME_PARKED:
            self.held.append(entry.entry_id)


def split_held_cards(
    records_path: Path, entries: Iterable[WorkEntry], inputs: HoldInputs, *, persist: bool
) -> HeldSplit:
    entries = list(entries)
    if not persist:
        return _HeldSplitPass(read_resume_records(records_path), inputs, persist=False).split(entries)
    return update_resume_records(
        records_path, lambda records: _HeldSplitPass(records, inputs, persist=True).split(entries)
    )


def _set_aside_message(set_aside: tuple[str, ...]) -> str:
    if not set_aside:
        return "the next pass holds it again unless no flow is found"
    return (
        f"set aside {', '.join(set_aside)}; the next pass holds it again on any other branch, state file or checkpoint"
    )


def _released_record(card_id: str, record: ResumeRecord | None) -> tuple[ResumeRecord, str]:
    if record is None or record.state != RESUME_PARKED:
        raise ValueError(f"card {card_id} is not held")
    released = replace(record, reason="", fingerprint="", resumes=0)
    if record.checkpoint:
        return replace(
            released, state=RESUME_QUEUED
        ), f"released card {card_id} (resume queued on slot {record.slot_id})"
    # why: only the branches a hold named are set aside, so the next pass still holds the card on any other trace
    set_aside = tuple(dict.fromkeys((*record.set_aside_branches, *record.held_branches)))
    found = f"; {record.found}" if record.found else ""
    message = f"released card {card_id} (no checkpoint{found}; {_set_aside_message(record.held_branches)})"
    return replace(released, state=RESUME_IDLE, set_aside_branches=set_aside), message


def release_held_card(records_path: Path, card_id: str) -> str:
    def release(records: dict[str, ResumeRecord]) -> str:
        records[card_id], message = _released_record(card_id, records.get(card_id))
        return message

    return update_resume_records(records_path, release)
