from __future__ import annotations

import json
import os
import shutil
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import IO, Any

import pytest
from sandbox_executor.cli import build_parser
from sandbox_executor.cli.commands._flow_terminal import state_file_path
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.orchestration.card_moves import COLUMN_IN_PROGRESS, COLUMN_READY
from sandbox_executor.orchestration.flow_exit import LAUNCHED, LaunchedFlowState, launch_record_path, slot_state_path
from sandbox_executor.orchestration.host_limits import HostReading
from sandbox_executor.orchestration.launch_ledger import FAILED_OUTCOME, LAUNCH_ROW, LAUNCHED_OUTCOME
from sandbox_executor.orchestration.slot_card_flows import content_fingerprint
from sandbox_executor.orchestration.slot_card_launcher import LAUNCH_INTENTS_DIR, CardFlowLauncher, FlowTarget
from sandbox_executor.orchestration.slot_card_parking import (
    DEFAULT_CARD_MAX_ATTEMPTS,
    STAGE_CARD_PARKED,
    CardFailure,
    SlotCardParking,
)
from sandbox_executor.orchestration.slot_gate import close_slots, reopen_slots
from sandbox_executor.orchestration.slot_lifecycle import (
    OUTCOME_ADVANCED,
    OUTCOME_STOPPED,
    STAGE_LAUNCH,
    STAGE_READINESS,
)
from sandbox_executor.orchestration.slot_model_jobs import JobResult, ModelJobDispatcher
from sandbox_executor.orchestration.slot_orchestrator import OrchestratorSeams, SlotOrchestrator
from sandbox_executor.orchestration.slot_resume import (
    RESUME_IDLE,
    RESUME_PARKED,
    SLOT_RESUMES_FILE,
    ResumeRecord,
    checkpoint_beside,
    read_resume_records,
    resume_argv,
    resume_checkpoint_or_refusal,
    write_resume_records,
)
from sandbox_executor.orchestration.slot_resume_parking import (
    HOLD_FINGERPRINT_FORM,
    HoldInputs,
    release_held_card,
    split_held_cards,
)
from sandbox_executor.orchestration.slot_resume_records import ResumeRecordsUnreadable
from sandbox_executor.orchestration.slot_stage_runner import SlotStageRunner
from sandbox_executor.orchestration.work_queue import RESUME_PICK_CLASS, WorkEntry
from tests.orchestration.slot_rigs import SLOT_A, RecordingMover, SlotRig, card_moves_to
from tests.process_helpers import checked_git

_SLUG = "slot-1-c7"
_CARD = "42"
_SLOT = "slot-1"
_FLOW_SLUG = "slot-1-c42"
_READY_CARD: dict[str, object] = {"entry_id": _CARD, "files": ["pkg/a.py"], "launch_ready": True}
_AGENT_AND_MODEL = ("--agent", "agent-1", "--model", "model-1")
_HOST_FREE = HostReading(cpu_load=0.5, free_memory_mb=8_192.0)
_HOST_OVER_ITS_LIMIT = HostReading(cpu_load=64.0, free_memory_mb=8_192.0)
_WAITING_FOR_ITS_SLOT = f"resume 1 of {DEFAULT_CARD_MAX_ATTEMPTS} waiting for slot {_SLOT}"
_GIT_DIR = str(Path(shutil.which("git") or "git").parent)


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
    assert "checkpoint-slot-1-c7.json is missing and no checkpoint in " in str(missing_checkpoint)
    assert str(missing_checkpoint).endswith(" records intent slug slot-1-c7")
    launch_copy.unlink()
    missing_copy = resume_checkpoint_or_refusal(launch, "slot-1", _SLUG, launch_copy)
    assert str(missing_copy).startswith("resume refused: launch copy ")
    assert str(missing_copy).endswith("slot-1-c7.json is missing")


def test_the_resume_command_is_read_back_by_the_flow_parser_without_issue_or_coverage() -> None:
    argv = resume_argv(SLOT_A, Path("launch-copy.json"), Path("checkpoint.json"), Path("worktree"))
    slot_options = ["--agent", SLOT_A.agent, "--model", SLOT_A.model, "--target-worktree", "worktree"]
    assert argv == ["holon", "flow", "launch-copy.json", "--checkpoint", "checkpoint.json", *slot_options]
    args = build_parser().parse_args(argv[1:])
    assert (args.intent_file, args.checkpoint, args.target_worktree) == (
        "launch-copy.json",
        "checkpoint.json",
        "worktree",
    )
    assert (args.agent, args.model, args.issue, args.coverage) == (SLOT_A.agent, SLOT_A.model, None, None)


@dataclass
class _FlowChild:
    exit_code: int | None

    def poll(self) -> int | None:
        return self.exit_code


class _RecordingSpawn:
    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.envs: list[dict[str, str]] = []
        self.child_stderr = b""
        self.exit_code: int | None = None

    def __call__(self, argv: Sequence[str], env: dict[str, str], stderr: IO[bytes]) -> _FlowChild:
        self.commands.append(list(argv))
        self.envs.append(dict(env))
        stderr.write(self.child_stderr)
        return _FlowChild(self.exit_code)


