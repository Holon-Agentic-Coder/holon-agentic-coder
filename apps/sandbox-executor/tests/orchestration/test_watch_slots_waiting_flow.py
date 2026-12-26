from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from sandbox_executor.base_ci_wait_record import WaitingFlow, WaitingRecord
from sandbox_executor.cli import build_parser
from sandbox_executor.orchestration.slot_gate import close_slots
from sandbox_executor.orchestration.slot_orchestrator import OrchestratorSeams, SlotOrchestrator
from tests.orchestration.test_watch_slots_status import _WatchedTable

REASON = "base main a1b2c3d is failed: unit (run 519)"
SINCE = "2026-12-26T13:15:07Z"
PLAIN_ROW = {"slot_id": "slot-1", "state": "running", "entry_id": "31", "runner_class": "local"}
WAITING_ROW = {**PLAIN_ROW, "state": "waiting", "reason": REASON, "waiting_since": SINCE}


@pytest.fixture
def table(tmp_path: Path) -> _WatchedTable:
    watched = _WatchedTable(tmp_path)
    watched.flow_state_dir = watched.state_dir
    watched.has_slots("slot-1")
    return watched


def _flow_waits(table: _WatchedTable, pid: int) -> None:
    state_file = table.has_launched("slot-1", "31")
    WaitingRecord(state_file).write(WaitingFlow(REASON, SINCE, pid))


def _status(table: _WatchedTable, capsys: pytest.CaptureFixture[str], *options: str) -> str:
    args = build_parser().parse_args(
        ["watch-slots", "--slot-table", str(table.work / "slots.json"), "--status", *options]
    )
    assert args._run(args) == 0
    return capsys.readouterr().out


def test_status_shows_a_flow_that_waits_for_its_base_as_waiting_with_reason_and_start(
    table: _WatchedTable, capsys: pytest.CaptureFixture[str]
) -> None:
    _flow_waits(table, os.getpid())
    payload = json.loads(_status(table, capsys, "--json"))
    assert payload["slots"] == [WAITING_ROW]
    assert payload["all_idle"] is False
    assert _status(table, capsys).splitlines() == [f"slot-1: waiting (31) since {SINCE}: {REASON}"]


def test_a_pass_shows_the_waiting_flow_too_and_keeps_its_slot_taken(table: _WatchedTable) -> None:
    _flow_waits(table, os.getpid())
    orchestrator = SlotOrchestrator(
        slot_table_path=table.work / "slots.json",
        state_dir=table.state_dir,
        lease_dir=table.lease_dir,
        seams=OrchestratorSeams(),
    )
    assert orchestrator.run_pass()["slots"] == [WAITING_ROW]


def test_a_record_left_by_a_process_that_is_gone_shows_the_flow_as_running(
    table: _WatchedTable, capsys: pytest.CaptureFixture[str]
) -> None:
    ended = subprocess.Popen([sys.executable, "-c", ""])
    ended.wait()
    _flow_waits(table, ended.pid)
    assert json.loads(_status(table, capsys, "--json"))["slots"] == [PLAIN_ROW]


def test_an_unreadable_record_shows_the_flow_as_running(
    table: _WatchedTable, capsys: pytest.CaptureFixture[str]
) -> None:
    WaitingRecord(table.has_launched("slot-1", "31")).path.write_text("{half", encoding="utf-8")
    assert json.loads(_status(table, capsys, "--json"))["slots"] == [PLAIN_ROW]


def test_a_closed_slot_whose_flow_waits_still_shows_as_draining(
    table: _WatchedTable, capsys: pytest.CaptureFixture[str]
) -> None:
    _flow_waits(table, os.getpid())
    close_slots(table.state_dir, ["slot-1"])
    assert json.loads(_status(table, capsys, "--json"))["slots"] == [{**PLAIN_ROW, "state": "draining"}]
