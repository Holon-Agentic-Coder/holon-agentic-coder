from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, cast

import pytest
from sandbox_executor.orchestration.card_moves import COLUMN_READY
from sandbox_executor.orchestration.flow_exit import (
    classify_flow_exit,
    confirm_launching,
    record_launching,
    slot_state_path,
)
from sandbox_executor.orchestration.github_budget import GitHubRequestBudget
from sandbox_executor.orchestration.launch_ledger import (
    FAILED_OUTCOME,
    LAUNCH_ROW,
    LAUNCHED_OUTCOME,
    LaunchLedger,
    LaunchRecord,
)
from sandbox_executor.orchestration.slot_card_moves import SlotCardMoves
from sandbox_executor.orchestration.slot_card_parking import (
    DEFAULT_CARD_MAX_ATTEMPTS,
    STAGE_CARD_PARKED,
    CardAttempt,
)
from sandbox_executor.orchestration.slot_drafting import DRAFTING_PICK_CLASS
from sandbox_executor.orchestration.slot_exit_actions import FinishedFlow, SlotExitActions
from sandbox_executor.orchestration.slot_lifecycle import OUTCOME_ADVANCED, OUTCOME_STOPPED, STAGE_VERIFY, StageRecord
from sandbox_executor.orchestration.slot_model_jobs import REASON_TIMED_OUT
from sandbox_executor.orchestration.slot_post_merge import PostMergeRunner
from sandbox_executor.orchestration.slot_resume import (
    RESUME_IDLE,
    RESUME_PARKED,
    RESUME_QUEUED,
    SLOT_RESUMES_FILE,
    ResumeRecord,
    SlotResumes,
    checkpoint_beside,
    read_resume_records,
    write_resume_records,
)
from sandbox_executor.orchestration.slot_resume_parking import hold_card, release_held_card
from sandbox_executor.orchestration.slot_resume_records import ResumeRecordsUnreadable
from sandbox_executor.orchestration.slot_stage_budgets import SlotStageBudgets
from sandbox_executor.orchestration.slot_stage_runner import STAGE_LOG_FILE, CardStages, StageExitHooks, StageLog
from sandbox_executor.orchestration.slot_status import WaitingEntry
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import RESUME_PICK_CLASS, WorkEntry
from tests.orchestration.slot_rigs import LEDGER_FILE, SLOT_A, RecordingMover

_CARD = "4242"
_NOW = 1_000.0
_VERIFIED = StageRecord(SLOT_A.slot_id, _CARD, STAGE_VERIFY, SLOT_A.agent, SLOT_A.model, OUTCOME_ADVANCED)
_NOTHING_HAPPENED: tuple[int, list[Any], list[Any]] = (0, [], [])
_PARKED_ONCE: tuple[int, list[Any], list[Any]] = (1, [(_CARD, COLUMN_READY)], [])
_CARD_ENTRY = WorkEntry("7", "launch_ready", ("pkg/a.py",))
_QUEUED = ResumeRecord("slot-1", ("pkg/a.py",), 2, "tests failed", RESUME_QUEUED)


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

    def effects(self) -> tuple[int, list[Any], list[Any]]:
        notices = [row for row in self.ledger.rows() if row["kind"] == "notify"]
        return len(notices), self.mover.calls, self.post_merge.awaited


@pytest.mark.parametrize(("record", "row"), [(None, SLOT_A), (_VERIFIED, None)], ids=["no_hooks", "no_row"])
def test_a_ready_flow_without_a_verification_queues_acceptance(
    tmp_path: Path, record: StageRecord | None, row: SlotRow | None
) -> None:
    rig = _Rig(tmp_path, record)
    assert rig.settle("ready", row) == WorkEntry(f"acceptance:{SLOT_A.slot_id}", "unmet_acceptance")
    assert rig.effects() == _NOTHING_HAPPENED


def test_a_verified_flow_awaits_post_merge_and_queues_nothing(tmp_path: Path) -> None:
    rig = _Rig(tmp_path, _VERIFIED)
    assert rig.settle("ready") is None
    assert rig.effects() == (0, [], [(SLOT_A.slot_id, _CARD, "77")])


@pytest.mark.parametrize("detail", ["GitHub issue #4242 could not be read", REASON_TIMED_OUT])
def test_a_failed_verification_parks_the_card_once_and_queues_nothing(tmp_path: Path, detail: str) -> None:
    rig = _Rig(tmp_path, replace(_VERIFIED, outcome=OUTCOME_STOPPED, detail=detail))
    assert rig.settle("ready") is None
    assert rig.effects() == _PARKED_ONCE


