from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.flow_exit import recorded_launch
from sandbox_executor.orchestration.slot_card_moves import card_id_for_entry
from sandbox_executor.orchestration.slot_status import WaitingEntry
from sandbox_executor.orchestration.work_queue import RESUME_PICK_CLASS, WorkEntry

SLOT_RESUMES_FILE = "slot-resumes.json"
RESUME_QUEUED = "queued"
RESUME_PARKED = "parked"
RESUME_IDLE = "idle"
REASON_RESUME_PARKED = "resume parked"
HOLD_FINGERPRINT_FORM = "content-v2:"
RESUME_FROM_COMPLETED_STAGE = "review"
_RESUME_STATES = frozenset({RESUME_QUEUED, RESUME_PARKED, RESUME_IDLE})
_STATE_PREFIX = "state-"
_CHECKPOINT_PREFIX = "checkpoint-"
_CHECKPOINT_PATTERN = "checkpoint-*.json"
_COMPLETED_STAGE = "completed"
_CURRENT_STAGE_KEY = "current_stage"
_INTENT_SLUG_KEY = "intent_slug"
_CONTEXT_KEY = "context"
_INTENT_DATA_KEY = "intent_data"
_TARGET_BRANCH_KEY = "target_branch"
_LAUNCH_SLUG_KEY = "slug"
_KEPT_LAUNCH_KEYS = frozenset({_LAUNCH_SLUG_KEY, _TARGET_BRANCH_KEY})


def checkpoint_beside(state_path: Path) -> Path:
    # why: the engine names a flow's state file and its checkpoint from one sanitised slug in one directory, and this
    # why: package cannot import the engine helper that says so
    checkpoint_name = _CHECKPOINT_PREFIX + state_path.name.removeprefix(_STATE_PREFIX)
    return state_path.with_name(checkpoint_name)


@dataclass(frozen=True)
class ResumeRecord:
    slot_id: str
    files: tuple[str, ...]
    resumes: int
    halt_cause: str
    state: str
    reason: str = ""
    checkpoint: str = ""
    fingerprint: str = ""
    found: str = ""


class ResumeRecordsUnreadable(ValueError):
    def __init__(self, path: Path) -> None:
        super().__init__(f"resume records file {path} cannot be read")
        self.path = path


def _hold_fields_from_raw(raw: Mapping[str, object]) -> tuple[str, str, str] | None:
    hold_fields = (raw.get("checkpoint", ""), raw.get("fingerprint", ""), raw.get("found", ""))
    if not all(isinstance(field, str) for field in hold_fields):
        return None
    checkpoint, fingerprint, found = hold_fields
    return str(checkpoint), str(fingerprint), str(found)


def _record_from_raw(raw: object) -> ResumeRecord | None:
    if not isinstance(raw, dict):
        return None
    slot_id, files, resumes = raw.get("slot_id"), raw.get("files"), raw.get("resumes")
    halt_cause, state, reason = raw.get("halt_cause"), raw.get("state"), raw.get("reason")
    if not (isinstance(slot_id, str) and isinstance(halt_cause, str) and isinstance(reason, str)):
        return None
    if not isinstance(state, str) or state not in _RESUME_STATES or type(resumes) is not int:
        return None
    hold_fields = _hold_fields_from_raw(raw)
    if not isinstance(files, list) or hold_fields is None:
        return None
    names = tuple(str(name) for name in files)
    return ResumeRecord(slot_id, names, resumes, halt_cause, state, reason, *hold_fields)


def read_resume_records(path: Path) -> dict[str, ResumeRecord]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ResumeRecordsUnreadable(path) from exc
    if not isinstance(raw, dict):
        raise ResumeRecordsUnreadable(path)
    parsed = {card_id: _record_from_raw(item) for card_id, item in raw.items() if card_id_for_entry(card_id)}
    # why: a damaged record must stop every write, since rewriting the file would drop it without a trace
    if any(record is None for record in parsed.values()):
        raise ResumeRecordsUnreadable(path)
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
    context = (checkpoint_data or {}).get(_CONTEXT_KEY)
    intent = context.get(_INTENT_DATA_KEY) if isinstance(context, dict) else None
    branch = intent.get(_TARGET_BRANCH_KEY) if isinstance(intent, dict) else None
    return branch if isinstance(branch, str) and branch else default_branch


