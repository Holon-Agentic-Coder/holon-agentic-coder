from __future__ import annotations

import re
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.slot_card_parking import (
    DEFAULT_CARD_MAX_ATTEMPTS,
    CardAttempt,
    CardFailure,
    CardParkingState,
    SlotCardParking,
    card_input_fingerprint,
)
from sandbox_executor.orchestration.slot_exit_settlement import checkpoint_mtime_ns
from sandbox_executor.orchestration.slot_launch_captures import bound_launch_captures, newest_launch_capture
from sandbox_executor.orchestration.slot_lifecycle import REASON_LAUNCH_REFUSED
from sandbox_executor.orchestration.slot_redraft import IntentReadiness
from sandbox_executor.orchestration.slot_resume import (
    SLOT_RESUMES_FILE,
    ResumeRecordsUnreadable,
    SlotResumes,
    read_resume_records,
)
from sandbox_executor.orchestration.slot_stage_runner import CardStages
from sandbox_executor.orchestration.slot_status import WaitingEntry
from sandbox_executor.orchestration.work_queue import RESUME_PICK_CLASS, WorkEntry
from sandbox_executor.redaction import is_secret_env_name

LAUNCH_REFUSALS_DIR = "launch-refusals"
CAUSE_LAUNCH_REFUSED = "launch_refused"
REFUSAL_TAIL_LINES = 5
REFUSAL_DETAIL_MAX_CHARS = 400
MIN_UNCONDITIONAL_REDACT_LEN = 6


def _substring_spans(text: str, value: str, name: str) -> list[tuple[int, int, str]]:
    spans: list[tuple[int, int, str]] = []
    start = text.find(value)
    while start != -1:
        spans.append((start, start + len(value), name))
        start = text.find(value, start + 1)
    return spans


def _whole_word_spans(text: str, value: str, name: str) -> list[tuple[int, int, str]]:
    # why: explicit ASCII word-character lookarounds still match short secrets that begin or end with punctuation
    pattern = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(value)}(?![A-Za-z0-9_])")
    return [(match.start(), match.end(), name) for match in pattern.finditer(text)]


def _env_value_spans(text: str, child_env: Mapping[str, str]) -> list[tuple[int, int, str]]:
    spans: list[tuple[int, int, str]] = []
    for name, value in child_env.items():
        if not value:
            continue
        if len(value) >= MIN_UNCONDITIONAL_REDACT_LEN:
            spans.extend(_substring_spans(text, value, name))
        elif is_secret_env_name(name):
            spans.extend(_whole_word_spans(text, value, name))
    return sorted(spans, key=lambda span: (span[0], -span[1]))


def _with_env_values_named(text: str, child_env: Mapping[str, str]) -> str:
    kept: list[str] = []
    position = 0
    for start, end, name in _env_value_spans(text, child_env):
        if start >= position:
            kept += [text[position:start], f"<{name}>"]
        # why: values printed overlapping each other are dropped as one run, so no part of the later one survives
        position = max(position, end)
    kept.append(text[position:])
    return "".join(kept)


def refusal_detail(captured_text: str, child_env: Mapping[str, str]) -> str:
    # why: the values go before any cut or line join, so none can survive in part at a boundary
    safe_text = _with_env_values_named(captured_text, child_env)
    lines = [" ".join(line.split()) for line in safe_text.splitlines() if line.strip()]
    detail = "; ".join(lines[-REFUSAL_TAIL_LINES:])
    return detail[-REFUSAL_DETAIL_MAX_CHARS:] or REASON_LAUNCH_REFUSED


def _held_reason(record: CardParkingState | None) -> str:
    # why: another process can clear the record between the held check and this read
    if record is None:
        return REASON_LAUNCH_REFUSED
    hold = "parked" if record.attempts >= DEFAULT_CARD_MAX_ATTEMPTS else "backing off"
    parts = [REASON_LAUNCH_REFUSED, f"attempt {record.attempts} of {DEFAULT_CARD_MAX_ATTEMPTS}", hold]
    if record.detail not in ("", REASON_LAUNCH_REFUSED):
        parts.append(record.detail)
    return "; ".join(parts)


@dataclass(frozen=True)
class _ActiveLaunch:
    attempt: CardAttempt
    child_env: dict[str, str]
    prior_record: CardParkingState | None
    earlier_capture: Path | None
    checkpoint_before_ns: int