@pytest.mark.parametrize("outcome", [OUTCOME_ADVANCED, OUTCOME_STOPPED])
def test_a_flow_halted_in_its_own_verify_stage_is_resumed(tmp_path: Path, outcome: str) -> None:
    rig = _Rig(tmp_path, replace(_VERIFIED, outcome=outcome))
    assert rig.settle("halted") == WorkEntry(f"resume:{SLOT_A.slot_id}", "resumable_halted")
    assert rig.hooks is not None and rig.hooks.exited == ["halted"]
    assert rig.effects() == _NOTHING_HAPPENED


@pytest.mark.parametrize(("status", "flow_class"), [("parked", "parked"), ("exploded", "unknown")])
def test_a_parked_or_unknown_flow_is_parked_after_its_hooks_ran(tmp_path: Path, status: str, flow_class: str) -> None:
    rig = _Rig(tmp_path, replace(_VERIFIED, stage="flow", outcome=OUTCOME_STOPPED))
    assert rig.settle(status) is None
    assert rig.hooks is not None and rig.hooks.exited == [flow_class]
    assert rig.effects() == _PARKED_ONCE


def test_a_halted_card_flow_with_resumes_wired_is_queued_under_its_card_until_it_ends_ready(tmp_path: Path) -> None:
    rig = _Rig(tmp_path, _VERIFIED)
    card_stages = CardStages(StageLog(tmp_path / STAGE_LOG_FILE), rig.ledger, rig.actions.card_moves)
    rig.actions = replace(rig.actions, resumes=SlotResumes(tmp_path, card_stages, card_launches_wired=True))
    assert rig.settle("halted") is None
    assert rig.hooks is not None and rig.hooks.exited == ["halted"]
    queued = read_resume_records(tmp_path / SLOT_RESUMES_FILE)[_CARD]
    assert (queued.slot_id, queued.state, queued.resumes) == (SLOT_A.slot_id, RESUME_QUEUED, 1)
    assert queued.halt_cause == "halted (exit_code=0)"
    assert rig.effects() == _NOTHING_HAPPENED
    assert rig.settle("ready") is None
    assert read_resume_records(tmp_path / SLOT_RESUMES_FILE) == {}


@pytest.mark.parametrize(
    ("status", "verify_outcome", "halt_cause"),
    [
        ("parked", OUTCOME_ADVANCED, "parked (exit_code=0)"),
        ("exploded", OUTCOME_ADVANCED, "unknown (exit_code=0)"),
        ("ready", OUTCOME_STOPPED, "ready (exit_code=0)"),
    ],
    ids=["parked", "unrecognised", "ready_unverified"],
)
def test_a_card_flow_ending_without_a_verified_ready_is_held_with_its_checkpoint(
    tmp_path: Path, status: str, verify_outcome: str, halt_cause: str
) -> None:
    rig = _Rig(tmp_path, replace(_VERIFIED, outcome=verify_outcome))
    card_stages = CardStages(StageLog(tmp_path / STAGE_LOG_FILE), rig.ledger, rig.actions.card_moves)
    rig.actions = replace(rig.actions, resumes=SlotResumes(tmp_path, card_stages, card_launches_wired=True))
    flow_state = slot_state_path(tmp_path / "flows", f"{SLOT_A.slot_id}-c{_CARD}")
    flow_state.parent.mkdir()
    checkpoint_beside(flow_state).write_text("{}", encoding="utf-8")
    record_launching(tmp_path, SLOT_A.slot_id, flow_state)
    confirm_launching(tmp_path, SLOT_A.slot_id)
    assert rig.settle(status) is None
    held = ResumeRecord(
        SLOT_A.slot_id, (), 0, halt_cause, RESUME_PARKED, halt_cause, str(checkpoint_beside(flow_state))
    )
    assert read_resume_records(tmp_path / SLOT_RESUMES_FILE) == {_CARD: held}
    assert rig.effects() == _PARKED_ONCE


def test_resume_records_survive_a_round_trip_and_ignore_fields_added_later(tmp_path: Path) -> None:
    path = tmp_path / "state" / SLOT_RESUMES_FILE
    assert read_resume_records(path) == {}
    write_resume_records(path, {"7": _QUEUED})
    assert read_resume_records(path) == {"7": _QUEUED}
    assert [written.name for written in path.parent.iterdir()] == [SLOT_RESUMES_FILE]
    path.write_text(json.dumps({"7": {**asdict(_QUEUED), "added_later": 1}}), encoding="utf-8")
    assert read_resume_records(path) == {"7": _QUEUED}


