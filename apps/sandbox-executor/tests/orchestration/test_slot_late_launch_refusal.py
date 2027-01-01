from __future__ import annotations

import json
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO

import pytest
from sandbox_executor.orchestration.card_moves import COLUMN_READY
from sandbox_executor.orchestration.flow_exit import confirm_launching, record_launching
from sandbox_executor.orchestration.host_limits import HostReading
from sandbox_executor.orchestration.slot_card_launcher import CardFlowLauncher, FlowTarget
from sandbox_executor.orchestration.slot_card_parking import (
    DEFAULT_CARD_BACKOFF_SECONDS,
    DEFAULT_CARD_MAX_ATTEMPTS,
    SlotCardParking,
)
from sandbox_executor.orchestration.slot_launch_refusal import LAUNCH_REFUSALS_DIR
from sandbox_executor.orchestration.slot_orchestrator import OrchestratorSeams, SlotOrchestrator
from sandbox_executor.orchestration.slot_resume import (
    RESUME_PARKED,
    RESUME_QUEUED,
    SLOT_RESUMES_FILE,
    read_resume_records,
)
from sandbox_executor.orchestration.slot_resume_records import ResumeRecord, write_resume_records
from sandbox_executor.orchestration.work_queue import WorkEntry
from tests.orchestration.slot_rigs import SlotRig

_CARD = "42"
_SLOT = "slot-1"
_PAST_BACK_OFF = DEFAULT_CARD_BACKOFF_SECONDS + 1.0


@dataclass
class _MutableChild:
    exit_code: int | None = None

    def poll(self) -> int | None:
        return self.exit_code


class _RecordingMover:
    def __init__(self) -> None:
        self.moves: list[tuple[str, str]] = []
        self.last_column: dict[str, str] = {}

    def move(self, card_id: str, column: str) -> None:
        self.moves.append((card_id, column))
        self.last_column[card_id] = column


class _LateFlowSpawn:
    def __init__(self) -> None:
        self.child_stderr = b"late refusal: model endpoint rejected request\n"
        self.children: list[_MutableChild] = []

    def __call__(self, argv: Sequence[str], env: dict[str, str], stderr: IO[bytes]) -> _MutableChild:
        stderr.write(self.child_stderr)
        child = _MutableChild(None)
        self.children.append(child)
        return child


class _LateHarness(SlotRig):
    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path, [{"entry_id": _CARD, "files": [], "launch_ready": True, "body": "v1"}])
        self.table.write_text(
            json.dumps([{"slot_id": _SLOT, "agent": "agent-1", "model": "model-1", "runner_class": "local"}]),
            encoding="utf-8",
        )
        self.now = 1_000.0
        self.spawn = _LateFlowSpawn()
        self.mover = _RecordingMover()
        self.refusals = SlotCardParking(self.state_dir / LAUNCH_REFUSALS_DIR)
        self.flow_state_dir = tmp_path / "flow-state"
        self.intent = tmp_path / "intent.json"
        self.intent.write_text(json.dumps({"slug": "drafted-slug"}), encoding="utf-8")
        target = FlowTarget(self.state_dir / "worktree", self.flow_state_dir, self._flow_state_of)
        self.launcher = CardFlowLauncher(target, self._intent_files, "owner/repo", self.state_dir, self.spawn)
        seams = OrchestratorSeams(
            launcher=self.launcher,
            now=lambda: self.now,
            sleep=lambda seconds: None,
            host_probe=lambda: HostReading(cpu_load=0.5, free_memory_mb=8_192.0),
            read_open_pr_files=lambda: frozenset(),
            read_intent_cards=lambda: tuple(self.cards),
            card_mover=self.mover,
            flow_state_dir=self.flow_state_dir,
        )
        self.orchestrator = SlotOrchestrator(
            slot_table_path=self.table,
            state_dir=self.state_dir,
            lease_dir=self.lease_dir,
            grace_seconds=0.0,
            seams=seams,
        )

    def _flow_state_of(self, intent: dict[str, object]) -> Path:
        return self.flow_state_dir / f"state-{intent['slug']}.json"

    def _intent_files(self, entry: WorkEntry) -> tuple[str, str]:
        return str(self.intent), "coverage.json"

    def pass_after(self, seconds: float = 0.0) -> dict[str, object]:
        self.now += seconds
        return self.orchestrator.run_pass()

    def checkpoint_path(self) -> Path:
        return self.flow_state_dir / f"checkpoint-{_SLOT}-c{_CARD}.json"

    def card_state_path(self) -> Path:
        return self.flow_state_dir / f"state-{_SLOT}-c{_CARD}.json"


