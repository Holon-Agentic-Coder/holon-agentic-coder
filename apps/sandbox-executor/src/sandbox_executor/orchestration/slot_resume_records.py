from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
from collections.abc import Callable, Generator, Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.slot_card_moves import card_id_for_entry

SLOT_RESUMES_FILE = "slot-resumes.json"
RESUME_QUEUED = "queued"
RESUME_PARKED = "parked"
RESUME_IDLE = "idle"
_RESUME_STATES = frozenset({RESUME_QUEUED, RESUME_PARKED, RESUME_IDLE})
_LOCK_SUFFIX = ".lock"
_BRANCH_LIST_KEYS = ("held_branches", "set_aside_branches")
_CONTEXT_KEY = "context"
_INTENT_DATA_KEY = "intent_data"
LAUNCH_LINEAGE_KEYS = frozenset({"slug", "target_branch"})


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
    held_branches: tuple[str, ...] = ()
    set_aside_branches: tuple[str, ...] = ()


def carried_from(record: ResumeRecord, earlier: ResumeRecord | None, *, resumes: int | None = None) -> ResumeRecord:
    kept_resumes = earlier.resumes if earlier is not None else 0
    # why: a branch a release set aside stays aside when the flow launched after it halts and its record is rebuilt
    set_aside = earlier.set_aside_branches if earlier is not None else ()
    return replace(record, resumes=kept_resumes if resumes is None else resumes, set_aside_branches=set_aside)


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


def _branch_names_from_raw(raw: Mapping[str, object], key: str) -> tuple[str, ...] | None:
    names = raw.get(key, [])
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        return None
    return tuple(str(name) for name in names)


def _branch_lists_from_raw(raw: Mapping[str, object]) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    held, set_aside = (_branch_names_from_raw(raw, key) for key in _BRANCH_LIST_KEYS)
    return None if held is None or set_aside is None else (held, set_aside)


def _record_from_raw(raw: object) -> ResumeRecord | None:
    if not isinstance(raw, dict):
        return None
    slot_id, files, resumes = raw.get("slot_id"), raw.get("files"), raw.get("resumes")
    halt_cause, state, reason = raw.get("halt_cause"), raw.get("state"), raw.get("reason")
    if not (isinstance(slot_id, str) and isinstance(halt_cause, str) and isinstance(reason, str)):
        return None
    if not isinstance(state, str) or state not in _RESUME_STATES or type(resumes) is not int:
        return None
    hold_fields, branch_lists = _hold_fields_from_raw(raw), _branch_lists_from_raw(raw)
    if not isinstance(files, list) or hold_fields is None or branch_lists is None:
        return None
    names = tuple(str(name) for name in files)
    return ResumeRecord(slot_id, names, resumes, halt_cause, state, reason, *hold_fields, *branch_lists)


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


@contextlib.contextmanager
def _resume_records_lock(path: Path) -> Generator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path.with_name(path.name + _LOCK_SUFFIX), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        # why: a dead holder releases the flock with its descriptor, so no stale lock can block a later writer
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def update_resume_records[Result](path: Path, change: Callable[[dict[str, ResumeRecord]], Result]) -> Result:
    # why: flock is not reentrant for a second descriptor, so a change must never call back into this function
    with _resume_records_lock(path):
        records = read_resume_records(path)
        before = dict(records)
        result = change(records)
        if records != before:
            write_resume_records(path, records)
        return result


def recorded_checkpoint_intent(checkpoint_data: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    context = (checkpoint_data or {}).get(_CONTEXT_KEY)
    intent = context.get(_INTENT_DATA_KEY) if isinstance(context, dict) else None
    return intent if isinstance(intent, dict) else None


def drafted_fields(intent: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in intent.items() if key not in LAUNCH_LINEAGE_KEYS}


def checkpoint_lacks_drafted_intent(
    drafted_intent: Mapping[str, Any] | None, checkpoint_data: Mapping[str, Any] | None
) -> bool:
    recorded = recorded_checkpoint_intent(checkpoint_data)
    if drafted_intent is None or recorded is None:
        return False
    return any(key not in recorded or recorded[key] != value for key, value in drafted_fields(drafted_intent).items())