class _RecordingReadiness:
    def __init__(self) -> None:
        self.refusal_text: str | None = None
        self.asked: list[str] = []

    def refusal(self, entry: WorkEntry) -> str | None:
        self.asked.append(entry.entry_id)
        return self.refusal_text


class _ResumeRig(SlotRig):
    def __init__(self, tmp_path: Path, slots: Sequence[str] = (_SLOT,)) -> None:
        super().__init__(tmp_path, [dict(_READY_CARD)], slots)
        host_limited = [{**row, "max_cpu_load": 8.0} for row in json.loads(self.table.read_text(encoding="utf-8"))]
        self.table.write_text(json.dumps(host_limited), encoding="utf-8")
        self.now = 1_000.0
        self.host = _HOST_FREE
        self.spawn = _RecordingSpawn()
        self.mover = RecordingMover()
        self.readiness: _RecordingReadiness | None = None
        self.worktree = tmp_path / "worktree"
        self.flow_state_dir = tmp_path / "flows"
        self.flow_state = slot_state_path(self.flow_state_dir, _FLOW_SLUG)
        self.launch_copy = self.state_dir / LAUNCH_INTENTS_DIR / f"{_FLOW_SLUG}.json"
        self._intent = tmp_path / "intent.json"
        self._intent.write_text(json.dumps({"slug": "drafted-slug"}), encoding="utf-8")
        self.orchestrator = self.later_process()

    def later_process(self) -> SlotOrchestrator:
        target = FlowTarget(
            self.worktree, self.flow_state_dir, lambda intent: slot_state_path(self.flow_state_dir, intent["slug"])
        )
        intent_files = (str(self._intent), "coverage.json")
        launcher = CardFlowLauncher(target, lambda entry: intent_files, "owner/repo", self.state_dir, self.spawn)
        jobs = SimpleNamespace(submit=lambda job: "job", wait=lambda job_id, timeout_seconds: JobResult(ok=True))
        seams = OrchestratorSeams(
            launcher=launcher,
            now=lambda: self.now,
            sleep=lambda seconds: None,
            host_probe=lambda: self.host,
            read_open_pr_files=lambda: frozenset(),
            read_intent_cards=lambda: tuple(self.cards),
            card_mover=self.mover,
            stage_runner=SlotStageRunner(ModelJobDispatcher(jobs), lambda entry: intent_files),
            readiness=self.readiness,
            flow_state_dir=self.flow_state_dir,
        )
        return SlotOrchestrator(
            slot_table_path=self.table,
            state_dir=self.state_dir,
            lease_dir=self.lease_dir,
            grace_seconds=0.0,
            seams=seams,
        )

    def run_pass(self) -> dict[str, Any]:
        self.now += 10.0
        return self.orchestrator.run_pass()

    def flow_ends(self, status: str, cause: str) -> None:
        self.flow_state.parent.mkdir(parents=True, exist_ok=True)
        ended = {"status": status, "cause": cause, "stage": "implement"}
        self.flow_state.write_text(json.dumps(ended), encoding="utf-8")
        written_at_ns = int(self.now * 1_000_000_000)
        os.utime(self.flow_state, ns=(written_at_ns, written_at_ns))
        checkpoint_beside(self.flow_state).write_text("{}", encoding="utf-8")

    def spawned_flow_options(self) -> list[str]:
        return [command[3] for command in self.spawn.commands]

    def slot_leaves_the_table(self, slot_id: str, how: str) -> None:
        rows = json.loads(self.table.read_text(encoding="utf-8"))
        removed = [row for row in rows if row["slot_id"] != slot_id]
        disabled = [{**row, "enabled": row["slot_id"] != slot_id} for row in rows]
        self.table.write_text(json.dumps(removed if how == "removed" else disabled), encoding="utf-8")


@pytest.fixture(autouse=True)
def host_values_absent_from_refusal_texts(monkeypatch: pytest.MonkeyPatch) -> None:
    # why: the child environment always carries PATH and HOME, and a host value such as '/' would rewrite a refusal
    monkeypatch.setenv("PATH", "host-path-value")
    monkeypatch.setenv("HOME", "host-home-value")


def _rig_after_its_flow_ended(tmp_path: Path, status: str = "halted", slots: Sequence[str] = (_SLOT,)) -> _ResumeRig:
    rig = _ResumeRig(tmp_path, slots)
    rig.run_pass()
    rig.cards.clear()
    rig.flow_ends(status, "tests failed")
    return rig


def _resume_row(reason: str) -> dict[str, str]:
    return {"entry_id": _CARD, "pick_class": RESUME_PICK_CLASS, "reason": reason}