class SlotLaunchRefusals:
    def __init__(
        self,
        state_dir: str | Path,
        card_stages: CardStages,
        readiness: IntentReadiness | None,
        store_type: type[SlotCardParking] = SlotCardParking,
        *,
        resumes: SlotResumes | None = None,
    ) -> None:
        self._state_dir = Path(state_dir)
        self._card_stages = card_stages
        self._readiness = readiness
        self._resumes = resumes
        self._flow_state_dir = resumes._flow_state_dir if resumes is not None else self._state_dir
        # why: a passing readiness check clears the card's record in the main store, so the count lives in its own
        self._store = store_type(self._state_dir / LAUNCH_REFUSALS_DIR, stage_log=card_stages.log)
        self._active_launches: dict[str, _ActiveLaunch] = {}
        self._pass_refused: dict[str, WaitingEntry] = {}

    def begin_pass(self) -> None:
        self._pass_refused.clear()
        bound_launch_captures(self._state_dir)

    def checkpoint_before_ns(self, slot_id: str) -> int | None:
        active = self._active_launches.get(slot_id)
        return active.checkpoint_before_ns if active is not None else None

    def settled_launch(
        self, attempt: CardAttempt, launch: Callable[[], bool], *, staged: bool, child_env: Mapping[str, str]
    ) -> bool:
        row, entry, now = attempt.row, attempt.entry, attempt.now
        earlier_capture = newest_launch_capture(self._state_dir, row.slot_id, entry.entry_id)
        prior_record = self._store.load().get(entry.entry_id) if staged else None
        before_ns = (
            checkpoint_mtime_ns(
                self._flow_state_dir,
                row.slot_id,
                entry.entry_id,
                recorded_checkpoint=self._recorded_checkpoint(entry.entry_id),
            )
            if staged
            else 0
        )
        if launch():
            self._card_stages.launch_recorded(row, entry, None, now, staged=staged)
            if staged:
                self._store.record_success(entry.entry_id)
                if self._resumes is not None:
                    self._resumes.card_launched(entry.entry_id)
                self._active_launches[row.slot_id] = _ActiveLaunch(
                    attempt, dict(child_env), prior_record, earlier_capture, before_ns
                )
            else:
                self._pass_refused.pop(entry.entry_id, None)
            return True
        self._active_launches.pop(row.slot_id, None)
        if not staged:
            self._card_stages.launch_recorded(row, entry, REASON_LAUNCH_REFUSED, now, staged=False)
            self._pass_refused[entry.entry_id] = WaitingEntry(entry.entry_id, entry.pick_class, REASON_LAUNCH_REFUSED)
            return False
        detail = refusal_detail(self._echoed_capture(attempt, earlier_capture), child_env)
        self._record_staged_refusal(attempt, detail)
        return False

    def record_late_refusal(self, slot_id: str, exit_code: int, state: Mapping[str, Any], now: float) -> bool:
        active = self._active_launches.pop(slot_id, None)
        if active is None:
            return False
        if state.get("without_flow_state") is not True or state.get("checkpoint_written") is True:
            return False
        # why: exit 0 is success, exit 4 is waiting for review/merge, and negative codes are signal terminations
        if exit_code <= 0 or exit_code == 4:
            return False
        detail = refusal_detail(self._echoed_capture(active.attempt, active.earlier_capture), active.child_env)
        self._record_staged_refusal(replace(active.attempt, now=now), detail, active.prior_record)
        return True

    def _record_staged_refusal(
        self, attempt: CardAttempt, detail: str, prior_record: CardParkingState | None = None
    ) -> None:
        row, entry, now = attempt.row, attempt.entry, attempt.now
        self._card_stages.launch_recorded(row, entry, detail, now, staged=True)
        if self._resumes is not None and entry.pick_class == RESUME_PICK_CLASS:
            # why: a refused resume parks the card at once, so it has no backoff to count
            self._resumes.refused(attempt, detail)
            return
        if prior_record is not None:
            records = self._store.load()
            if entry.entry_id not in records:
                records[entry.entry_id] = prior_record
                self._store._save(records)
        fingerprint = card_input_fingerprint(entry, attempt.card_payload, self._readiness)
        self._store.record_failure(entry.entry_id, CardFailure(CAUSE_LAUNCH_REFUSED, detail, fingerprint, row), now)

    def split_held(
        self, entries: Iterable[WorkEntry], cards_by_id: Mapping[str, Mapping[str, object]], now: float
    ) -> tuple[list[WorkEntry], tuple[WaitingEntry, ...]]:
        launchable, held = self._store.filter_unparked(entries, cards_by_id, self._readiness, now)
        records = self._store.load()
        held_rows = tuple(
            WaitingEntry(entry.entry_id, entry.pick_class, _held_reason(records.get(entry.entry_id))) for entry in held
        )
        return launchable, held_rows

    def pass_refusals(
        self, entries: Iterable[WorkEntry], cards_by_id: Mapping[str, Mapping[str, object]], now: float
    ) -> tuple[WaitingEntry, ...]:
        return (*self.split_held(entries, cards_by_id, now)[1], *self._pass_refused.values())

    def _recorded_checkpoint(self, entry_id: str) -> str:
        try:
            record = read_resume_records(self._state_dir / SLOT_RESUMES_FILE).get(entry_id)
        except ResumeRecordsUnreadable:
            return ""
        return record.checkpoint if record is not None else ""

    def _echoed_capture(self, attempt: CardAttempt, earlier_capture: Path | None) -> str:
        capture = newest_launch_capture(self._state_dir, attempt.row.slot_id, attempt.entry.entry_id)
        # why: a launch that could not create its capture leaves an earlier launch's as the newest
        if capture is None or capture == earlier_capture:
            return ""
        try:
            captured_text = capture.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        if captured_text:
            sys.stderr.write(captured_text if captured_text.endswith("\n") else f"{captured_text}\n")
        return captured_text