@pytest.fixture
def late_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _LateHarness:
    monkeypatch.setenv("PATH", "host-path-value")
    monkeypatch.setenv("HOME", "host-home-value")
    return _LateHarness(tmp_path)


def test_late_refusal_after_grace_records_stage_row_count_backoff_and_park(late_harness: _LateHarness) -> None:
    launched = late_harness.pass_after()
    assert launched["slots"] == [{"slot_id": _SLOT, "state": "running", "entry_id": _CARD, "runner_class": "local"}]
    assert len(late_harness.spawn.children) == 1

    late_harness.spawn.children[-1].exit_code = 2
    settled = late_harness.pass_after(5.0)

    assert settled["slots"] == [{"slot_id": _SLOT, "state": "open", "entry_id": "", "runner_class": "local"}]
    assert settled["all_idle"] is False
    assert late_harness.refusals.load()[_CARD].attempts == 1
    assert [(row["outcome"], row["detail"]) for row in late_harness.stage_rows("launch")] == [
        ("advanced", ""),
        ("stopped", "late refusal: model endpoint rejected request"),
    ]
    assert (_CARD, COLUMN_READY) in late_harness.mover.moves
    synthetic = json.loads((late_harness.flow_state_dir / f"state-{_SLOT}.json").read_text(encoding="utf-8"))
    assert synthetic["status"] == "parked"
    assert synthetic["without_flow_state"] is True
    assert synthetic["checkpoint_written"] is False
    assert read_resume_records(late_harness.state_dir / SLOT_RESUMES_FILE) == {}


def test_three_consecutive_late_refusals_increment_count_and_park_on_third(late_harness: _LateHarness) -> None:
    for expected_attempts in range(1, DEFAULT_CARD_MAX_ATTEMPTS + 1):
        late_harness.pass_after(_PAST_BACK_OFF)
        # why: surviving the grace clears the on-disk record while the in-memory prior record is kept
        assert late_harness.refusals.load() == {}
        late_harness.spawn.children[-1].exit_code = 1
        settled = late_harness.pass_after(5.0)
        assert late_harness.refusals.load()[_CARD].attempts == expected_attempts
        assert settled["all_idle"] is False

    assert len(late_harness.stage_rows("park")) == 1
    launches_before = len(late_harness.spawn.children)
    late_harness.pass_after(_PAST_BACK_OFF)
    assert len(late_harness.spawn.children) == launches_before


def test_flow_that_wrote_a_new_checkpoint_since_launch_is_not_a_late_refusal(late_harness: _LateHarness) -> None:
    late_harness.pass_after()
    cp = late_harness.checkpoint_path()
    cp.parent.mkdir(parents=True, exist_ok=True)
    cp.write_text(json.dumps({"intent_slug": f"{_SLOT}-c{_CARD}"}), encoding="utf-8")
    late_harness.spawn.children[-1].exit_code = 1

    late_harness.pass_after(5.0)

    assert late_harness.refusals.load() == {}
    assert [row["outcome"] for row in late_harness.stage_rows("launch")] == ["advanced"]


def test_flow_with_older_unmodified_checkpoint_counts_as_late_refusal(late_harness: _LateHarness) -> None:
    cp = late_harness.checkpoint_path()
    cp.parent.mkdir(parents=True, exist_ok=True)
    cp.write_text(json.dumps({"intent_slug": f"{_SLOT}-c{_CARD}"}), encoding="utf-8")
    os.utime(cp, (500.0, 500.0))

    late_harness.pass_after()
    late_harness.spawn.children[-1].exit_code = 1
    late_harness.pass_after(5.0)

    assert late_harness.refusals.load()[_CARD].attempts == 1
    assert [(row["outcome"], row["detail"]) for row in late_harness.stage_rows("launch")] == [
        ("advanced", ""),
        ("stopped", "late refusal: model endpoint rejected request"),
    ]


def test_flow_that_wrote_flow_state_is_not_a_late_refusal(late_harness: _LateHarness) -> None:
    late_harness.pass_after()
    state_path = late_harness.card_state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({"status": "parked", "stage": "plan", "halt_cause": "bad plan"}), encoding="utf-8")
    late_harness.spawn.children[-1].exit_code = 1

    late_harness.pass_after(5.0)

    assert late_harness.refusals.load() == {}
    assert [row["outcome"] for row in late_harness.stage_rows("launch")] == ["advanced"]


@pytest.mark.parametrize("exit_code", [0, 4, -9, -15])
def test_zero_waiting_or_signal_exit_codes_are_not_late_refusals(late_harness: _LateHarness, exit_code: int) -> None:
    late_harness.pass_after()
    late_harness.spawn.children[-1].exit_code = exit_code

    late_harness.pass_after(5.0)

    assert late_harness.refusals.load() == {}
    assert [row["outcome"] for row in late_harness.stage_rows("launch")] == ["advanced"]