def test_a_halted_card_flow_is_resumed_from_its_checkpoint_with_its_intent_agent_and_model(tmp_path: Path) -> None:
    rig = _rig_after_its_flow_ended(tmp_path)
    rig.run_pass()
    launch_command, resume_command = rig.spawn.commands
    checkpoint = rig.flow_state_dir / f"checkpoint-{_FLOW_SLUG}.json"
    resume_from_checkpoint = ["holon", "flow", str(rig.launch_copy), "--checkpoint", str(checkpoint)]
    assert resume_command == [*resume_from_checkpoint, *_AGENT_AND_MODEL, "--target-worktree", str(rig.worktree)]
    assert launch_command[2] == str(rig.launch_copy)
    assert json.loads(rig.launch_copy.read_text(encoding="utf-8"))["slug"] == _FLOW_SLUG
    assert _SLOT not in [command[2] for command in rig.spawn.commands]
    assert rig.spawn.envs[1] == rig.spawn.envs[0] == {"PATH": "host-path-value", "HOME": "host-home-value"}


def test_a_resumed_flow_is_settled_against_the_card_it_was_launched_for(tmp_path: Path) -> None:
    rig = _rig_after_its_flow_ended(tmp_path)
    resumed = rig.run_pass()
    assert resumed["slots"] == [{"slot_id": _SLOT, "state": "running", "entry_id": _CARD, "runner_class": "local"}]
    newest_launch = rig.ledger_rows(LAUNCH_ROW)[-1]
    assert (newest_launch["entry_id"], newest_launch["entry_class"]) == (_CARD, RESUME_PICK_CLASS)
    assert newest_launch["outcome"] == LAUNCHED_OUTCOME
    rig.flow_ends("parked", "review blocked")
    rig.run_pass()
    halt_row = rig.stage_rows("implement")[-1]
    assert (halt_row["card_id"], halt_row["detail"]) == (_CARD, "review blocked")
    assert rig.mover.calls[-1] == (_CARD, COLUMN_READY)
    assert [(move["card_id"], move["slot_id"]) for move in card_moves_to(rig.state_dir, COLUMN_READY)] == [
        (_CARD, _SLOT)
    ]


@pytest.mark.parametrize(
    ("removed", "refusal_start", "refusal_end", "released_as"),
    [
        ("checkpoint", "resume refused: checkpoint ", f"checkpoint-{_FLOW_SLUG}.json is missing", []),
        ("launch_copy", "resume refused: launch copy ", f"{_FLOW_SLUG}.json is missing", []),
        ("launch_record", f"resume refused: slot {_SLOT} ", "has no launch record", ["--checkpoint"]),
    ],
    ids=["checkpoint", "launch_copy", "launch_record"],
)
def test_a_resume_that_cannot_be_built_parks_the_card_with_the_missing_part_named(
    tmp_path: Path, removed: str, refusal_start: str, refusal_end: str, released_as: list[str]
) -> None:
    rig = _rig_after_its_flow_ended(tmp_path)
    rig.host = _HOST_OVER_ITS_LIMIT
    rig.run_pass()
    resume_inputs = {
        "checkpoint": checkpoint_beside(rig.flow_state),
        "launch_copy": rig.launch_copy,
        "launch_record": launch_record_path(rig.flow_state_dir, _SLOT, LAUNCHED),
    }
    resume_inputs[removed].unlink()
    if removed == "launch_record":
        _record_written_before_checkpoints_were_kept(rig)
    rig.host = _HOST_FREE
    parked = rig.run_pass()
    (refusal,) = [row["detail"] for row in rig.stage_rows(STAGE_LAUNCH) if row["outcome"] == OUTCOME_STOPPED]
    assert refusal.startswith(refusal_start) and refusal.endswith(refusal_end)
    assert [(row["card_id"], row["detail"]) for row in rig.stage_rows(STAGE_CARD_PARKED)] == [(_CARD, refusal)]
    assert parked["queue"] == [_resume_row(f"resume parked; {refusal}")]
    assert [slot["state"] for slot in rig.run_pass()["slots"]] == ["open"]
    assert rig.spawned_flow_options() == ["--issue"]
    assert rig.mover.calls == [(_CARD, COLUMN_IN_PROGRESS), (_CARD, COLUMN_READY)]
    rig.cards.append(dict(_READY_CARD))
    rig.orchestrator = rig.later_process()
    assert [slot["state"] for slot in rig.run_pass()["slots"]] == ["open"]
    rig.cards[-1] = {**_READY_CARD, "body": "amended"}
    rig.run_pass()
    assert rig.spawned_flow_options() == ["--issue", *released_as]


def _record_written_before_checkpoints_were_kept(rig: _ResumeRig) -> None:
    records_path = rig.state_dir / SLOT_RESUMES_FILE
    records = read_resume_records(records_path)
    write_resume_records(records_path, {card: replace(record, checkpoint="") for card, record in records.items()})


def test_a_resume_the_flow_refuses_at_launch_parks_the_card_with_the_refusal_line(tmp_path: Path) -> None:
    rig = _rig_after_its_flow_ended(tmp_path)
    rig.spawn.child_stderr, rig.spawn.exit_code = b"flow: checkpoint belongs to another intent\n", 1
    parked = rig.run_pass()
    assert rig.spawned_flow_options() == ["--issue", "--checkpoint"]
    refused_and_parked = rig.stage_rows(STAGE_LAUNCH, STAGE_CARD_PARKED)[-2:]
    assert [row["detail"] for row in refused_and_parked] == ["flow: checkpoint belongs to another intent"] * 2
    assert parked["queue"] == [_resume_row("resume parked; flow: checkpoint belongs to another intent")]
    assert rig.mover.calls[-1] == (_CARD, COLUMN_READY)


