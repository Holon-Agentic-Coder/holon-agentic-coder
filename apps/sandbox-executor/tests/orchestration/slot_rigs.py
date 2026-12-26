from __future__ import annotations

import contextlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

import pytest
from sandbox_executor.cli import build_parser
from sandbox_executor.cli.commands import watch_slots
from sandbox_executor.orchestration.card_moves import CardMoveError
from sandbox_executor.orchestration.host_limits import HostReading
from sandbox_executor.orchestration.launch_ledger import LaunchLedger
from sandbox_executor.orchestration.slot_card_flows import card_flow_slug
from sandbox_executor.orchestration.slot_card_launcher import LAUNCH_INTENTS_DIR, CardFlowLauncher, FlowTarget
from sandbox_executor.orchestration.slot_launcher import FlowLauncher
from sandbox_executor.orchestration.slot_orchestrator import OrchestratorSeams
from sandbox_executor.orchestration.slot_resume_parking import checkpoint_beside
from sandbox_executor.orchestration.slot_resume_records import (
    RESUME_QUEUED,
    SLOT_RESUMES_FILE,
    ResumeRecord,
    write_resume_records,
)
from sandbox_executor.orchestration.slot_stage_budgets import METRICS_FILE
from sandbox_executor.orchestration.slot_stage_runner import STAGE_LOG_FILE, StageLog
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.stage_metrics import (
    ORCHESTRATOR_GAP_ROW,
    SLOT_IDLE_ROW,
    SLOT_RUNNING_ROW,
    STAGE_ATTEMPT_ROW,
    StageMetricsLog,
)
from sandbox_executor.orchestration.work_queue import WorkEntry

LEDGER_FILE = "launch-ledger.jsonl"
SLOT_A = SlotRow("slot-a", "claude", "opus", "local", (), True)
LOOP_START = 10_000.0
LOOP_POLL_SECONDS = 60.0


class RecordingMover:
    def __init__(self, fails: bool = False) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fails = fails

    def move(self, card_id: str, column: str) -> None:
        self.calls.append((card_id, column))
        if self.fails:
            raise CardMoveError("card move rejected")


class SlotRig:
    def __init__(self, tmp_path: Path, cards: list[dict[str, object]], slots: Sequence[str] = ("slot-1",)) -> None:
        self.state_dir = tmp_path / "state"
        self.lease_dir = tmp_path / "leases"
        self.table = tmp_path / "slots.json"
        self.cards = cards
        rows = [
            {"slot_id": slot_id, "agent": "agent-1", "model": "model-1", "runner_class": "local", "env_var_names": []}
            for slot_id in slots
        ]
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.table.write_text(json.dumps(rows), encoding="utf-8")

    def stage_rows(self, *stages: str) -> list[dict[str, Any]]:
        rows = StageLog(self.state_dir / STAGE_LOG_FILE).rows()
        return [row for row in rows if not stages or row["stage"] in stages]

    def ledger_rows(self, kind: str) -> list[dict[str, Any]]:
        return [row for row in LaunchLedger(self.state_dir / LEDGER_FILE).rows() if row["kind"] == kind]


def card_moves_to(state_dir: Path, column: str) -> list[dict[str, Any]]:
    return [row for row in LaunchLedger(state_dir / LEDGER_FILE).card_move_rows() if row["column"] == column]


def idle_intervals(state_dir: Path) -> list[tuple[str, float, float, str]]:
    return [
        (row["slot_id"], row["started_at"], row["ended_at"], row["idle_cause"])
        for row in StageMetricsLog(state_dir / METRICS_FILE).rows()
        if row["kind"] == SLOT_IDLE_ROW
    ]


def attempt_intervals(state_dir: Path) -> list[tuple[str, float, float]]:
    return [
        (row["card_id"], row["started_at"], row["ended_at"])
        for row in StageMetricsLog(state_dir / METRICS_FILE).rows()
        if row["kind"] == STAGE_ATTEMPT_ROW
    ]


def running_intervals(state_dir: Path) -> list[tuple[str, float, float, str]]:
    return [
        (row["slot_id"], row["started_at"], row["ended_at"], row["entry_id"])
        for row in StageMetricsLog(state_dir / METRICS_FILE).rows()
        if row["kind"] == SLOT_RUNNING_ROW
    ]


def orchestrator_gaps(state_dir: Path) -> list[tuple[float, float]]:
    return [
        (row["started_at"], row["ended_at"])
        for row in StageMetricsLog(state_dir / METRICS_FILE).rows()
        if row["kind"] == ORCHESTRATOR_GAP_ROW
    ]


def slot_metrics_json(capsys: pytest.CaptureFixture[str], log_path: Path, *extra: str) -> dict[str, Any]:
    capsys.readouterr()
    args = build_parser().parse_args(["slot-metrics", "--log", str(log_path), "--json", *extra])
    assert args._run(args) == 0
    return json.loads(capsys.readouterr().out)


