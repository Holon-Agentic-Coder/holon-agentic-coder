from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

import pytest
from sandbox_executor.cli import build_parser
from sandbox_executor.cli.commands._flow_terminal import state_file_path
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.orchestration.card_moves import COLUMN_READY
from sandbox_executor.orchestration.flow_exit import LaunchedFlowState, slot_state_path
from sandbox_executor.orchestration.github_budget import GitHubRequestBudget
from sandbox_executor.orchestration.launch_ledger import LaunchLedger
from sandbox_executor.orchestration.slot_card_moves import SlotCardMoves
from sandbox_executor.orchestration.slot_card_parking import DEFAULT_CARD_MAX_ATTEMPTS, STAGE_CARD_PARKED
from sandbox_executor.orchestration.slot_resume import (
    RESUME_QUEUED,
    SLOT_RESUMES_FILE,
    ResumeRecord,
    SlotResumes,
    checkpoint_beside,
    read_resume_records,
    resume_argv,
    resume_checkpoint_or_refusal,
    write_resume_records,
)
from sandbox_executor.orchestration.slot_stage_runner import STAGE_LOG_FILE, CardStages, StageLog
from sandbox_executor.orchestration.slot_status import WaitingEntry
from sandbox_executor.orchestration.work_queue import RESUME_PICK_CLASS, WorkEntry
from tests.orchestration.slot_rigs import LEDGER_FILE, SLOT_A, RecordingMover

_SLUG = "slot-1-c7"
_CARD_ENTRY = WorkEntry("7", "launch_ready", ("pkg/a.py",))
_QUEUED = ResumeRecord("slot-1", ("pkg/a.py",), 2, "tests failed", RESUME_QUEUED)


@pytest.mark.parametrize("slug", [_SLUG, "slot.1/c 7", "---"])
def test_the_checkpoint_beside_a_state_file_is_the_one_the_engine_writes(tmp_path: Path, slug: str) -> None:
    engine_state = Path(state_file_path(str(tmp_path), slug))
    assert engine_state == slot_state_path(engine_state.parent, slug)
    assert checkpoint_beside(engine_state) == Path(get_default_checkpoint_path(str(tmp_path), slug))


def test_a_resume_is_refused_with_the_slot_or_the_missing_file_named(tmp_path: Path) -> None:
    launch = LaunchedFlowState(slot_state_path(tmp_path, _SLUG), 0)
    launch_copy = tmp_path / f"{_SLUG}.json"
    for halted_flow_file in (launch.state_path, launch_copy, checkpoint_beside(launch.state_path)):
        halted_flow_file.write_text("{}", encoding="utf-8")
    checkpoint = resume_checkpoint_or_refusal(launch, "slot-1", _SLUG, launch_copy)
    assert checkpoint == tmp_path / "checkpoint-slot-1-c7.json"
    assert resume_checkpoint_or_refusal(None, "slot-1", _SLUG, launch_copy) == (
        "resume refused: slot slot-1 has no launch record"
    )
    assert resume_checkpoint_or_refusal(launch, "slot-1", "slot-1-c8", launch_copy) == (
        "resume refused: slot slot-1 last launched state-slot-1-c7.json, not state-slot-1-c8.json"
    )
    checkpoint_beside(launch.state_path).unlink()
    missing_checkpoint = resume_checkpoint_or_refusal(launch, "slot-1", _SLUG, launch_copy)
    assert str(missing_checkpoint).startswith("resume refused: checkpoint ")
    assert str(missing_checkpoint).endswith("checkpoint-slot-1-c7.json is missing")
    launch_copy.unlink()
    missing_copy = resume_checkpoint_or_refusal(launch, "slot-1", _SLUG, launch_copy)
    assert str(missing_copy).startswith("resume refused: launch copy ")
    assert str(missing_copy).endswith("slot-1-c7.json is missing")


def test_the_resume_command_is_read_back_by_the_flow_parser_without_issue_or_coverage() -> None:
    argv = resume_argv(SLOT_A, Path("launch-copy.json"), Path("checkpoint.json"), Path("worktree"))
    assert argv == [
        "holon",
        "flow",
        "launch-copy.json",
        "--checkpoint",
        "checkpoint.json",
        "--agent",
        SLOT_A.agent,
        "--model",
        SLOT_A.model,
        "--target-worktree",
        "worktree",
    ]
    args = build_parser().parse_args(argv[1:])
    assert (args.intent_file, args.checkpoint, args.target_worktree) == (
        "launch-copy.json",
        "checkpoint.json",
        "worktree",
    )
    assert (args.agent, args.model, args.issue, args.coverage) == (SLOT_A.agent, SLOT_A.model, None, None)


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
        json.dumps({"resume:slot-1": asdict(_QUEUED)}).encode(),
    ],
    ids=["not_text", "not_json", "not_an_object", "count_type", "unknown_state", "files_type", "not_a_card_id"],
)
def test_an_unreadable_resume_file_or_record_loads_as_no_resumes(tmp_path: Path, unreadable: bytes) -> None:
    path = tmp_path / SLOT_RESUMES_FILE
    path.write_bytes(unreadable)
    assert read_resume_records(path) == {}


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
        assert resumes.queued_for(SLOT_A.slot_id) == WorkEntry("7", RESUME_PICK_CLASS, ("pkg/a.py",))
        assert resumes.queued_for("slot-b") is None
        assert read_resume_records(tmp_path / SLOT_RESUMES_FILE)["7"].resumes == halt
        resumes.card_launched("7")
        assert resumes.queued_for(SLOT_A.slot_id) is None
        assert resumes.waiting_rows() == ()
    assert mover.calls == []
    assert resumes.halted(SLOT_A.slot_id, SLOT_A, _CARD_ENTRY, "the last halt", 9.0)
    assert resumes.queued_for(SLOT_A.slot_id) is None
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


def test_without_card_launches_wired_a_halt_is_left_to_the_plain_resume_entry(tmp_path: Path) -> None:
    write_resume_records(tmp_path / SLOT_RESUMES_FILE, {"7": _QUEUED})
    resumes = _resumes(tmp_path, RecordingMover(), card_launches_wired=False)
    assert not resumes.halted(SLOT_A.slot_id, SLOT_A, _CARD_ENTRY, "halt", 1.0)
    assert resumes.queued_for("slot-1") is None
    assert resumes.waiting_rows() == ()
    assert read_resume_records(tmp_path / SLOT_RESUMES_FILE) == {"7": _QUEUED}