def test_a_resume_queued_while_the_host_is_over_its_limit_is_launched_by_a_later_process(tmp_path: Path) -> None:
    rig = _rig_after_its_flow_ended(tmp_path)
    rig.host = _HOST_OVER_ITS_LIMIT
    assert rig.run_pass()["queue"] == [_resume_row(_WAITING_FOR_ITS_SLOT)]
    assert rig.spawned_flow_options() == ["--issue"]
    assert set(json.loads((rig.state_dir / SLOT_RESUMES_FILE).read_text(encoding="utf-8"))) == {_CARD}
    rig.host = _HOST_FREE
    rig.orchestrator = rig.later_process()
    assert rig.run_pass()["queue"] == []
    assert rig.spawned_flow_options() == ["--issue", "--checkpoint"]


def test_a_free_slot_does_not_take_the_resume_queued_for_a_closed_slot(tmp_path: Path) -> None:
    rig = _rig_after_its_flow_ended(tmp_path, slots=(_SLOT, "slot-2"))
    close_slots(rig.state_dir, [_SLOT])
    waiting = rig.run_pass()
    assert [(slot["slot_id"], slot["state"]) for slot in waiting["slots"]] == [(_SLOT, "closed"), ("slot-2", "open")]
    assert waiting["queue"] == [_resume_row(_WAITING_FOR_ITS_SLOT)]
    assert rig.spawned_flow_options() == ["--issue"]


def test_a_card_sharing_a_file_with_a_resume_queued_for_another_slot_waits_for_that_resume(tmp_path: Path) -> None:
    rig = _rig_after_its_flow_ended(tmp_path, slots=(_SLOT, "slot-2"))
    close_slots(rig.state_dir, [_SLOT])
    rig.cards.append({"entry_id": "43", "files": ["pkg/a.py", "pkg/b.py"], "launch_ready": True})
    rig.cards.append({"entry_id": "44", "files": ["pkg/c.py"], "launch_ready": True})
    waiting = rig.run_pass()
    assert [(slot["state"], slot["entry_id"]) for slot in waiting["slots"]] == [("closed", ""), ("running", "44")]
    sharing_a_file = {"entry_id": "43", "pick_class": "launch_ready", "reason": "overlap_running_flow"}
    assert waiting["queue"] == [sharing_a_file, _resume_row(_WAITING_FOR_ITS_SLOT)]
    reopen_slots(rig.state_dir, [_SLOT])
    resumed = rig.run_pass()
    assert [(slot["state"], slot["entry_id"]) for slot in resumed["slots"]] == [("running", _CARD), ("running", "44")]
    assert rig.spawned_flow_options() == ["--issue", "--issue", "--checkpoint"]


_OFF_THE_TABLE = pytest.mark.parametrize(
    ("how", "reason"),
    [("removed", f"slot {_SLOT} is no longer in the slot table"), ("disabled", f"slot {_SLOT} is disabled")],
    ids=["removed", "disabled"],
)


def _assert_parked_once_and_never_resumed(rig: _ResumeRig, parked: dict[str, Any], reason: str) -> None:
    assert parked["queue"] == [_resume_row(f"resume parked; {reason}")]
    assert [slot["slot_id"] for slot in parked["slots"]] == ["slot-2"]
    assert [(row["card_id"], row["detail"]) for row in rig.stage_rows(STAGE_CARD_PARKED)] == [(_CARD, reason)]
    rig.run_pass()
    assert rig.spawned_flow_options() == ["--issue"]
    assert rig.mover.calls == [(_CARD, COLUMN_IN_PROGRESS), (_CARD, COLUMN_READY)]


@_OFF_THE_TABLE
def test_a_flow_halting_on_a_slot_that_left_the_table_parks_its_card_with_the_slot_named(
    tmp_path: Path, how: str, reason: str
) -> None:
    rig = _ResumeRig(tmp_path, slots=(_SLOT, "slot-2"))
    rig.run_pass()
    rig.cards.clear()
    rig.slot_leaves_the_table(_SLOT, how)
    assert [slot["state"] for slot in rig.run_pass()["slots"]] == ["open", "draining"]
    rig.flow_ends("halted", "tests failed")
    _assert_parked_once_and_never_resumed(rig, rig.run_pass(), reason)


@_OFF_THE_TABLE
def test_a_queued_resume_is_parked_once_its_slot_leaves_the_table(tmp_path: Path, how: str, reason: str) -> None:
    rig = _rig_after_its_flow_ended(tmp_path, slots=(_SLOT, "slot-2"))
    rig.host = _HOST_OVER_ITS_LIMIT
    assert rig.run_pass()["queue"] == [_resume_row(_WAITING_FOR_ITS_SLOT)]
    rig.host = _HOST_FREE
    rig.slot_leaves_the_table(_SLOT, how)
    _assert_parked_once_and_never_resumed(rig, rig.run_pass(), reason)


