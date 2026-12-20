from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from sandbox_executor.orchestration.card_moves import EVENT_PARK
from sandbox_executor.orchestration.flow_exit import FlowExitClassification
from sandbox_executor.orchestration.launch_ledger import FAILED_OUTCOME, LaunchLedger, LaunchRecord
from sandbox_executor.orchestration.slot_card_moves import SlotCardMoves, card_id_for_entry
from sandbox_executor.orchestration.slot_drafting import DraftDispatcher
from sandbox_executor.orchestration.slot_exit_settlement import halt_cause_from_state
from sandbox_executor.orchestration.slot_lifecycle import (
    OUTCOME_ADVANCED,
    OUTCOME_STOPPED,
    REASON_LAUNCH_REFUSED,
    STAGE_LAUNCH,
    STAGE_READINESS,
    STAGE_VERIFY,
    SlotLifecycle,
    StageRecord,
)
from sandbox_executor.orchestration.slot_model_jobs import ModelJobDispatcher
from sandbox_executor.orchestration.slot_redraft import IntentReadiness
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import WorkEntry

STAGE_LOG_FILE = "stage-log.jsonl"
_ACCEPTANCE_ACTION = "request_acceptance_check"
_UNRECOGNISED_FLOW_CLASS = "unknown"
READINESS_RECHECK_SECONDS = 600.0


@dataclass(frozen=True)
class _ModelJobStagesOnly:
    intent_files_for: Callable[[WorkEntry], tuple[str, ...]]

    def pick(self, row: SlotRow) -> WorkEntry | None:
        return None

    def intent_files(self, entry: WorkEntry) -> tuple[str, ...]:
        return self.intent_files_for(entry)

    def readiness_refusal(self, entry: WorkEntry) -> str | None:
        return None

    def launch(self, row: SlotRow, entry: WorkEntry) -> bool:
        return False

    def flow_finished(self, entry: WorkEntry) -> bool:
        return True

    def post_merge(self, row: SlotRow, entry: WorkEntry) -> bool:
        return False


class SlotStageRunner:
    def __init__(self, jobs: ModelJobDispatcher, intent_files: Callable[[WorkEntry], tuple[str, ...]]) -> None:
        self._lifecycle = SlotLifecycle(_ModelJobStagesOnly(intent_files), jobs)

    def draft(self, row: SlotRow, entry: WorkEntry) -> StageRecord:
        return self._lifecycle.draft_entry(row, entry)

    def verify(self, row: SlotRow, entry_id: str) -> StageRecord:
        return self._lifecycle.verify_acceptance(row, entry_id)

    def diagnose(self, row: SlotRow, entry_id: str, halt_text: str) -> StageRecord:
        return self._lifecycle.diagnose(row, entry_id, halt_text)


class StageLog:
    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    def append(self, record: StageRecord, timestamp: float) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({**asdict(record), "timestamp": timestamp}, sort_keys=True) + "\n")

    def rows(self) -> list[dict[str, Any]]:
        # why: ledger.merged.parse_jsonl_rows pulls runner modules into the LLM-free orchestration import graph
        return LaunchLedger(self._path).rows()


@dataclass(frozen=True)
class StageDrafter:
    runner: SlotStageRunner
    log: StageLog
    now: Callable[[], float]

    def draft(self, row: SlotRow, entry: WorkEntry) -> bool:
        record = self.runner.draft(row, entry)
        self.log.append(record, self.now())
        return record.outcome == OUTCOME_ADVANCED


@dataclass(frozen=True)
class StageExitHooks:
    runner: SlotStageRunner
    log: StageLog
    now: Callable[[], float]

    def acceptance_requested(self, row: SlotRow, card_id: str) -> StageRecord:
        record = self.runner.verify(row, card_id)
        self.log.append(record, self.now())
        return record

    def halt_unrecognised(self, row: SlotRow, card_id: str, halt_text: str) -> StageRecord:
        record = self.runner.diagnose(row, card_id, halt_text)
        self.log.append(record, self.now())
        return record

    def verified_exit(
        self, row: SlotRow, classification: FlowExitClassification, entry: WorkEntry | None, state: dict[str, Any]
    ) -> bool:
        return acceptance_verified(self.flow_exited(row, classification, entry, state))

    def flow_exited(
        self, row: SlotRow, classification: FlowExitClassification, entry: WorkEntry | None, state: dict[str, Any]
    ) -> StageRecord | None:
        if classification.action == _ACCEPTANCE_ACTION:
            return self.acceptance_requested(row, entry.entry_id if entry else f"acceptance:{row.slot_id}")
        if classification.flow_class == _UNRECOGNISED_FLOW_CLASS:
            halt_text = json.dumps(state, sort_keys=True)
            return self.halt_unrecognised(row, entry.entry_id if entry else f"park:{row.slot_id}", halt_text)
        record = StageRecord(
            slot_id=row.slot_id,
            card_id=entry.entry_id if entry else f"park:{row.slot_id}",
            stage=str(state.get("stage") or "flow"),
            agent=row.agent,
            model=row.model,
            outcome=OUTCOME_ADVANCED if classification.flow_class == "ready" else OUTCOME_STOPPED,
            detail=halt_cause_from_state(state, classification),
        )
        self.log.append(record, self.now())
        return record