def slot_metrics_text(capsys: pytest.CaptureFixture[str], log_path: Path, *extra: str) -> str:
    capsys.readouterr()
    args = build_parser().parse_args(["slot-metrics", "--log", str(log_path), *extra])
    assert args._run(args) == 0
    return capsys.readouterr().out


class LoopFinished(Exception):
    pass


@dataclass
class RefusedChild:
    stderr_text: str

    def __call__(self, argv: Sequence[str], env: dict[str, str], stderr: IO[bytes]) -> RefusedChild:
        stderr.write(self.stderr_text.encode())
        return self

    def poll(self) -> int:
        return 1


class TableModeLoop(SlotRig):
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launcher: FlowLauncher) -> None:
        super().__init__(tmp_path, [])
        self._now = LOOP_START
        self.monotonic = LOOP_START
        self.launcher = launcher
        self.seams: dict[str, Any] = {}
        self.between_passes: list[Callable[[], None]] = []
        self._waits_left = 0
        self._intent = self.table.with_name("intent.json")
        # why: the child environment always carries PATH and HOME, and a host value could rewrite a refusal text
        monkeypatch.setenv("PATH", "host-path-value")
        monkeypatch.setenv("HOME", "host-home-value")
        monkeypatch.setattr(watch_slots, "card_seams", self._card_seams)
        monkeypatch.setattr(watch_slots, "PushWakeListener", lambda repo=None: self)

    @property
    def now(self) -> float:
        return self._now

    @now.setter
    def now(self, value: float) -> None:
        delta = value - self._now
        self._now = value
        self.monotonic += delta

    def step_wall_clock(self, delta: float) -> None:
        self._now += delta

    def sleep_host(self, seconds: float) -> None:
        self._now += seconds
        self.monotonic += seconds

    def run(self, passes: int, *options: str) -> None:
        self._waits_left = passes - 1
        places = ["--slot-table", str(self.table), "--state-dir", str(self.state_dir), "--lease-dir"]
        registry = ["--flow-lease-dir", str(self.state_dir.parent / "flow-registry")]
        args = build_parser().parse_args(["watch-slots", *places, str(self.lease_dir), *registry, *options])
        with contextlib.suppress(LoopFinished):
            args._run(args)

    def wait(self, seconds: float, sleep: Callable[[float], None]) -> bool:
        if self._waits_left == 0:
            raise LoopFinished
        self._waits_left -= 1
        self.now += seconds
        if self.between_passes:
            self.between_passes.pop(0)()
        return False

    def use_slots(self, *slots: dict[str, object]) -> None:
        shared = {"agent": "agent-1", "model": "model-1", "runner_class": "local", "env_var_names": []}
        self.table.write_text(json.dumps([{**shared, **slot} for slot in slots]), encoding="utf-8")

    def refuse_card_launches(self, stderr_text: str) -> None:
        self._intent.write_text(json.dumps({"slug": "drafted-slug"}), encoding="utf-8")
        target = FlowTarget(self.state_dir / "worktree", self.state_dir, self._flow_state_of)
        spawn = RefusedChild(stderr_text)
        self.launcher = CardFlowLauncher(target, self._intent_files, "owner/repo", self.state_dir, spawn)

    def queue_resume(self, slot_id: str, card_id: str) -> None:
        slug = card_flow_slug(slot_id, card_id)
        launch_copy = self.state_dir / LAUNCH_INTENTS_DIR / f"{slug}.json"
        launch_copy.parent.mkdir(parents=True)
        launch_copy.write_text(json.dumps({"slug": slug, "target_branch": "main"}), encoding="utf-8")
        checkpoint = checkpoint_beside(self._flow_state_of({"slug": slug}))
        checkpoint.write_text(json.dumps({"current_stage": "execute", "intent_slug": slug}), encoding="utf-8")
        queued = ResumeRecord(slot_id, (), 1, "tests failed", RESUME_QUEUED, checkpoint=str(checkpoint))
        write_resume_records(self.state_dir / SLOT_RESUMES_FILE, {card_id: queued})

    def _intent_files(self, entry: WorkEntry) -> tuple[str, str]:
        return str(self._intent), "coverage.json"

    def _flow_state_of(self, intent: dict[str, Any]) -> Path:
        return self.state_dir / f"state-{intent['slug']}.json"

    def _card_seams(self, args: object, state_dir: Path, stage: object) -> OrchestratorSeams:
        wired: dict[str, Any] = {
            "launcher": self.launcher,
            "now": lambda: self.now,
            "monotonic": lambda: self.monotonic,
            "sleep": lambda seconds: None,
            "host_probe": lambda: HostReading(cpu_load=0.5, free_memory_mb=8_192.0),
            "read_open_pr_files": lambda: frozenset(),
            "read_intent_cards": lambda: tuple(self.cards),
        }
        wired.update(self.seams)
        return OrchestratorSeams(**wired)