@pytest.mark.parametrize(
    "unreadable",
    [
        b"\xff\xfe not text",
        b"{not json",
        b"[]",
        json.dumps({"7": {**asdict(_QUEUED), "resumes": "2"}}).encode(),
        json.dumps({"7": {**asdict(_QUEUED), "state": "running"}}).encode(),
        json.dumps({"7": {**asdict(_QUEUED), "files": "pkg/a.py"}}).encode(),
        json.dumps({"7": {**asdict(_QUEUED), "found": 3}}).encode(),
    ],
    ids=["not_text", "not_json", "not_an_object", "count_type", "unknown_state", "files_type", "found_type"],
)
def test_a_damaged_resume_file_or_record_refuses_to_load_and_is_never_rewritten(
    tmp_path: Path, unreadable: bytes
) -> None:
    path = tmp_path / SLOT_RESUMES_FILE
    path.write_bytes(unreadable)
    with pytest.raises(ResumeRecordsUnreadable, match=f"resume records file {path} cannot be read"):
        read_resume_records(path)
    with pytest.raises(ResumeRecordsUnreadable):
        hold_card(path, "7", lambda earlier: _QUEUED)
    with pytest.raises(ResumeRecordsUnreadable):
        release_held_card(path, "7")
    assert path.read_bytes() == unreadable


def test_a_key_that_names_no_card_is_skipped_rather_than_read_as_damage(tmp_path: Path) -> None:
    path = tmp_path / SLOT_RESUMES_FILE
    path.write_text(json.dumps({"resume:slot-1": asdict(_QUEUED), "7": asdict(_QUEUED)}), encoding="utf-8")
    assert read_resume_records(path) == {"7": _QUEUED}


def _resumes(state_dir: Path, mover: RecordingMover, *, card_launches_wired: bool = True) -> SlotResumes:
    ledger = LaunchLedger(state_dir / LEDGER_FILE)
    budget = GitHubRequestBudget(read_json=lambda key: None, remaining_calls=lambda: 10_000)
    card_stages = CardStages(StageLog(state_dir / STAGE_LOG_FILE), ledger, SlotCardMoves(mover, budget, ledger))
    return SlotResumes(state_dir, card_stages, card_launches_wired)


def test_the_resume_count_rises_per_halt_and_the_halt_after_the_cap_parks_with_its_cause(tmp_path: Path) -> None:
    mover = RecordingMover()
    resumes = _resumes(tmp_path, mover)
    for halt in range(1, DEFAULT_CARD_MAX_ATTEMPTS + 1):
        assert resumes.halted(SLOT_A.slot_id, SLOT_A, _CARD_ENTRY, f"halt {halt}", float(halt))
        assert resumes.queued_by_slot().get(SLOT_A.slot_id) == WorkEntry("7", RESUME_PICK_CLASS, ("pkg/a.py",))
        assert resumes.queued_by_slot().get("slot-b") is None
        assert read_resume_records(tmp_path / SLOT_RESUMES_FILE)["7"].resumes == halt
        resumes.card_launched("7")
        assert resumes.queued_by_slot().get(SLOT_A.slot_id) is None
        assert resumes.waiting_rows() == ()
    assert mover.calls == []
    assert resumes.halted(SLOT_A.slot_id, SLOT_A, _CARD_ENTRY, "the last halt", 9.0)
    assert resumes.queued_by_slot().get(SLOT_A.slot_id) is None
    assert mover.calls == [("7", COLUMN_READY)]
    park_rows = [row for row in StageLog(tmp_path / STAGE_LOG_FILE).rows() if row["stage"] == STAGE_CARD_PARKED]
    assert [(row["card_id"], row["agent"], row["detail"]) for row in park_rows] == [
        ("7", SLOT_A.agent, "the last halt")
    ]
    assert resumes.waiting_rows() == (WaitingEntry("7", RESUME_PICK_CLASS, "resume parked; the last halt"),)


def test_a_halted_flow_without_a_card_is_parked_instead_of_queued(tmp_path: Path) -> None:
    resumes = _resumes(tmp_path, RecordingMover())
    cardless = WorkEntry(f"acceptance:{SLOT_A.slot_id}", "unmet_acceptance")
    assert resumes.halted(SLOT_A.slot_id, SLOT_A, cardless, "halt", 1.0)
    assert [row["slot_id"] for row in LaunchLedger(tmp_path / LEDGER_FILE).rows() if row["kind"] == "notify"] == [
        SLOT_A.slot_id
    ]
    assert not (tmp_path / SLOT_RESUMES_FILE).exists()


