from __future__ import annotations

import json
import os
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.cli.commands import watch_slots
from sandbox_executor.orchestration.flow_lease import live_flow_count, owner_text
from sandbox_executor.orchestration.slot_keeper import SlotQueueItem, claim_card_lease
from tests.orchestration.test_watch_slots_table_mode import _run_cli

FOREIGN_HOST = "another-host.example"


def _seed_flow_lease(lease_dir: Path, slot_id: str, *, pid: int | None = None, host: str | None = None) -> None:
    owner = owner_text(pid or os.getpid(), "hosted", host or socket.gethostname())
    assert claim_card_lease(lease_dir, SlotQueueItem(slot_id), owner) is not None


def _seed_queue_lease(lease_dir: Path, slot_id: str) -> None:
    assert claim_card_lease(lease_dir, SlotQueueItem(slot_id), "slot-keeper") is not None


def _recording_registry(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    seen: list[Path] = []

    def record(lease_dir: Path, **_kwargs: object) -> int:
        seen.append(Path(lease_dir))
        return 0

    monkeypatch.setattr(watch_slots, "live_flow_count", record)
    return seen


def _recording_launcher(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    launched: list[str] = []

    def launch(command: list[str], check: bool) -> SimpleNamespace:
        launched.append(command[-1])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(watch_slots, "subprocess", SimpleNamespace(run=launch))
    return launched


def _statuses(capsys: pytest.CaptureFixture[str]) -> list[str]:
    return [outcome["status"] for outcome in json.loads(capsys.readouterr().out)]


def _run_queue_once(tmp_path: Path, cap: int, *extra: str) -> None:
    queue_path = tmp_path / "queue.json"
    queue_path.write_text(json.dumps([{"slot_id": "slot-1", "files": []}]), encoding="utf-8")
    argv = ["watch-slots", "--queue", str(queue_path), "--cap", str(cap), *extra, "--once", "--json"]
    assert _run_cli(argv) == 0


def test_live_flow_count_counts_only_flow_owned_leases(tmp_path: Path) -> None:
    _seed_flow_lease(tmp_path, "flow-demo")
    _seed_queue_lease(tmp_path, "slot-1")
    assert live_flow_count(tmp_path, host=socket.gethostname()) == 1


def test_live_flow_count_skips_a_dead_pid_on_this_host(tmp_path: Path) -> None:
    _seed_flow_lease(tmp_path, "flow-demo", host="this-host")
    assert live_flow_count(tmp_path, host="this-host", alive=lambda _pid: False) == 0


def test_live_flow_count_keeps_a_lease_of_another_host_whatever_alive_says(tmp_path: Path) -> None:
    _seed_flow_lease(tmp_path, "flow-demo", host=FOREIGN_HOST)
    assert live_flow_count(tmp_path, host="this-host", alive=lambda _pid: False) == 1


def test_watch_slots_keeps_the_host_registry_when_only_a_queue_lease_dir_is_given(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen = _recording_registry(monkeypatch)
    _recording_launcher(monkeypatch)
    registry = tmp_path / "flow-leases"
    monkeypatch.setattr(watch_slots, "default_lease_dir", lambda: registry)
    _run_queue_once(tmp_path, 3, "--lease-dir", str(tmp_path / "leases"))
    assert seen == [registry]


def test_watch_slots_defaults_the_registry_to_the_host_flow_registry_without_a_lease_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen = _recording_registry(monkeypatch)
    _recording_launcher(monkeypatch)
    registry = tmp_path / "flow-leases"
    monkeypatch.setattr(watch_slots, "default_lease_dir", lambda: registry)
    _run_queue_once(tmp_path, 3)
    assert seen == [registry]


def test_flow_leases_from_direct_launches_fill_the_cap_so_no_slot_launches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    launched = _recording_launcher(monkeypatch)
    registry = tmp_path / "flow-leases"
    for index in range(3):
        _seed_flow_lease(registry, f"flow-direct-{index}")
    args = ("--lease-dir", str(tmp_path / "leases"), "--flow-lease-dir", str(registry))
    _run_queue_once(tmp_path, 3, *args)
    assert _statuses(capsys) == ["skipped_cap"]
    assert launched == []


def test_flow_registry_below_the_cap_still_launches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    launched = _recording_launcher(monkeypatch)
    registry = tmp_path / "flow-leases"
    for index in range(2):
        _seed_flow_lease(registry, f"flow-direct-{index}")
    args = ("--lease-dir", str(tmp_path / "leases"), "--flow-lease-dir", str(registry))
    _run_queue_once(tmp_path, 3, *args)
    assert _statuses(capsys) == ["launched"]
    assert launched == ["slot-1"]


def test_the_queue_side_count_still_applies_when_it_is_larger(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    launched = _recording_launcher(monkeypatch)
    lease_dir = tmp_path / "leases"
    registry = tmp_path / "flow-leases"
    _seed_queue_lease(lease_dir, "slot-a")
    _seed_queue_lease(lease_dir, "slot-b")
    _seed_flow_lease(registry, "flow-direct-0")
    args = ("--lease-dir", str(lease_dir), "--flow-lease-dir", str(registry))
    _run_queue_once(tmp_path, 2, *args)
    assert _statuses(capsys) == ["skipped_cap"]
    assert launched == []