def acceptance_verified(record: StageRecord | None) -> bool:
    return record is not None and record.stage == STAGE_VERIFY and record.outcome == OUTCOME_ADVANCED


def stage_wiring(
    drafter: DraftDispatcher | None, runner: SlotStageRunner | None, state_dir: Path, now: Callable[[], float]
) -> tuple[DraftDispatcher | None, StageExitHooks | None]:
    if runner is None:
        return drafter, None
    log = StageLog(state_dir / STAGE_LOG_FILE)
    return (drafter if drafter is not None else StageDrafter(runner, log, now)), StageExitHooks(runner, log, now)


def launch_record(row: SlotRow, entry: WorkEntry, outcome: str, now: float) -> LaunchRecord:
    return LaunchRecord(
        slot_id=row.slot_id,
        entry_id=entry.entry_id,
        entry_class=entry.pick_class,
        outcome=outcome,
        timestamp=now,
        env_var_names=row.env_var_names,
        files=entry.files,
        agent=row.agent,
        model=row.model,
    )


def _card_record(row: SlotRow, entry: WorkEntry, stage: str, refusal: str | None) -> StageRecord:
    outcome = OUTCOME_ADVANCED if refusal is None else OUTCOME_STOPPED
    return StageRecord(row.slot_id, entry.entry_id, stage, row.agent, row.model, outcome, refusal or "")


@runtime_checkable
class IntentWrittenAt(Protocol):
    def intent_written_at(self, entry: WorkEntry) -> float: ...


def _intent_unchanged_since(readiness: IntentReadiness, entry: WorkEntry, since: float) -> bool:
    return isinstance(readiness, IntentWrittenAt) and readiness.intent_written_at(entry) < since


@dataclass(frozen=True)
class CardStages:
    log: StageLog
    ledger: LaunchLedger
    card_moves: SlotCardMoves

    def readiness_refused(self, row: SlotRow, entry: WorkEntry, readiness: IntentReadiness | None, now: float) -> bool:
        if readiness is None or card_id_for_entry(entry.entry_id) is None:
            return False
        return self.readiness_refusal(row, entry, readiness, now) is not None

    def readiness_refusal(self, row: SlotRow, entry: WorkEntry, readiness: IntentReadiness, now: float) -> str | None:
        last = self._last_refusal(entry.entry_id)
        # why: an unchanged intent is refused again until the backoff lapses, since external gates (base CI) may clear
        if last is not None and self._refusal_still_fresh(readiness, entry, float(last["timestamp"]), now):
            return str(last["detail"])
        refusal = readiness.refusal(entry)
        self.log.append(_card_record(row, entry, STAGE_READINESS, refusal), now)
        if refusal is not None:
            self.ledger.record_launch(launch_record(row, entry, FAILED_OUTCOME, now))
            self.card_moves.record(EVENT_PARK, entry.entry_id, row.slot_id, now)
        return refusal

    @staticmethod
    def _refusal_still_fresh(readiness: IntentReadiness, entry: WorkEntry, refused_at: float, now: float) -> bool:
        return now - refused_at < READINESS_RECHECK_SECONDS and _intent_unchanged_since(readiness, entry, refused_at)

    def last_refusal_detail(self, entry_id: str) -> str:
        last = self._last_refusal(entry_id)
        return str(last["detail"]) if last is not None else ""

    def _last_refusal(self, entry_id: str) -> dict[str, Any] | None:
        readiness_rows = [
            row for row in self.log.rows() if row.get("stage") == STAGE_READINESS and row.get("card_id") == entry_id
        ]
        if not readiness_rows or readiness_rows[-1].get("outcome") != OUTCOME_STOPPED:
            return None
        return readiness_rows[-1]

    def launch_recorded(self, row: SlotRow, entry: WorkEntry, alive: bool, now: float) -> None:
        self.log.append(_card_record(row, entry, STAGE_LAUNCH, None if alive else REASON_LAUNCH_REFUSED), now)


def card_stages_for(state_dir: Path, ledger: LaunchLedger, card_moves: SlotCardMoves) -> CardStages:
    return CardStages(StageLog(state_dir / STAGE_LOG_FILE), ledger, card_moves)
