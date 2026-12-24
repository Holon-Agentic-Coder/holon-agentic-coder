from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Generator, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.slot_card_moves import card_id_for_entry
from sandbox_executor.orchestration.slot_lifecycle import OUTCOME_STOPPED, StageRecord
from sandbox_executor.orchestration.slot_redraft import IntentReadiness
from sandbox_executor.orchestration.slot_stage_runner import (
    READINESS_RECHECK_SECONDS,
    CardStages,
    IntentWrittenAt,
    StageLog,
)
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import RESUME_PICK_CLASS, WorkEntry

DEFAULT_CARD_MAX_ATTEMPTS = 3
DEFAULT_CARD_BACKOFF_SECONDS = READINESS_RECHECK_SECONDS
CARD_PARKING_FILE = "card-parking.json"
CAUSE_ALL_CARDS_PARKED = "all_cards_parked"
STAGE_CARD_PARKED = "park"


@dataclass(frozen=True)
class CardParkingState:
    attempts: int
    cause: str
    detail: str
    parked_at: float
    backoff_until: float
    fingerprint: str
    active_slot: str | None = None


@dataclass(frozen=True)
class CardFailure:
    cause: str
    detail: str
    fingerprint: str
    row: SlotRow | None = None


@dataclass(frozen=True)
class CardAttempt:
    row: SlotRow
    entry: WorkEntry
    card_payload: Mapping[str, object] | None
    now: float


def _state_to_dict(state: CardParkingState) -> dict[str, Any]:
    return {
        "attempts": state.attempts,
        "cause": state.cause,
        "detail": state.detail,
        "parked_at": state.parked_at,
        "backoff_until": state.backoff_until,
        "fingerprint": state.fingerprint,
        "active_slot": state.active_slot,
    }


def _state_from_dict(raw: object) -> CardParkingState | None:
    if not isinstance(raw, Mapping):
        return None
    try:
        active_slot = raw.get("active_slot")
        return CardParkingState(
            attempts=int(raw["attempts"]),
            cause=str(raw["cause"]),
            detail=str(raw["detail"]),
            parked_at=float(raw["parked_at"]),
            backoff_until=float(raw["backoff_until"]),
            fingerprint=str(raw["fingerprint"]),
            active_slot=str(active_slot) if active_slot is not None else None,
        )
    except (KeyError, TypeError, ValueError):
        return None


def _cap_detail(failure: CardFailure, attempts: int, max_attempts: int) -> str:
    parts = [failure.cause]
    if failure.detail:
        parts.append(failure.detail)
    parts.append(f"attempts {attempts}/{max_attempts}")
    parts.append("cap reached")
    return "; ".join(parts)