def test_still_running_flow_is_not_a_late_refusal(late_harness: _LateHarness) -> None:
    late_harness.pass_after()
    still_running = late_harness.pass_after(5.0)

    assert still_running["slots"] == [
        {"slot_id": _SLOT, "state": "running", "entry_id": _CARD, "runner_class": "local"}
    ]
    assert late_harness.refusals.load() == {}
    assert [row["outcome"] for row in late_harness.stage_rows("launch")] == ["advanced"]


def test_late_refusal_of_resumed_card_parks_resume_with_refusal_text(late_harness: _LateHarness) -> None:
    slug = f"{_SLOT}-c{_CARD}"
    launch_copy = late_harness.state_dir / "launch-intents" / f"{slug}.json"
    launch_copy.parent.mkdir(parents=True, exist_ok=True)
    launch_copy.write_text(json.dumps({"slug": slug, "target_branch": "main"}), encoding="utf-8")
    cp = late_harness.checkpoint_path()
    cp.parent.mkdir(parents=True, exist_ok=True)
    cp.write_text(json.dumps({"intent_slug": slug}), encoding="utf-8")
    os.utime(cp, (500.0, 500.0))
    write_resume_records(
        late_harness.state_dir / SLOT_RESUMES_FILE,
        {_CARD: ResumeRecord(_SLOT, (), 1, "prior halt", RESUME_QUEUED, "", str(cp))},
    )

    launched = late_harness.pass_after()
    assert launched["slots"] == [{"slot_id": _SLOT, "state": "running", "entry_id": _CARD, "runner_class": "local"}]

    late_harness.spawn.children[-1].exit_code = 1
    settled = late_harness.pass_after(5.0)

    records = read_resume_records(late_harness.state_dir / SLOT_RESUMES_FILE)
    assert records[_CARD].state == RESUME_PARKED
    assert "late refusal: model endpoint rejected request" in records[_CARD].reason
    assert settled["slots"] == [{"slot_id": _SLOT, "state": "open", "entry_id": "", "runner_class": "local"}]
    launches_before = len(late_harness.spawn.children)
    late_harness.pass_after(_PAST_BACK_OFF)
    assert len(late_harness.spawn.children) == launches_before


def test_late_refusal_of_resumed_card_with_checkpoint_outside_flow_state_dir(
    late_harness: _LateHarness, tmp_path: Path
) -> None:
    slug = f"{_SLOT}-c{_CARD}"
    launch_copy = late_harness.state_dir / "launch-intents" / f"{slug}.json"
    launch_copy.parent.mkdir(parents=True, exist_ok=True)
    launch_copy.write_text(json.dumps({"slug": slug, "target_branch": "main"}), encoding="utf-8")
    external_dir = tmp_path / "separate-worktree-state"
    cp = external_dir / f"checkpoint-{slug}.json"
    cp.parent.mkdir(parents=True, exist_ok=True)
    cp.write_text(json.dumps({"intent_slug": slug}), encoding="utf-8")
    os.utime(cp, (500.0, 500.0))
    record_launching(late_harness.flow_state_dir, _SLOT, late_harness.flow_state_dir / f"state-{_SLOT}-c99.json")
    confirm_launching(late_harness.flow_state_dir, _SLOT)
    write_resume_records(
        late_harness.state_dir / SLOT_RESUMES_FILE,
        {_CARD: ResumeRecord(_SLOT, (), 1, "prior halt", RESUME_QUEUED, "", str(cp))},
    )

    launched = late_harness.pass_after()
    assert launched["slots"] == [{"slot_id": _SLOT, "state": "running", "entry_id": _CARD, "runner_class": "local"}]

    late_harness.spawn.children[-1].exit_code = 1
    settled = late_harness.pass_after(5.0)

    synthetic = json.loads((late_harness.flow_state_dir / f"state-{_SLOT}.json").read_text(encoding="utf-8"))
    assert synthetic["checkpoint_written"] is False
    records = read_resume_records(late_harness.state_dir / SLOT_RESUMES_FILE)
    assert records[_CARD].state == RESUME_PARKED
    assert "late refusal: model endpoint rejected request" in records[_CARD].reason
    assert settled["slots"] == [{"slot_id": _SLOT, "state": "open", "entry_id": "", "runner_class": "local"}]
    assert [(row["outcome"], row["detail"]) for row in late_harness.stage_rows("launch")] == [
        ("advanced", ""),
        ("stopped", "late refusal: model endpoint rejected request"),
    ]