def _park_details(state_dir: Path) -> list[tuple[str, str, str]]:
    park_rows = [row for row in StageLog(state_dir / STAGE_LOG_FILE).rows() if row["stage"] == STAGE_CARD_PARKED]
    return [(row["card_id"], row["slot_id"], row["detail"]) for row in park_rows]


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        (None, f"slot {SLOT_A.slot_id} is no longer in the slot table"),
        (replace(SLOT_A, enabled=False), f"slot {SLOT_A.slot_id} is disabled"),
    ],
    ids=["removed", "disabled"],
)
def test_a_halt_on_a_slot_that_left_the_table_parks_the_card_with_the_slot_named(
    tmp_path: Path, row: SlotRow | None, reason: str
) -> None:
    mover = RecordingMover()
    resumes = _resumes(tmp_path, mover)
    assert resumes.halted(SLOT_A.slot_id, row, _CARD_ENTRY, "tests failed", 1.0)
    assert resumes.queued_by_slot().get(SLOT_A.slot_id) is None
    assert mover.calls == [("7", COLUMN_READY)]
    assert _park_details(tmp_path) == [("7", SLOT_A.slot_id, reason)]
    assert resumes.waiting_rows() == (WaitingEntry("7", RESUME_PICK_CLASS, f"resume parked; {reason}"),)
    assert read_resume_records(tmp_path / SLOT_RESUMES_FILE) == {
        "7": ResumeRecord(SLOT_A.slot_id, ("pkg/a.py",), 0, "tests failed", RESUME_PARKED, reason)
    }


def test_a_queued_resume_is_parked_once_when_its_slot_left_the_table_and_holds_no_running_flow(tmp_path: Path) -> None:
    mover = RecordingMover()
    resumes = _resumes(tmp_path, mover)
    write_resume_records(tmp_path / SLOT_RESUMES_FILE, {"7": _QUEUED})
    disabled = replace(SLOT_A, slot_id="slot-1", enabled=False)
    resumes.park_unlaunchable({"slot-1": replace(disabled, enabled=True)}, (), 1.0)
    resumes.park_unlaunchable({}, {"slot-1"}, 2.0)
    resumes.park_unlaunchable({"slot-1": disabled}, {"slot-1"}, 3.0)
    assert read_resume_records(tmp_path / SLOT_RESUMES_FILE) == {"7": _QUEUED}
    assert mover.calls == []
    resumes.park_unlaunchable({"slot-1": disabled}, (), 4.0)
    resumes.park_unlaunchable({}, (), 5.0)
    assert mover.calls == [("7", COLUMN_READY)]
    assert _park_details(tmp_path) == [("7", "slot-1", "slot slot-1 is disabled")]
    assert read_resume_records(tmp_path / SLOT_RESUMES_FILE) == {
        "7": replace(_QUEUED, state=RESUME_PARKED, reason="slot slot-1 is disabled")
    }


def test_a_queued_resume_whose_flow_ends_waiting_for_the_check_is_dropped(tmp_path: Path) -> None:
    resumes = _resumes(tmp_path, RecordingMover())
    write_resume_records(tmp_path / SLOT_RESUMES_FILE, {"7": _QUEUED})
    resumes.flow_ended(_CARD_ENTRY, "awaiting_independent_check")
    assert read_resume_records(tmp_path / SLOT_RESUMES_FILE) == {}


def test_a_queued_resume_whose_flow_ends_any_way_but_ready_goes_idle_and_keeps_its_count(tmp_path: Path) -> None:
    resumes = _resumes(tmp_path, RecordingMover())
    write_resume_records(tmp_path / SLOT_RESUMES_FILE, {"7": _QUEUED})
    resumes.flow_ended(_CARD_ENTRY, "parked")
    assert read_resume_records(tmp_path / SLOT_RESUMES_FILE) == {"7": replace(_QUEUED, state=RESUME_IDLE)}
    assert resumes.queued_by_slot().get("slot-1") is None
    assert resumes.waiting_rows() == ()


