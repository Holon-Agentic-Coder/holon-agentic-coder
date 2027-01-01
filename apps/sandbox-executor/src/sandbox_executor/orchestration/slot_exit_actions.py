from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sandbox_executor.orchestration.flow_exit import FINISHED_FLOW_CLASSES, FlowExitClassification
from sandbox_executor.orchestration.launch_ledger import LaunchLedger
from sandbox_executor.orchestration.slot_card_moves import SlotCardMoves
from sandbox_executor.orchestration.slot_exit_settlement import halt_cause_from_state, park_halted_card
from sandbox_executor.orchestration.slot_launch_refusal import SlotLaunchRefusals
from sandbox_executor.orchestration.slot_lifecycle import StageRecord
from sandbox_executor.orchestration.slot_post_merge import PostMergeRunner, pr_reference
from sandbox_executor.orchestration.slot_resume import SlotResumes
from sandbox_executor.orchestration.slot_stage_budgets import SlotStageBudgets
from sandbox_executor.orchestration.slot_stage_runner import ACCEPTANCE_ACTION, StageExitHooks, acceptance_verified
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import RESUME_PICK_CLASS, WorkEntry

_RESUME_ACTION = "requeue_resume"


@dataclass(frozen=True)
class FinishedFlow:
    slot_id: str
    row: SlotRow | None
    entry: WorkEntry | None
    classification: FlowExitClassification
    state: dict[str, Any]


@dataclass(frozen=True)
class SlotExitActions:
    exit_hooks: StageExitHooks | None
    post_merge: PostMergeRunner | None
    ledger: LaunchLedger
    card_moves: SlotCardMoves
    resumes: SlotResumes | None = None
    stage_budgets: SlotStageBudgets | None = None
    launch_refusals: SlotLaunchRefusals | None = None

    def settle(self, flow: FinishedFlow, now: float) -> WorkEntry | None:
        if self.launch_refusals is not None and self.launch_refusals.record_late_refusal(
            flow.slot_id, flow.classification.exit_code, flow.state, now
        ):
            park_halted_card(self.ledger, self.card_moves, flow.slot_id, flow.entry, now)
            return None
        if self._parked_by_stage_budget(flow, now):
            return None
        record = self._stage_record(flow)
        action = flow.classification.action
        if action == _RESUME_ACTION:
            return self._resume_entry(flow, now)
        if action != ACCEPTANCE_ACTION or (record is not None and not acceptance_verified(record)):
            if self.resumes is not None:
                halt_cause = halt_cause_from_state(flow.state, flow.classification)
                reached_ready = flow.classification.flow_class in FINISHED_FLOW_CLASSES
                self.resumes.flow_held(flow.entry, flow.slot_id, halt_cause, reached_ready=reached_ready)
            park_halted_card(self.ledger, self.card_moves, flow.slot_id, flow.entry, now)
            return None
        if self.resumes is not None:
            self.resumes.flow_ended(flow.entry, flow.classification.flow_class)
        if record is None:
            return WorkEntry(entry_id=f"acceptance:{flow.slot_id}", pick_class="unmet_acceptance")
        self._await_post_merge(flow)
        return None

    def _parked_by_stage_budget(self, flow: FinishedFlow, now: float) -> bool:
        if self.stage_budgets is None or not self.stage_budgets.settle_exit(flow.slot_id, flow.entry, flow.state, now):
            return False
        if self.resumes is not None and flow.classification.flow_class in FINISHED_FLOW_CLASSES:
            self.resumes.flow_reached_ready(flow.entry)
        return True

    def _resume_entry(self, flow: FinishedFlow, now: float) -> WorkEntry | None:
        halt_cause = halt_cause_from_state(flow.state, flow.classification)
        if self.resumes is not None and self.resumes.halted(flow.slot_id, flow.row, flow.entry, halt_cause, now):
            return None
        return WorkEntry(entry_id=f"resume:{flow.slot_id}", pick_class=RESUME_PICK_CLASS)

    def _stage_record(self, flow: FinishedFlow) -> StageRecord | None:
        if self.exit_hooks is None or flow.row is None:
            return None
        return self.exit_hooks.flow_exited(flow.row, flow.classification, flow.entry, flow.state)

    def _await_post_merge(self, flow: FinishedFlow) -> None:
        if self.post_merge is not None and flow.row is not None and flow.entry is not None:
            self.post_merge.await_merge(flow.row, flow.entry.entry_id, pr_reference(flow.state))