def test_a_resume_is_launched_without_asking_a_readiness_check_that_would_now_refuse_it(tmp_path: Path) -> None:
    rig = _ResumeRig(tmp_path)
    readiness = rig.readiness = _RecordingReadiness()
    rig.orchestrator = rig.later_process()
    rig.run_pass()
    rig.cards.clear()
    rig.flow_ends("halted", "tests failed")
    readiness.refusal_text = "coverage record refused"
    assert rig.run_pass()["queue"] == []
    assert rig.spawned_flow_options() == ["--issue", "--checkpoint"]
    assert readiness.asked == [_CARD]
    assert [row["outcome"] for row in rig.stage_rows(STAGE_READINESS)] == [OUTCOME_ADVANCED]
    assert SlotCardParking(rig.state_dir).load() == {}


def test_resumes_stop_at_the_attempt_cap_and_the_card_is_parked_with_the_last_halt_cause(tmp_path: Path) -> None:
    rig = _rig_after_its_flow_ended(tmp_path)
    for resume in range(1, DEFAULT_CARD_MAX_ATTEMPTS + 1):
        rig.run_pass()
        assert rig.spawned_flow_options() == ["--issue", *["--checkpoint"] * resume]
        rig.flow_ends("halted", f"halt after resume {resume}")
    parked = rig.run_pass()
    assert len(rig.spawn.commands) == 1 + DEFAULT_CARD_MAX_ATTEMPTS
    last_halt_cause = f"halt after resume {DEFAULT_CARD_MAX_ATTEMPTS}"
    assert [row["detail"] for row in rig.stage_rows(STAGE_CARD_PARKED)] == [last_halt_cause]
    assert parked["queue"] == [_resume_row(f"resume parked; {last_halt_cause}")]
    assert rig.mover.calls.count((_CARD, COLUMN_READY)) == 1


def test_a_parked_card_flow_is_not_resumed(tmp_path: Path) -> None:
    rig = _rig_after_its_flow_ended(tmp_path, "parked")
    assert rig.run_pass()["queue"] == [_resume_row("resume parked; tests failed")]
    assert rig.spawned_flow_options() == ["--issue"]
    held = read_resume_records(rig.state_dir / SLOT_RESUMES_FILE)[_CARD]
    assert (held.state, held.checkpoint) == (RESUME_PARKED, str(checkpoint_beside(rig.flow_state)))
    assert rig.mover.calls[-1] == (_CARD, COLUMN_READY)


def test_a_state_dir_without_a_resume_file_runs_its_passes_as_before(tmp_path: Path) -> None:
    rig = _ResumeRig(tmp_path)
    rig.run_pass()
    rig.cards.clear()
    SlotCardParking(rig.state_dir).record_failure("77", CardFailure("draft_failed", "", "fingerprint"), rig.now)
    rig.orchestrator = rig.later_process()
    running = rig.run_pass()
    assert (running["queue"], [slot["state"] for slot in running["slots"]]) == ([], ["running"])
    rig.flow_ends("halted", "tests failed")
    rig.run_pass()
    assert rig.spawned_flow_options() == ["--issue", "--checkpoint"]


def test_a_card_parked_by_a_refused_resume_stays_parked_on_an_input_change_while_its_state_file_is_left(
    tmp_path: Path,
) -> None:
    rig = _rig_after_its_flow_ended(tmp_path)
    checkpoint_beside(rig.flow_state).unlink()
    assert rig.run_pass()["queue"] != []
    rig.cards.append(dict(_READY_CARD))
    assert rig.run_pass()["queue"] != []
    rig.cards[-1] = {**_READY_CARD, "body": "amended"}
    still_parked = f"resume parked; existing flow: state file {rig.flow_state}; no checkpoint to resume"
    assert rig.run_pass()["queue"] == [_resume_row(still_parked)]
    assert rig.spawned_flow_options() == ["--issue"]
    parked = read_resume_records(rig.state_dir / SLOT_RESUMES_FILE)[_CARD]
    assert (parked.state, parked.resumes) == (RESUME_PARKED, 0)
    rig.flow_state.unlink()
    rig.cards[-1] = {**_READY_CARD, "body": "amended again"}
    assert rig.run_pass()["queue"] == []
    assert rig.spawned_flow_options() == ["--issue", "--issue"]
    assert read_resume_records(rig.state_dir / SLOT_RESUMES_FILE)[_CARD].state == RESUME_IDLE