def test_a_refused_resume_with_no_stored_record_still_parks_the_card_with_the_refusal(tmp_path: Path) -> None:
    mover = RecordingMover()
    resumes = _resumes(tmp_path, mover)
    refusal = "resume refused: checkpoint is missing"
    resumes.refused(CardAttempt(SLOT_A, replace(_CARD_ENTRY, pick_class=RESUME_PICK_CLASS), None, 5.0), refusal)
    assert mover.calls == [("7", COLUMN_READY)]
    assert _park_details(tmp_path) == [("7", SLOT_A.slot_id, refusal)]
    assert resumes.waiting_rows() == (WaitingEntry("7", RESUME_PICK_CLASS, f"resume parked; {refusal}"),)
    assert read_resume_records(tmp_path / SLOT_RESUMES_FILE) == {
        "7": ResumeRecord(SLOT_A.slot_id, ("pkg/a.py",), 0, "", RESUME_PARKED, refusal)
    }


def _launched_on_slot_1(state_dir: Path, entry_id: str, entry_class: str = "launch_ready") -> None:
    launched = LaunchRecord("slot-1", entry_id, entry_class, LAUNCHED_OUTCOME, 1.0)
    LaunchLedger(state_dir / LEDGER_FILE).append_row(launched.to_row())


def test_a_slot_holds_a_finished_flow_while_a_resume_waits_there_or_was_parked_since_its_last_launch(
    tmp_path: Path,
) -> None:
    resumes = _resumes(tmp_path, RecordingMover())
    slot_1 = replace(SLOT_A, slot_id="slot-1")
    _launched_on_slot_1(tmp_path, "7")
    for held, on_its_slot in ((None, False), (_QUEUED, True), (replace(_QUEUED, state=RESUME_IDLE), False)):
        write_resume_records(tmp_path / SLOT_RESUMES_FILE, {"7": held} if held is not None else {})
        assert resumes.holds_finished_flow("slot-1") is on_its_slot
        assert not resumes.holds_finished_flow("slot-2")
    resume = CardAttempt(slot_1, replace(_CARD_ENTRY, pick_class=RESUME_PICK_CLASS), None, 2.0)
    resumes.refused(resume, "resume refused: slot slot-1 has no launch record")
    launch_rows = [row for row in LaunchLedger(tmp_path / LEDGER_FILE).rows() if row["kind"] == LAUNCH_ROW]
    assert [(row["slot_id"], row["entry_id"], row["entry_class"], row["outcome"]) for row in launch_rows] == [
        ("slot-1", "7", "launch_ready", LAUNCHED_OUTCOME),
        ("slot-1", "7", RESUME_PICK_CLASS, FAILED_OUTCOME),
    ]
    resumes.card_launched("7")
    _launched_on_slot_1(tmp_path, "draft:9", DRAFTING_PICK_CLASS)
    assert read_resume_records(tmp_path / SLOT_RESUMES_FILE)["7"].state == RESUME_IDLE
    assert resumes.holds_finished_flow("slot-1")
    assert not resumes.holds_finished_flow("slot-2")
    assert not _resumes(tmp_path, RecordingMover(), card_launches_wired=False).holds_finished_flow("slot-1")
    _launched_on_slot_1(tmp_path, "8")
    assert not resumes.holds_finished_flow("slot-1")


def test_the_running_context_counts_each_queued_resume_once_beside_the_running_flows(tmp_path: Path) -> None:
    resumes = _resumes(tmp_path, RecordingMover())
    parked = ResumeRecord("slot-3", ("pkg/c.py",), 1, "tests failed", RESUME_PARKED, "tests failed")
    write_resume_records(tmp_path / SLOT_RESUMES_FILE, {"7": _QUEUED, "8": parked})
    running = {"slot-2": WorkEntry("9", "launch_ready", ("pkg/b.py",))}
    context = resumes.running_context(running, frozenset({"pkg/d.py"}))
    assert (context.running_files, context.running_flow_count) == (frozenset({"pkg/a.py", "pkg/b.py"}), 2)
    assert context.open_pr_files == frozenset({"pkg/d.py"})
    relaunched_before_its_note = {"slot-1": WorkEntry("7", RESUME_PICK_CLASS, ("pkg/a.py",)), **running}
    assert resumes.running_context(relaunched_before_its_note, None).running_flow_count == 2
    unwired = _resumes(tmp_path, RecordingMover(), card_launches_wired=False)
    assert unwired.running_context(running, None).running_files == frozenset({"pkg/b.py"})


