from __future__ import annotations

import json
import os
import socket
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.cli import build_parser
from sandbox_executor.cli.commands import watch_slots
from sandbox_executor.cli.commands._flow_registry_launch import (
    open_pr_and_recorded_files,
    seams_reading_flow_registry,
)
from sandbox_executor.orchestration import flow_registry, slot_launcher
from sandbox_executor.orchestration.flow_lease import FlowLeaseRequest, claim_flow_lease
from sandbox_executor.orchestration.flow_registry import FlowRecord, FlowRegistry
from sandbox_executor.orchestration.host_limits import HostReading
from sandbox_executor.orchestration.slot_launcher import SubprocessLauncher
from sandbox_executor.orchestration.slot_orchestrator import OrchestratorSeams, SlotOrchestrator
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.work_queue import WorkEntry, build_running_context, pick_ready

_DEAD_PID = 9_999_002
_FOREIGN_HOST = "another-host.example"
_ROW = SlotRow("slot-1", "agent-1", "model-1", "local", (), True)


def _seed_record(registry_dir: Path, *scope: str, pid: int | None = None, host: str | None = None) -> None:
    record = FlowRecord(
        slug="direct",
        issue="acme/repo#3",
        pid=pid or os.getpid(),
        host=host or socket.gethostname(),
        worktree="/work/direct",
        intent_path="intents/direct.json",
        scope=scope,
        recorded_at=1.0,
    )
    assert FlowRegistry(registry_dir).claim(record, refuse_overlap=False) == []


def _alive_unless_dead(pid: int) -> bool:
    return pid != _DEAD_PID


class _FakeChild:
    def poll(self) -> int | None:
        return None


def _recording_popen(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    commands: list[list[str]] = []

    def popen(command: list[str], **_kwargs: Any) -> _FakeChild:
        commands.append(list(command))
        return _FakeChild()

    monkeypatch.setattr(slot_launcher.subprocess, "Popen", popen)
    return commands


def _recording_queue_launcher(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    commands: list[list[str]] = []

    def run(command: list[str], check: bool) -> SimpleNamespace:
        commands.append(list(command))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(watch_slots, "subprocess", SimpleNamespace(run=run))
    return commands


def _queue_statuses(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, queue: list[dict[str, object]], registry: Path | None
) -> list[str]:
    queue_path = tmp_path / "queue.json"
    queue_path.write_text(json.dumps(queue), encoding="utf-8")
    registry_options = [] if registry is None else ["--flow-lease-dir", str(registry)]
    options = ["--lease-dir", str(tmp_path / "leases"), *registry_options, "--once", "--json"]
    args = build_parser().parse_args(["watch-slots", "--queue", str(queue_path), *options])
    args._run(args)
    return [outcome["status"] for outcome in json.loads(capsys.readouterr().out)]


def test_a_queue_launch_passes_the_registry_as_lease_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    commands = _recording_queue_launcher(monkeypatch)
    registry = tmp_path / "flow-leases"
    queue: list[dict[str, object]] = [{"slot_id": "slot-1", "files": ["src/a.py"]}]
    assert _queue_statuses(capsys, tmp_path, queue, registry) == ["launched"]
    assert commands == [["holon", "flow", "--lease-dir", str(registry), "slot-1"]]


def test_a_queue_item_overlapping_a_recorded_flow_is_skipped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    commands = _recording_queue_launcher(monkeypatch)
    registry = tmp_path / "flow-leases"
    _seed_record(registry, "src/a.py")
    queue: list[dict[str, object]] = [
        {"slot_id": "slot-1", "files": ["src/a.py"]},
        {"slot_id": "slot-2", "files": ["src/b.py"]},
    ]
    assert _queue_statuses(capsys, tmp_path, queue, registry) == ["skipped_overlap", "launched"]
    assert [command[-1] for command in commands] == ["slot-2"]


def test_a_plain_flow_record_in_the_host_default_is_seen_by_a_queue_run_with_only_a_lease_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    commands = _recording_queue_launcher(monkeypatch)
    host_default = tmp_path / "host-flow-leases"
    monkeypatch.setattr(watch_slots, "default_lease_dir", lambda: host_default)
    _seed_record(host_default, "src/a.py")
    queue: list[dict[str, object]] = [
        {"slot_id": "slot-1", "files": ["src/a.py"]},
        {"slot_id": "slot-2", "files": ["src/b.py"]},
    ]
    assert _queue_statuses(capsys, tmp_path, queue, None) == ["skipped_overlap", "launched"]
    assert commands == [["holon", "flow", "--lease-dir", str(host_default), "slot-2"]]


@pytest.mark.parametrize("held", ["src/pkg/", "src/pkg", "src/pkg/*.py", "src/**"])
def test_a_directory_or_glob_scoped_record_holds_back_a_queue_item_under_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], held: str
) -> None:
    _recording_queue_launcher(monkeypatch)
    registry = tmp_path / "flow-leases"
    _seed_record(registry, held)
    queue: list[dict[str, object]] = [
        {"slot_id": "slot-1", "files": ["src/pkg/a.py"]},
        {"slot_id": "slot-2", "files": ["docs/b.md"]},
    ]
    assert _queue_statuses(capsys, tmp_path, queue, registry) == ["skipped_overlap", "launched"]