def test_a_slot_whose_resume_was_refused_stays_open_once_its_parked_card_runs_on_another_slot(tmp_path: Path) -> None:
    rig = _ResumeRig(tmp_path, slots=(_SLOT, "slot-2"))
    rig.cards.append({"entry_id": "44", "files": ["pkg/c.py"], "launch_ready": True})
    rig.run_pass()
    rig.cards.clear()
    rig.flow_ends("halted", "tests failed")
    slot_state_path(rig.flow_state_dir, "slot-2-c44").write_text(json.dumps({"status": "parked"}), encoding="utf-8")
    rig.host = _HOST_OVER_ITS_LIMIT
    rig.run_pass()
    launch_record_path(rig.flow_state_dir, _SLOT, LAUNCHED).unlink()
    checkpoint_beside(rig.flow_state).unlink()
    rig.host = _HOST_FREE
    assert [slot["state"] for slot in rig.run_pass()["slots"]] == ["open", "open"]
    assert [row["outcome"] for row in rig.ledger_rows(LAUNCH_ROW) if row["slot_id"] == _SLOT] == [
        LAUNCHED_OUTCOME,
        FAILED_OUTCOME,
    ]
    close_slots(rig.state_dir, [_SLOT])
    rig.cards.append({**_READY_CARD, "body": "amended"})
    assert rig.run_pass()["slots"][1]["state"] == "open"
    release_held_card(rig.state_dir / SLOT_RESUMES_FILE, _CARD)
    rig.flow_state.unlink()
    relaunched = rig.run_pass()
    assert [(slot["state"], slot["entry_id"]) for slot in relaunched["slots"]] == [("closed", ""), ("running", _CARD)]
    reopen_slots(rig.state_dir, [_SLOT])
    rig.cards.clear()
    for cards, slot_1 in (([], ("open", "")), ([{"entry_id": "45", "launch_ready": True}], ("running", "45"))):
        rig.cards.extend(cards)
        rig.orchestrator = rig.later_process()
        assert [(slot["state"], slot["entry_id"]) for slot in rig.run_pass()["slots"]] == [slot_1, ("running", _CARD)]


def _held_after_the_attempt_cap(tmp_path: Path, slots: Sequence[str] = (_SLOT,)) -> _ResumeRig:
    rig = _rig_after_its_flow_ended(tmp_path, slots=slots)
    for resume in range(1, DEFAULT_CARD_MAX_ATTEMPTS + 1):
        rig.run_pass()
        rig.flow_ends("halted", f"halt after resume {resume}")
    rig.run_pass()
    return rig


def test_a_card_held_after_its_last_resume_stays_held_across_passes_and_a_second_orchestrator(tmp_path: Path) -> None:
    rig = _held_after_the_attempt_cap(tmp_path)
    spawned = rig.spawned_flow_options()
    rig.cards.append({**_READY_CARD, "column": "Ready"})
    for orchestrator in (rig.orchestrator, rig.later_process(), rig.later_process()):
        rig.orchestrator = orchestrator
        held = rig.run_pass()
        assert held["queue"] == [_resume_row(f"resume parked; halt after resume {DEFAULT_CARD_MAX_ATTEMPTS}")]
        assert [slot["state"] for slot in held["slots"]] == ["open"]
    assert rig.spawned_flow_options() == spawned


def test_a_held_card_moved_between_columns_stays_held_and_an_input_change_resumes_its_flow(tmp_path: Path) -> None:
    rig = _rig_after_its_flow_ended(tmp_path, "parked")
    rig.run_pass()
    rig.cards.append({**_READY_CARD, "column": "Ready"})
    rig.run_pass()
    recorded = read_resume_records(rig.state_dir / SLOT_RESUMES_FILE)[_CARD]
    assert (recorded.state, recorded.fingerprint[: len(HOLD_FINGERPRINT_FORM)]) == (
        RESUME_PARKED,
        HOLD_FINGERPRINT_FORM,
    )
    rig.cards[-1] = {**_READY_CARD, "column": "In progress"}
    rig.orchestrator = rig.later_process()
    rig.run_pass()
    assert read_resume_records(rig.state_dir / SLOT_RESUMES_FILE)[_CARD] == recorded
    assert rig.spawned_flow_options() == ["--issue"]
    rig.cards[-1] = {**_READY_CARD, "body": "an amended card"}
    rig.run_pass()
    assert rig.spawn.commands[-1][3:5] == ["--checkpoint", str(checkpoint_beside(rig.flow_state))]


def test_a_held_card_released_after_its_slot_ran_another_card_resumes_its_own_checkpoint(tmp_path: Path) -> None:
    rig = _rig_after_its_flow_ended(tmp_path, "parked")
    rig.run_pass()
    rig.cards.append({"entry_id": "44", "files": ["pkg/c.py"], "launch_ready": True})
    assert [slot["entry_id"] for slot in rig.run_pass()["slots"]] == ["44"]
    released = release_held_card(rig.state_dir / SLOT_RESUMES_FILE, _CARD)
    assert released == f"released card {_CARD} (resume queued on slot {_SLOT})"
    rig.cards.clear()
    other_flow = slot_state_path(rig.flow_state_dir, "slot-1-c44")
    other_flow.write_text(json.dumps({"status": "parked"}), encoding="utf-8")
    resumed = rig.run_pass()
    assert [slot["entry_id"] for slot in resumed["slots"]] == [_CARD]
    checkpoint = rig.flow_state_dir / f"checkpoint-{_FLOW_SLUG}.json"
    assert rig.spawn.commands[-1][2:5] == [str(rig.launch_copy), "--checkpoint", str(checkpoint)]
    assert rig.spawned_flow_options() == ["--issue", "--issue", "--checkpoint"]


