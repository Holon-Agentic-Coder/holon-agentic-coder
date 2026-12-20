from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.flow_exit import FlowExitClassification
from sandbox_executor.orchestration.launch_ledger import LaunchLedger, LaunchRecord
from sandbox_executor.orchestration.slot_drafting import DraftDispatcher
from sandbox_executor.orchestration.slot_lifecycle import OUTCOME_ADVANCED, STAGE_VERIFY, SlotLifecycle, StageRecord
from sandbox_executor.orchestration.slot_model_jobs import ModelJobDispatcher
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import WorkEntry

STAGE_LOG_FILE = "stage-log.jsonl"
_ACCEPTANCE_ACTION = "request_acceptance_check"
_UNRECOGNISED_FLOW_CLASS = "unknown"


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

    def flow_exited(
        self, row: SlotRow, classification: FlowExitClassification, entry: WorkEntry | None, state: dict[str, Any]
    ) -> StageRecord | None:
        if classification.action == _ACCEPTANCE_ACTION:
            return self.acceptance_requested(row, entry.entry_id if entry else f"acceptance:{row.slot_id}")
        if classification.flow_class == _UNRECOGNISED_FLOW_CLASS:
            halt_text = json.dumps(state, sort_keys=True)
            return self.halt_unrecognised(row, entry.entry_id if entry else f"park:{row.slot_id}", halt_text)
        return None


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