def test_without_card_launches_wired_a_halt_is_left_to_the_plain_resume_entry(tmp_path: Path) -> None:
    write_resume_records(tmp_path / SLOT_RESUMES_FILE, {"7": _QUEUED})
    resumes = _resumes(tmp_path, RecordingMover(), card_launches_wired=False)
    assert not resumes.halted(SLOT_A.slot_id, SLOT_A, _CARD_ENTRY, "halt", 1.0)
    resumes.park_unlaunchable({}, (), 1.0)
    assert resumes.queued_by_slot().get("slot-1") is None
    assert resumes.waiting_rows() == ()
    assert read_resume_records(tmp_path / SLOT_RESUMES_FILE) == {"7": _QUEUED}


class _HoldReadingMover(RecordingMover):
    def __init__(self, records_path: Path) -> None:
        super().__init__()
        self.records_path = records_path
        self.held_at_move: list[ResumeRecord | None] = []

    def move(self, card_id: str, column: str) -> None:
        self.held_at_move.append(read_resume_records(self.records_path).get(card_id))
        super().move(card_id, column)


@dataclass
class _StageBudgetParks:
    parks: bool
    settled: list[str] = field(default_factory=list)

    def settle_exit(self, slot_id: str, entry: WorkEntry | None, flow_state: Any, now: float) -> bool:
        self.settled.append(slot_id)
        return self.parks


def _rig_after_two_resumes(tmp_path: Path, record: StageRecord) -> tuple[_Rig, _HoldReadingMover]:
    rig = _Rig(tmp_path, record)
    mover = _HoldReadingMover(tmp_path / SLOT_RESUMES_FILE)
    budget = GitHubRequestBudget(read_json=lambda key: None, remaining_calls=lambda: 10_000)
    card_moves = SlotCardMoves(mover, budget, rig.ledger)
    resumes = SlotResumes(tmp_path, CardStages(StageLog(tmp_path / STAGE_LOG_FILE), rig.ledger, card_moves), True)
    rig.mover = mover
    rig.actions = replace(rig.actions, card_moves=card_moves, resumes=resumes)
    resumed = ResumeRecord(SLOT_A.slot_id, (), 2, "halted (exit_code=0)", RESUME_IDLE)
    write_resume_records(tmp_path / SLOT_RESUMES_FILE, {_CARD: resumed})
    return rig, mover


@pytest.mark.parametrize(
    ("status", "resumes"),
    [("ready", 0), ("awaiting_independent_check", 0), ("parked", 2)],
    ids=["ready_unverified", "waiting_unverified", "parked"],
)
def test_a_resumed_flow_held_on_exit_is_held_before_its_card_moves_and_a_ready_one_resets_its_count(
    tmp_path: Path, status: str, resumes: int
) -> None:
    rig, mover = _rig_after_two_resumes(tmp_path, replace(_VERIFIED, outcome=OUTCOME_STOPPED))
    assert rig.settle(status) is None
    held = read_resume_records(tmp_path / SLOT_RESUMES_FILE)[_CARD]
    assert (held.state, held.resumes) == (RESUME_PARKED, resumes)
    assert mover.held_at_move == [held]
    assert mover.calls == [(_CARD, COLUMN_READY)]


@pytest.mark.parametrize(
    ("status", "resumes"),
    [("ready", 0), ("awaiting_independent_check", 0), ("halted", 2)],
    ids=["ready", "waiting", "halted"],
)
def test_a_flow_parked_by_a_stage_budget_resets_its_resume_count_only_once_it_reached_ready(
    tmp_path: Path, status: str, resumes: int
) -> None:
    rig, mover = _rig_after_two_resumes(tmp_path, _VERIFIED)
    stage_budgets = _StageBudgetParks(parks=True)
    rig.actions = replace(rig.actions, stage_budgets=cast(SlotStageBudgets, stage_budgets))
    assert rig.settle(status) is None
    assert stage_budgets.settled == [SLOT_A.slot_id]
    assert rig.hooks is not None and rig.hooks.exited == []
    settled = read_resume_records(tmp_path / SLOT_RESUMES_FILE)[_CARD]
    assert (settled.state, settled.resumes) == (RESUME_IDLE, resumes)
    assert mover.calls == []


def test_a_flow_a_stage_budget_leaves_alone_is_settled_by_its_exit_action(tmp_path: Path) -> None:
    rig, _ = _rig_after_two_resumes(tmp_path, _VERIFIED)
    rig.actions = replace(rig.actions, stage_budgets=cast(SlotStageBudgets, _StageBudgetParks(parks=False)))
    assert rig.settle("halted") is None
    queued = read_resume_records(tmp_path / SLOT_RESUMES_FILE)[_CARD]
    assert (queued.state, queued.resumes) == (RESUME_QUEUED, 3)