def test_a_record_written_before_holds_kept_a_checkpoint_still_loads_and_holds_its_card(tmp_path: Path) -> None:
    rig = _ResumeRig(tmp_path)
    older_shape = {"slot_id": _SLOT, "files": ["pkg/a.py"], "resumes": 3, "halt_cause": "tests failed"}
    older_record = {**older_shape, "state": "parked", "reason": "tests failed"}
    (rig.state_dir).mkdir(parents=True)
    (rig.state_dir / SLOT_RESUMES_FILE).write_text(json.dumps({_CARD: older_record}), encoding="utf-8")
    held = rig.run_pass()
    assert held["queue"] == [_resume_row("resume parked; tests failed")]
    assert rig.spawn.commands == []
    loaded = read_resume_records(rig.state_dir / SLOT_RESUMES_FILE)[_CARD]
    assert (loaded.state, loaded.checkpoint, loaded.resumes) == (RESUME_PARKED, "", 3)


def test_a_card_whose_resume_waits_for_its_own_slot_is_not_launched_fresh_on_another(tmp_path: Path) -> None:
    rig = _rig_after_its_flow_ended(tmp_path, slots=(_SLOT, "slot-2"))
    close_slots(rig.state_dir, [_SLOT])
    rig.cards.append(dict(_READY_CARD))
    waiting = rig.run_pass()
    assert [(slot["slot_id"], slot["state"]) for slot in waiting["slots"]] == [(_SLOT, "closed"), ("slot-2", "open")]
    assert waiting["queue"] == [_resume_row(_WAITING_FOR_ITS_SLOT)]
    assert rig.spawned_flow_options() == ["--issue"]


def _flow_branch_in_worktree(rig: _ResumeRig, monkeypatch: pytest.MonkeyPatch, branch: str) -> None:
    monkeypatch.setenv("PATH", _GIT_DIR)
    rig.worktree.mkdir(parents=True, exist_ok=True)
    checked_git(rig.worktree, "init", "-q")
    checked_git(rig.worktree, "commit", "-q", "--allow-empty", "-m", "base")
    checked_git(rig.worktree, "update-ref", branch, "HEAD")


def test_a_card_whose_flow_left_a_branch_is_held_across_passes_until_a_release_sets_that_branch_aside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = _ResumeRig(tmp_path)
    branch = f"refs/heads/I-123-{_FLOW_SLUG}/_"
    _flow_branch_in_worktree(rig, monkeypatch, branch)
    reason = f"existing flow: branch {branch}; no checkpoint to resume"
    for orchestrator in (rig.orchestrator, rig.later_process(), rig.later_process()):
        rig.orchestrator = orchestrator
        assert rig.run_pass()["queue"] == [_resume_row(f"resume parked; {reason}")]
    rig.cards[-1] = {**_READY_CARD, "body": "an amended card"}
    assert rig.run_pass()["queue"] == [_resume_row(f"resume parked; {reason}")]
    assert rig.spawn.commands == []
    released = release_held_card(rig.state_dir / SLOT_RESUMES_FILE, _CARD)
    assert released == (
        f"released card {_CARD} (no checkpoint; {reason}; set aside {branch}; the next pass holds it again on any "
        "other branch, state file or checkpoint)"
    )
    rig.run_pass()
    assert rig.spawned_flow_options() == ["--issue"]
    assert checked_git(rig.worktree, "for-each-ref", "--format=%(refname)", branch) == branch


def test_a_card_whose_flow_left_only_a_checkpoint_is_held_until_released_and_then_resumed_once(tmp_path: Path) -> None:
    rig = _rig_after_its_flow_ended(tmp_path)
    rig.host = _HOST_OVER_ITS_LIMIT
    rig.run_pass()
    (rig.state_dir / SLOT_RESUMES_FILE).unlink()
    rig.host = _HOST_FREE
    rig.cards.append(dict(_READY_CARD))
    checkpoint = checkpoint_beside(rig.flow_state)
    assert rig.run_pass()["queue"] == [_resume_row(f"resume parked; existing flow: checkpoint {checkpoint}")]
    assert rig.spawned_flow_options() == ["--issue"]
    released = release_held_card(rig.state_dir / SLOT_RESUMES_FILE, _CARD)
    assert released == f"released card {_CARD} (resume queued on slot {_SLOT})"
    rig.cards.clear()
    rig.run_pass()
    rig.run_pass()
    assert rig.spawned_flow_options() == ["--issue", "--checkpoint"]
    assert rig.spawn.commands[-1][4] == str(checkpoint)


def test_a_damaged_resume_file_stops_every_launch_and_resume_and_is_never_rewritten(tmp_path: Path) -> None:
    rig = _ResumeRig(tmp_path)
    rig.run_pass()
    records_path = rig.state_dir / SLOT_RESUMES_FILE
    records_path.write_bytes(b"{not json")
    rig.flow_ends("halted", "tests failed")
    stopped = rig.run_pass()
    assert stopped["queue"] == [
        _resume_row(f"resume records file {records_path} cannot be read; no card launches or resumes")
    ]
    assert rig.spawned_flow_options() == ["--issue"]
    assert rig.mover.calls == [(_CARD, COLUMN_IN_PROGRESS), (_CARD, COLUMN_READY)]
    with pytest.raises(ValueError, match="cannot be read"):
        release_held_card(records_path, _CARD)
    rig.orchestrator = rig.later_process()
    rig.run_pass()
    assert rig.spawned_flow_options() == ["--issue"]
    assert records_path.read_bytes() == b"{not json"