def card_input_fingerprint(
    entry: WorkEntry,
    card_payload: Mapping[str, object] | None,
    readiness: IntentReadiness | None,
) -> str:
    intent_written_at = (
        readiness.intent_written_at(entry) if readiness is not None and isinstance(readiness, IntentWrittenAt) else None
    )
    payload = {
        "entry_id": entry.entry_id,
        "files": list(entry.files),
        "body": card_payload.get("body") if card_payload is not None else None,
        "updated_at": card_payload.get("updated_at") if card_payload is not None else None,
        "intent_written_at": intent_written_at,
    }
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class SlotCardParking:
    def __init__(
        self,
        state_dir: str | Path,
        *,
        max_attempts: int = DEFAULT_CARD_MAX_ATTEMPTS,
        backoff_seconds: float = DEFAULT_CARD_BACKOFF_SECONDS,
        stage_log: StageLog | None = None,
    ) -> None:
        self._path = Path(state_dir) / CARD_PARKING_FILE
        self._max_attempts = max_attempts
        self._backoff_seconds = backoff_seconds
        self._stage_log = stage_log

    def load(self) -> dict[str, CardParkingState]:
        if not self._path.exists():
            return {}
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, Mapping):
            return {}
        records: dict[str, CardParkingState] = {}
        for entry_id, item in raw.items():
            state = _state_from_dict(item)
            if state is not None:
                records[str(entry_id)] = state
        return records

    def _save(self, records: Mapping[str, CardParkingState]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {entry_id: _state_to_dict(state) for entry_id, state in sorted(records.items())},
            sort_keys=True,
        )
        tmp_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=self._path.parent,
                prefix=f".{CARD_PARKING_FILE}.",
                delete=False,
            ) as handle:
                tmp_name = handle.name
                handle.write(payload)
                handle.flush()
            os.replace(tmp_name, self._path)
            tmp_name = None
        finally:
            if tmp_name is not None:
                Path(tmp_name).unlink(missing_ok=True)

    def is_parked(
        self,
        entry_id: str,
        *,
        fingerprint: str,
        now: float,
        slot_id: str | None = None,
    ) -> bool:
        records = self.load()
        state = records.get(entry_id)
        if state is None:
            return False
        if state.active_slot is not None and state.active_slot != slot_id:
            return True
        if state.fingerprint != fingerprint:
            records.pop(entry_id, None)
            self._save(records)
            return False
        return state.attempts >= self._max_attempts or now < state.backoff_until

    def filter_unparked(
        self,
        entries: Iterable[WorkEntry],
        cards_by_id: Mapping[str, Mapping[str, object]],
        readiness: IntentReadiness | None,
        now: float,
    ) -> tuple[list[WorkEntry], list[WorkEntry]]:
        unparked: list[WorkEntry] = []
        parked: list[WorkEntry] = []
        for entry in entries:
            if card_id_for_entry(entry.entry_id) is None:
                unparked.append(entry)
                continue
            fingerprint = card_input_fingerprint(entry, cards_by_id.get(entry.entry_id), readiness)
            if self.is_parked(entry.entry_id, fingerprint=fingerprint, now=now):
                parked.append(entry)
            else:
                unparked.append(entry)
        return unparked, parked

    def claim_attempt(self, entry_id: str, slot_id: str, fingerprint: str, now: float) -> bool:
        if self.is_parked(entry_id, fingerprint=fingerprint, now=now, slot_id=slot_id):
            return False
        records = self.load()
        existing = records.get(entry_id)
        if existing is not None and existing.active_slot is not None and existing.active_slot != slot_id:
            return False
        if existing is not None and existing.fingerprint == fingerprint:
            updated = replace(existing, active_slot=slot_id)
        else:
            updated = CardParkingState(
                attempts=0,
                cause="",
                detail="",
                parked_at=0.0,
                backoff_until=0.0,
                fingerprint=fingerprint,
                active_slot=slot_id,
            )
        records[entry_id] = updated
        self._save(records)
        return True

    def release_attempt(self, entry_id: str, slot_id: str) -> None:
        records = self.load()
        existing = records.get(entry_id)
        if existing is None or existing.active_slot != slot_id:
            return
        if existing.attempts == 0:
            records.pop(entry_id, None)
        else:
            records[entry_id] = replace(existing, active_slot=None)
        self._save(records)

    def record_failure(
        self,
        entry_id: str,
        failure: CardFailure,
        now: float,
        stage_log: StageLog | None = None,
    ) -> CardParkingState:
        records = self.load()
        existing = records.get(entry_id)
        prior_attempts = (
            existing.attempts if existing is not None and existing.fingerprint == failure.fingerprint else 0
        )
        updated = CardParkingState(
            attempts=prior_attempts + 1,
            cause=failure.cause,
            detail=failure.detail,
            parked_at=now,
            backoff_until=now + self._backoff_seconds,
            fingerprint=failure.fingerprint,
            active_slot=None,
        )
        records[entry_id] = updated
        self._save(records)
        log = stage_log or self._stage_log
        if log is not None and updated.attempts >= self._max_attempts:
            row = failure.row
            record = StageRecord(
                slot_id=row.slot_id if row is not None else "",
                card_id=entry_id,
                stage=STAGE_CARD_PARKED,
                agent=row.agent if row is not None else "",
                model=row.model if row is not None else "",
                outcome=OUTCOME_STOPPED,
                detail=_cap_detail(failure, updated.attempts, self._max_attempts),
            )
            log.append(record, now)
        return updated

    def record_success(self, entry_id: str) -> None:
        records = self.load()
        if entry_id in records:
            records.pop(entry_id, None)
            self._save(records)

    def prepare_pass(
        self,
        entries: Iterable[WorkEntry],
        raw_cards: Iterable[Mapping[str, object]],
        readiness: IntentReadiness | None,
        now: float,
    ) -> tuple[list[WorkEntry], dict[str, Mapping[str, object]], bool]:
        cards_by_id = {str(card["entry_id"]): card for card in raw_cards if "entry_id" in card}
        unparked, parked = self.filter_unparked(entries, cards_by_id, readiness, now)
        return unparked, cards_by_id, bool(parked)

    @contextmanager
    def claimed_attempt(self, entry_id: str, slot_id: str, fingerprint: str, now: float) -> Generator[bool]:
        if not self.claim_attempt(entry_id, slot_id, fingerprint, now):
            yield False
            return
        try:
            yield True
        except BaseException:
            self.release_attempt(entry_id, slot_id)
            raise

    def check_readiness(
        self,
        attempt: CardAttempt,
        card_stages: CardStages,
        readiness: IntentReadiness | None,
        cause: str = "readiness_refused",
    ) -> str | None:
        if readiness is None or card_id_for_entry(attempt.entry.entry_id) is None:
            return None
        # why: a resume relaunches the copy that already passed this check, and the engine skips coverage on a resume
        if attempt.entry.pick_class == RESUME_PICK_CLASS:
            return None
        fingerprint = card_input_fingerprint(attempt.entry, attempt.card_payload, readiness)
        with self.claimed_attempt(attempt.entry.entry_id, attempt.row.slot_id, fingerprint, attempt.now) as claimed:
            if not claimed:
                return CAUSE_ALL_CARDS_PARKED
            if card_stages.readiness_refused(attempt.row, attempt.entry, readiness, attempt.now):
                detail = card_stages.last_refusal_detail(attempt.entry.entry_id)
                failure = CardFailure(cause, detail, fingerprint, attempt.row)
                self.record_failure(attempt.entry.entry_id, failure, attempt.now)
                return cause
            self.record_success(attempt.entry.entry_id)
            return None
