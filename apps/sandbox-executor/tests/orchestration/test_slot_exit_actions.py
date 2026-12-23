from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest
from sandbox_executor.orchestration.card_moves import COLUMN_READY
from sandbox_executor.orchestration.flow_exit import classify_flow_exit
from sandbox_executor.orchestration.github_budget import GitHubRequestBudget
from sandbox_executor.orchestration.launch_ledger import LaunchLedger
from sandbox_executor.orchestration.slot_card_moves import SlotCardMoves
from sandbox_executor.orchestration.slot_exit_actions import FinishedFlow, SlotExitActions
from sandbox_executor.orchestration.slot_lifecycle import OUTCOME_ADVANCED, OUTCOME_STOPPED, STAGE_VERIFY, StageRecord
from sandbox_executor.orchestration.slot_model_jobs import REASON_TIMED_OUT
from sandbox_executor.orchestration.slot_post_merge import PostMergeRunner
from sandbox_executor.orchestration.slot_stage_runner import StageExitHooks
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import WorkEntry
from tests.orchestration.slot_rigs import LEDGER_FILE, SLOT_A, RecordingMover

_CARD = "4242"
_NOW = 1_000.0


def _record(stage: str, outcome: str, detail: str = "") -> StageRecord:
    return StageRecord(SLOT_A.slot_id, _CARD, stage, SLOT_A.agent, SLOT_A.model, outcome, detail)


@dataclass
class _Hooks:
    record: StageRecord
    exited: list[str] = field(default_factory=list)

    def flow_exited(self, row: SlotRow, classification: Any, entry: WorkEntry | None, state: Any) -> StageRecord:
        self.exited.append(classification.flow_class)
        return self.record


@dataclass
class _PostMerge:
    awaited: list[tuple[str, str, str]] = field(default_factory=list)

    def await_merge(self, row: SlotRow, card_id: str, pr_ref: str) -> bool:
        self.awaited.append((row.slot_id, card_id, pr_ref))
        return False


class _Rig:
    def __init__(self, tmp_path: Path, record: StageRecord | None) -> None:
        self.hooks = _Hooks(record) if record is not None else None
        self.post_merge = _PostMerge()
        self.mover = RecordingMover()
        self.ledger = LaunchLedger(tmp_path / LEDGER_FILE)
        budget = GitHubRequestBudget(read_json=lambda key: None, remaining_calls=lambda: 10_000)
        self.actions = SlotExitActions(
            cast(StageExitHooks | None, self.hooks),
            cast(PostMergeRunner, self.post_merge),
            self.ledger,
            SlotCardMoves(self.mover, budget, self.ledger),
        )

    def settle(self, status: str, row: SlotRow | None = SLOT_A) -> WorkEntry | None:
        state = {"status": status, "stage": STAGE_VERIFY, "pr_number": 77}
        flow = FinishedFlow(SLOT_A.slot_id, row, WorkEntry(_CARD, "ready"), classify_flow_exit(state, 0), state)
        return self.actions.settle(flow, _NOW)

    def park_notices(self) -> int:
        return len([row for row in self.ledger.rows() if row["kind"] == "notify"])


@pytest.mark.parametrize(
    ("record", "row"), [(None, SLOT_A), (_record(STAGE_VERIFY, OUTCOME_ADVANCED), None)], ids=["no_hooks", "no_row"]
)
def test_a_ready_flow_without_a_verification_queues_acceptance(
    tmp_path: Path, record: StageRecord | None, row: SlotRow | None
) -> None:
    rig = _Rig(tmp_path, record)
    assert rig.settle("ready", row) == WorkEntry(f"acceptance:{SLOT_A.slot_id}", "unmet_acceptance")
    assert (rig.park_notices(), rig.mover.calls, rig.post_merge.awaited) == (0, [], [])


def test_a_verified_flow_awaits_post_merge_and_queues_nothing(tmp_path: Path) -> None:
    rig = _Rig(tmp_path, _record(STAGE_VERIFY, OUTCOME_ADVANCED))
    assert rig.settle("ready") is None
    assert rig.post_merge.awaited == [(SLOT_A.slot_id, _CARD, "77")]
    assert (rig.park_notices(), rig.mover.calls) == (0, [])


@pytest.mark.parametrize("detail", ["GitHub issue #4242 could not be read", REASON_TIMED_OUT])
def test_a_failed_verification_parks_the_card_once_and_queues_nothing(tmp_path: Path, detail: str) -> None:
    rig = _Rig(tmp_path, _record(STAGE_VERIFY, OUTCOME_STOPPED, detail))
    assert rig.settle("ready") is None
    assert (rig.park_notices(), rig.mover.calls, rig.post_merge.awaited) == (1, [(_CARD, COLUMN_READY)], [])


@pytest.mark.parametrize("outcome", [OUTCOME_ADVANCED, OUTCOME_STOPPED])
def test_a_flow_halted_in_its_own_verify_stage_is_resumed(tmp_path: Path, outcome: str) -> None:
    rig = _Rig(tmp_path, _record(STAGE_VERIFY, outcome))
    assert rig.settle("halted") == WorkEntry(f"resume:{SLOT_A.slot_id}", "resumable_halted")
    assert rig.hooks is not None and rig.hooks.exited == ["halted"]
    assert (rig.park_notices(), rig.mover.calls, rig.post_merge.awaited) == (0, [], [])


@pytest.mark.parametrize(("status", "flow_class"), [("parked", "parked"), ("exploded", "unknown")])
def test_a_parked_or_unknown_flow_is_parked_after_its_hooks_ran(tmp_path: Path, status: str, flow_class: str) -> None:
    rig = _Rig(tmp_path, _record("flow", OUTCOME_STOPPED))
    assert rig.settle(status) is None
    assert rig.hooks is not None and rig.hooks.exited == [flow_class]
    assert (rig.park_notices(), rig.mover.calls, rig.post_merge.awaited) == (1, [(_CARD, COLUMN_READY)], [])