def test_a_hold_recorded_with_the_earlier_fingerprint_form_stays_held_and_is_recorded_again(tmp_path: Path) -> None:
    rig = _ResumeRig(tmp_path)
    earlier_form = ResumeRecord(_SLOT, ("pkg/a.py",), 3, "tests failed", RESUME_PARKED, "tests failed", "", "0" * 64)
    write_resume_records(rig.state_dir / SLOT_RESUMES_FILE, {_CARD: earlier_form})
    assert rig.run_pass()["queue"] == [_resume_row("resume parked; tests failed")]
    recorded = read_resume_records(rig.state_dir / SLOT_RESUMES_FILE)[_CARD]
    assert (recorded.state, recorded.fingerprint.startswith(HOLD_FINGERPRINT_FORM)) == (RESUME_PARKED, True)
    assert rig.spawn.commands == []
    rig.cards[-1] = {**_READY_CARD, "body": "an amended card"}
    rig.run_pass()
    assert rig.spawned_flow_options() == ["--issue"]


def test_an_input_change_releasing_a_card_held_at_the_attempt_cap_resets_its_resume_count(tmp_path: Path) -> None:
    rig = _held_after_the_attempt_cap(tmp_path)
    rig.cards.append(dict(_READY_CARD))
    rig.run_pass()
    assert read_resume_records(rig.state_dir / SLOT_RESUMES_FILE)[_CARD].resumes == DEFAULT_CARD_MAX_ATTEMPTS
    rig.cards[-1] = {**_READY_CARD, "body": "an amended card"}
    rig.run_pass()
    assert rig.spawned_flow_options()[-1] == "--checkpoint"
    assert read_resume_records(rig.state_dir / SLOT_RESUMES_FILE)[_CARD].resumes == 0


_EARLIER_SHAPE_RECORD = {
    "slot_id": "slot-1",
    "files": ["pkg/a.py"],
    "resumes": 2,
    "halt_cause": "tests failed",
    "state": "parked",
    "reason": "tests failed",
    "checkpoint": "",
    "fingerprint": "content-v2:0123",
    "found": "",
}


def _parked_pass(records_path: Path, card_body: str) -> tuple[str, ...]:
    entry = WorkEntry(_CARD, "launch_ready", ("pkg/a.py",))
    inputs = HoldInputs(lambda held: content_fingerprint(held, card_body, ()), lambda held, earlier: None)
    return split_held_cards(records_path, [entry], inputs, persist=True).held


def test_a_record_written_before_this_change_loads_and_its_card_stays_held_with_its_resume_count(
    tmp_path: Path,
) -> None:
    records_path = tmp_path / SLOT_RESUMES_FILE
    records_path.write_text(json.dumps({_CARD: _EARLIER_SHAPE_RECORD}), encoding="utf-8")
    loaded = read_resume_records(records_path)[_CARD]
    assert (loaded.held_branches, loaded.set_aside_branches, loaded.resumes) == ((), (), 2)
    assert _parked_pass(records_path, "card body") == (_CARD,)
    kept = read_resume_records(records_path)[_CARD]
    assert (kept.state, kept.resumes, kept.fingerprint.startswith(HOLD_FINGERPRINT_FORM)) == (RESUME_PARKED, 2, True)
    records_path.write_text(json.dumps({_CARD: {**_EARLIER_SHAPE_RECORD, "held_branches": "I-1"}}), encoding="utf-8")
    with pytest.raises(ResumeRecordsUnreadable):
        read_resume_records(records_path)


def test_a_body_edit_that_changes_no_launch_input_keeps_the_resume_count_and_a_criterion_edit_releases(
    tmp_path: Path,
) -> None:
    records_path = tmp_path / SLOT_RESUMES_FILE
    body = "Goal: hold\n\n- [ ] a parked card is never launched fresh\n"
    held = ResumeRecord(_SLOT, ("pkg/a.py",), 2, "tests failed", RESUME_PARKED, "tests failed")
    entry = WorkEntry(_CARD, "launch_ready", ("pkg/a.py",))
    fingerprinted = replace(held, fingerprint=content_fingerprint(entry, body, ()))
    write_resume_records(records_path, {_CARD: fingerprinted})
    ticked = body.replace("- [ ]", "- [x]") + "\n## Pull request\n\n- #2100\n"
    assert _parked_pass(records_path, ticked) == (_CARD,)
    assert read_resume_records(records_path)[_CARD] == fingerprinted
    assert _parked_pass(records_path, ticked.replace("never launched fresh", "never launched twice")) == ()
    released = read_resume_records(records_path)[_CARD]
    assert (released.state, released.resumes) == (RESUME_IDLE, 0)