def launch_copy_with_target_branch(
    launch_copy: Path, checkpoint_data: Mapping[str, Any] | None, default_branch: str
) -> str | None:
    launched_intent = read_checkpoint_data(launch_copy)
    if launched_intent is None:
        return f"resume refused: launch copy {launch_copy} cannot be read to fill {_TARGET_BRANCH_KEY}"
    if _TARGET_BRANCH_KEY in launched_intent:
        return None
    # why: the engine refuses a resume whose intent file lacks a field its checkpoint records
    launched_intent[_TARGET_BRANCH_KEY] = _recorded_target_branch(checkpoint_data, default_branch)
    try:
        launch_copy.write_text(json.dumps(launched_intent, indent=2), encoding="utf-8")
    except OSError:
        return f"resume refused: launch copy {launch_copy} lacks {_TARGET_BRANCH_KEY} and cannot be written"
    return None


def _drafted_fields(intent: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in intent.items() if key not in _KEPT_LAUNCH_KEYS}


def launch_copy_with_amended_intent(launch_copy: Path, drafted_intent: Mapping[str, Any] | None) -> bool | str:
    launched_intent = read_checkpoint_data(launch_copy)
    if drafted_intent is None or launched_intent is None:
        return False
    if _drafted_fields(drafted_intent) == _drafted_fields(launched_intent):
        return False
    kept = {key: launched_intent[key] for key in _KEPT_LAUNCH_KEYS if key in launched_intent}
    try:
        launch_copy.write_text(json.dumps({**drafted_intent, **kept}, indent=2), encoding="utf-8")
    except OSError:
        return f"resume refused: launch copy {launch_copy} cannot be rewritten with the amended intent"
    return True


def hold_card(records_path: Path, card_id: str, record: ResumeRecord) -> None:
    kept_checkpoint = record.checkpoint if record.checkpoint and Path(record.checkpoint).is_file() else ""
    records = read_resume_records(records_path)
    records[card_id] = replace(record, state=RESUME_PARKED, checkpoint=kept_checkpoint, fingerprint="")
    write_resume_records(records_path, records)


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
    return replace(record, reason=hold.reason, found=hold.found, fingerprint=fingerprint, resumes=0)


@dataclass
class _HeldSplitPass:
    records: dict[str, ResumeRecord]
    inputs: HoldInputs
    persist: bool
    launchable: list[WorkEntry] = field(default_factory=list)
    held: list[str] = field(default_factory=list)
    discovered: list[WaitingEntry] = field(default_factory=list)
    changed: bool = False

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
            self.changed = True
        else:
            self.discovered.append(
                WaitingEntry(entry.entry_id, RESUME_PICK_CLASS, f"{REASON_RESUME_PARKED}; {hold.reason}")
            )

    def _place_parked(self, entry: WorkEntry, record: ResumeRecord) -> None:
        fingerprint = self.inputs.fingerprint_of(entry)
        if not self.persist or record.fingerprint == fingerprint:
            self.held.append(entry.entry_id)
            return
        self.changed = True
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
    split = _HeldSplitPass(read_resume_records(records_path), inputs, persist)
    for entry in entries:
        split.place(entry)
    if split.changed:
        write_resume_records(records_path, split.records)
    return HeldSplit(split.launchable, tuple(split.held), tuple(split.discovered))


def release_held_card(records_path: Path, card_id: str) -> str:
    records = read_resume_records(records_path)
    record = records.get(card_id)
    if record is None or record.state != RESUME_PARKED:
        raise ValueError(f"card {card_id} is not held")
    released = replace(record, reason="", fingerprint="", resumes=0)
    if record.checkpoint and Path(record.checkpoint).is_file():
        records[card_id] = replace(released, state=RESUME_QUEUED)
        message = f"released card {card_id} (resume queued on slot {record.slot_id})"
    else:
        # why: the next pass looks for the card's flow again and holds it once more if anything of it is left
        records[card_id] = replace(released, state=RESUME_IDLE)
        found = f"; {record.found}" if record.found else ""
        message = (
            f"released card {card_id} (no checkpoint{found}; the next pass holds it again unless no flow is found)"
        )
    write_resume_records(records_path, records)
    return message