@pytest.mark.parametrize("held", ["src/pkg/", "src/pkg", "src/pkg/*.py", "src/**"])
def test_a_directory_or_glob_scoped_record_holds_back_a_card_under_it(tmp_path: Path, held: str) -> None:
    _seed_record(tmp_path, held)
    seams = seams_reading_flow_registry(OrchestratorSeams(read_open_pr_files=frozenset), tmp_path)
    covered = WorkEntry(entry_id="42", pick_class="launch_ready", files=("src/pkg/a.py",))
    free = WorkEntry(entry_id="43", pick_class="launch_ready", files=("docs/b.md",))
    picked = pick_ready([covered, free], build_running_context({}, seams.read_open_pr_files()))
    assert picked.entry == free
    assert [(skipped.entry_id, skipped.reason) for skipped in picked.skipped] == [("42", "overlap_open_pr")]


def test_a_dead_directory_scoped_record_holds_back_no_queue_item(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _recording_queue_launcher(monkeypatch)
    registry = tmp_path / "flow-leases"
    _seed_record(registry, "src/", pid=_DEAD_PID)
    monkeypatch.setattr(flow_registry, "pid_alive", _alive_unless_dead)
    queue: list[dict[str, object]] = [{"slot_id": "slot-1", "files": ["src/a.py"]}]
    assert _queue_statuses(capsys, tmp_path, queue, registry) == ["launched"]


def test_a_plain_slot_table_launch_passes_the_registry_as_lease_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands = _recording_popen(monkeypatch)
    SubprocessLauncher(flow_lease_dir=tmp_path / "flow-leases").launch(_ROW, {})
    SubprocessLauncher().launch(_ROW, {})
    assert commands == [
        ["holon", "flow", "--lease-dir", str(tmp_path / "flow-leases"), "slot-1"],
        ["holon", "flow", "slot-1"],
    ]


def test_the_table_seams_swap_only_a_plain_launcher(tmp_path: Path) -> None:
    plain = seams_reading_flow_registry(None, tmp_path)
    assert type(plain.launcher) is SubprocessLauncher
    assert plain.launcher._flow_lease_dir == tmp_path
    custom = SimpleNamespace(launch=None, reap=dict)
    assert seams_reading_flow_registry(OrchestratorSeams(launcher=custom), tmp_path).launcher is custom


def test_a_live_record_joins_the_open_pull_request_files_and_blocks_the_card(tmp_path: Path) -> None:
    _seed_record(tmp_path, "src/a.py", "src/*.md")
    seams = seams_reading_flow_registry(OrchestratorSeams(read_open_pr_files=lambda: frozenset({"pr.py"})), tmp_path)
    open_files = seams.read_open_pr_files()
    assert open_files == frozenset({"pr.py", "src/a.py", "src/*.md"})
    entries = [
        WorkEntry(entry_id="42", pick_class="launch_ready", files=("src/a.py",)),
        WorkEntry(entry_id="43", pick_class="launch_ready", files=("src/notes.md",)),
    ]
    picked = pick_ready(entries, build_running_context({}, open_files))
    assert picked.entry is None
    assert [skipped.reason for skipped in picked.skipped] == ["overlap_open_pr", "overlap_open_pr"]


def test_an_unavailable_github_stays_unavailable(tmp_path: Path) -> None:
    _seed_record(tmp_path, "src/a.py")
    assert open_pr_and_recorded_files(lambda: None, FlowRegistry(tmp_path)) is None


def test_a_dead_record_on_this_host_does_not_block_and_a_foreign_one_does(tmp_path: Path) -> None:
    dead_dir, foreign_dir = tmp_path / "dead", tmp_path / "foreign"
    _seed_record(dead_dir, "src/a.py", pid=_DEAD_PID)
    _seed_record(foreign_dir, "src/a.py", pid=_DEAD_PID, host=_FOREIGN_HOST)
    dead = FlowRegistry(dead_dir, alive=_alive_unless_dead)
    foreign = FlowRegistry(foreign_dir, alive=_alive_unless_dead)
    assert open_pr_and_recorded_files(frozenset, dead) == frozenset()
    assert open_pr_and_recorded_files(frozenset, foreign) == frozenset({"src/a.py"})


def test_flow_leases_and_records_in_the_slot_lease_dir_leave_a_table_pass_launching_the_free_card(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands = _recording_popen(monkeypatch)
    lease_dir = tmp_path / "slot-leases"
    claim_flow_lease(lease_dir, FlowLeaseRequest("direct", "hosted", 8, socket.gethostname(), os.getpid()))
    _seed_record(lease_dir, "src/a.py")
    table = tmp_path / "slots.json"
    rows = [
        {"slot_id": slot_id, "agent": "a", "model": "m", "runner_class": "local", "env_var_names": []}
        for slot_id in ("slot-1", "slot-2")
    ]
    table.write_text(json.dumps(rows), encoding="utf-8")
    cards = (
        {"entry_id": "card-1", "files": ["src/a.py"], "launch_ready": True},
        {"entry_id": "card-2", "files": ["src/b.py"], "launch_ready": True},
    )
    feed = OrchestratorSeams(
        sleep=lambda _seconds: None,
        host_probe=lambda: HostReading(cpu_load=0.5, free_memory_mb=8_192.0),
        read_open_pr_files=frozenset,
        read_intent_cards=lambda: cards,
    )
    orchestrator = SlotOrchestrator(
        slot_table_path=table,
        state_dir=tmp_path / "state",
        lease_dir=lease_dir,
        grace_seconds=0.0,
        seams=seams_reading_flow_registry(feed, lease_dir),
    )
    payload = orchestrator.run_pass()
    assert [(slot["slot_id"], slot["entry_id"]) for slot in payload["slots"] if slot["state"] == "running"] == [
        ("slot-1", "card-2")
    ]
    assert commands == [["holon", "flow", "--lease-dir", str(lease_dir), "slot-1"]]
