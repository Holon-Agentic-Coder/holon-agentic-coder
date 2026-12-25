from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.orchestration.launch_ledger import LaunchLedger
from sandbox_executor.orchestration.slot_idle_causes import AWAITING_NEXT_PASS, IDLE_CAUSES, UNKNOWN_CAUSE
from sandbox_executor.orchestration.slot_idle_time import (
    ALLOWED_GAP_POLL_INTERVALS,
    OBSERVATION_FILE,
    SlotIdleTime,
    SlotPass,
    record_slot_pass,
)
from sandbox_executor.orchestration.slot_stage_budgets import METRICS_FILE
from sandbox_executor.orchestration.stage_metrics import StageMetricsLog
from sandbox_executor.orchestration.work_queue import WorkEntry
from tests.orchestration.slot_rigs import (
    LEDGER_FILE,
    LOOP_POLL_SECONDS,
    LOOP_START,
    SLOT_A,
    TableModeLoop,
    idle_intervals,
    orchestrator_gaps,
)
from tests.orchestration.test_slot_orchestrator_card_moves import StubLauncher

POLL_SECONDS = 30.0
ALLOWED_GAP_SECONDS = ALLOWED_GAP_POLL_INTERVALS * POLL_SECONDS
SLOT_B = replace(SLOT_A, slot_id="slot-b")
CARD = WorkEntry(entry_id="7", pick_class="ready")
OTHER_CARD = WorkEntry(entry_id="8", pick_class="ready")
QUEUE_EMPTY = {"slot-a": "queue_empty"}
RUNNING_CARD = {"slot-a": CARD}
SECOND_PASS = LOOP_START + LOOP_POLL_SECONDS
LAUNCH_READY_CARD: dict[str, object] = {"entry_id": "42", "files": ["pkg/a.py"], "launch_ready": True}


def observed_pass(state_dir: Path, now: float, **pass_fields: Any) -> None:
    fields: dict[str, Any] = {"rows": (SLOT_A,), "running": {}, "idle": {}, "skipped": (), "launched": {}}
    fields.update(pass_fields)
    pass_ended_at = fields.pop("pass_ended_at", now)
    # why: a new recorder per pass means every sequence of passes here also crosses a restart
    idle_time = SlotIdleTime(state_dir, POLL_SECONDS, lambda: pass_ended_at)
    record_slot_pass(LaunchLedger(state_dir / LEDGER_FILE), idle_time, SlotPass(**fields), now)


def test_the_first_pass_writes_the_observation_and_no_row(tmp_path: Path) -> None:
    observed_pass(tmp_path, 100.0, idle=QUEUE_EMPTY)
    assert (tmp_path / OBSERVATION_FILE).is_file()
    assert StageMetricsLog(tmp_path / METRICS_FILE).rows() == []


def test_an_idle_interval_takes_the_cause_of_the_pass_that_opened_it(tmp_path: Path) -> None:
    observed_pass(tmp_path, 100.0, idle=QUEUE_EMPTY)
    observed_pass(tmp_path, 130.0, idle={"slot-a": "all_cards_parked"})
    observed_pass(tmp_path, 160.0, idle=QUEUE_EMPTY)
    assert idle_intervals(tmp_path) == [
        ("slot-a", 100.0, 130.0, "queue_empty"),
        ("slot-a", 130.0, 160.0, "all_cards_parked"),
    ]
    assert [row["idle_seconds"] for row in StageMetricsLog(tmp_path / METRICS_FILE).rows()] == [30.0, 30.0]
    assert orchestrator_gaps(tmp_path) == []


def test_a_launch_closes_the_idle_interval_and_a_running_slot_writes_no_row(tmp_path: Path) -> None:
    observed_pass(tmp_path, 100.0, idle=QUEUE_EMPTY)
    observed_pass(tmp_path, 130.0, running=RUNNING_CARD, launched={"slot-a": "7"})
    observed_pass(tmp_path, 160.0, running=RUNNING_CARD)
    observed_pass(tmp_path, 190.0, running=RUNNING_CARD)
    assert idle_intervals(tmp_path) == [("slot-a", 100.0, 130.0, "queue_empty")]


@pytest.mark.parametrize(
    "settling_pass",
    [{"idle": QUEUE_EMPTY}, {}, {"running": {"slot-a": OTHER_CARD}, "launched": {"slot-a": "8"}}],
    ids=["found idle", "found free without a cause", "refilled in the same pass"],
)
def test_the_interval_in_which_a_flow_exits_counts_as_awaiting_the_next_pass(
    tmp_path: Path, settling_pass: dict[str, Any]
) -> None:
    observed_pass(tmp_path, 100.0, running=RUNNING_CARD)
    observed_pass(tmp_path, 130.0, **settling_pass)
    assert idle_intervals(tmp_path) == [("slot-a", 100.0, 130.0, AWAITING_NEXT_PASS)]


def test_a_pause_of_exactly_the_allowed_gap_still_counts_as_slot_idle(tmp_path: Path) -> None:
    observed_pass(tmp_path, 100.0, idle=QUEUE_EMPTY, pass_ended_at=105.0)
    observed_pass(tmp_path, 105.0 + ALLOWED_GAP_SECONDS, idle=QUEUE_EMPTY)
    assert idle_intervals(tmp_path) == [("slot-a", 100.0, 105.0 + ALLOWED_GAP_SECONDS, "queue_empty")]
    assert orchestrator_gaps(tmp_path) == []


def test_a_longer_pause_is_one_gap_row_and_the_idle_row_ends_where_the_last_pass_ended(tmp_path: Path) -> None:
    observed_pass(
        tmp_path, 100.0, rows=(SLOT_A, SLOT_B), idle=QUEUE_EMPTY, running={"slot-b": CARD}, pass_ended_at=105.0
    )
    resumed_at = 106.0 + ALLOWED_GAP_SECONDS
    observed_pass(tmp_path, resumed_at, rows=(SLOT_A, SLOT_B), idle={"slot-a": "queue_empty", "slot-b": "queue_empty"})
    observed_pass(tmp_path, resumed_at + POLL_SECONDS, rows=(SLOT_A, SLOT_B), idle=QUEUE_EMPTY)
    assert orchestrator_gaps(tmp_path) == [(105.0, resumed_at)]
    assert idle_intervals(tmp_path) == [
        ("slot-a", 100.0, 105.0, "queue_empty"),
        ("slot-a", resumed_at, resumed_at + POLL_SECONDS, "queue_empty"),
        ("slot-b", resumed_at, resumed_at + POLL_SECONDS, "queue_empty"),
    ]


def test_a_pass_on_an_unchanged_clock_writes_no_row(tmp_path: Path) -> None:
    observed_pass(tmp_path, 100.0, idle=QUEUE_EMPTY)
    observed_pass(tmp_path, 100.0, idle=QUEUE_EMPTY)
    assert StageMetricsLog(tmp_path / METRICS_FILE).rows() == []


def test_a_disabled_slot_and_a_slot_new_to_the_table_get_no_row(tmp_path: Path) -> None:
    disabled = replace(SLOT_B, enabled=False)
    both_idle = {"slot-a": "queue_empty", "slot-b": "queue_empty"}
    observed_pass(tmp_path, 100.0, rows=(SLOT_A, disabled), idle=both_idle)
    observed_pass(tmp_path, 130.0, rows=(SLOT_A, SLOT_B), idle=both_idle)
    observed_pass(tmp_path, 160.0, rows=(SLOT_A, disabled), idle=both_idle)
    assert idle_intervals(tmp_path) == [
        ("slot-a", 100.0, 130.0, "queue_empty"),
        ("slot-a", 130.0, 160.0, "queue_empty"),
    ]


def test_an_unreadable_observation_starts_a_new_measurement(tmp_path: Path) -> None:
    observed_pass(tmp_path, 100.0, idle=QUEUE_EMPTY)
    (tmp_path / OBSERVATION_FILE).write_text('{"pass_time": "soon"', encoding="utf-8")
    observed_pass(tmp_path, 130.0, idle=QUEUE_EMPTY)
    (tmp_path / OBSERVATION_FILE).write_text(
        '{"pass_time": 130.0, "pass_ended_at": 130.0, "idle": []}', encoding="utf-8"
    )
    observed_pass(tmp_path, 160.0, idle=QUEUE_EMPTY)
    observed_pass(tmp_path, 190.0, idle=QUEUE_EMPTY)
    assert idle_intervals(tmp_path) == [("slot-a", 160.0, 190.0, "queue_empty")]


def test_a_cause_off_the_documented_list_is_stored_and_read_as_the_unknown_cause(tmp_path: Path) -> None:
    observed_pass(tmp_path, 100.0, idle={"slot-a": "a_cause_added_later"})
    stored = (tmp_path / OBSERVATION_FILE).read_text(encoding="utf-8")
    (tmp_path / OBSERVATION_FILE).write_text(stored.replace(UNKNOWN_CAUSE, "edited by hand"), encoding="utf-8")
    observed_pass(tmp_path, 130.0, idle=QUEUE_EMPTY)
    assert UNKNOWN_CAUSE in stored
    assert idle_intervals(tmp_path) == [("slot-a", 100.0, 130.0, UNKNOWN_CAUSE)]


def test_the_ledger_rows_of_a_pass_are_the_same_with_and_without_the_recorder(tmp_path: Path) -> None:
    slot_pass = SlotPass((SLOT_A, SLOT_B), {"slot-b": CARD}, QUEUE_EMPTY, (), {})
    measured = LaunchLedger(tmp_path / "measured" / LEDGER_FILE)
    unmeasured = LaunchLedger(tmp_path / "unmeasured" / LEDGER_FILE)
    record_slot_pass(measured, SlotIdleTime(tmp_path / "measured", POLL_SECONDS, lambda: 100.0), slot_pass, 100.0)
    record_slot_pass(unmeasured, None, slot_pass, 100.0)
    assert measured.rows() == unmeasured.rows()
    assert unmeasured.rows() == [
        {"kind": "idle", "slot_id": "slot-a", "cause": "queue_empty", "timestamp": 100.0},
        {"kind": "busy", "slot_id": "slot-b", "entry_id": "7", "timestamp": 100.0},
    ]
    assert not (tmp_path / "unmeasured" / OBSERVATION_FILE).exists()


@pytest.fixture
def loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TableModeLoop]:
    table_loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    yield table_loop
    assert {cause for *_interval, cause in idle_intervals(table_loop.state_dir)} <= set(IDLE_CAUSES)


def test_two_passes_over_an_empty_queue_write_one_idle_row_per_enabled_slot(loop: TableModeLoop) -> None:
    loop.use_slots({"slot_id": "slot-1"}, {"slot_id": "slot-2"}, {"slot_id": "slot-3", "enabled": False})
    loop.run(2)
    assert idle_intervals(loop.state_dir) == [
        ("slot-1", LOOP_START, SECOND_PASS, "queue_empty"),
        ("slot-2", LOOP_START, SECOND_PASS, "queue_empty"),
    ]
    assert orchestrator_gaps(loop.state_dir) == []


def test_idle_seconds_plus_flow_running_seconds_equal_the_window_within_one_poll_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launcher = StubLauncher()
    loop = TableModeLoop(tmp_path, monkeypatch, launcher)
    launched_at, settled_at = SECOND_PASS, LOOP_START + 3 * LOOP_POLL_SECONDS
    # why: the fake flow keeps no clock, so the test names the moment it ended, 20 seconds before the settling pass
    flow_ended_at = settled_at - 20.0

    def flow_ends() -> None:
        loop.cards.clear()
        launcher.exit_codes["slot-1"] = 0

    loop.between_passes = [lambda: loop.cards.append(LAUNCH_READY_CARD), lambda: None, flow_ends]
    loop.run(6)
    intervals = idle_intervals(loop.state_dir)
    assert intervals == [
        ("slot-1", LOOP_START, launched_at, "queue_empty"),
        ("slot-1", settled_at - LOOP_POLL_SECONDS, settled_at, AWAITING_NEXT_PASS),
        ("slot-1", settled_at, settled_at + LOOP_POLL_SECONDS, "queue_empty"),
        ("slot-1", settled_at + LOOP_POLL_SECONDS, loop.now, "queue_empty"),
    ]
    idle_seconds = sum(ended_at - started_at for _slot_id, started_at, ended_at, _cause in intervals)
    accounted_seconds = idle_seconds + (flow_ended_at - launched_at)
    assert 0.0 <= accounted_seconds - (loop.now - LOOP_START) <= LOOP_POLL_SECONDS


def test_a_status_run_writes_no_observation_and_no_row(loop: TableModeLoop) -> None:
    observation = loop.state_dir / OBSERVATION_FILE
    loop.run(1, "--status")
    assert not observation.exists()
    loop.run(1, "--once")
    stored = observation.read_text(encoding="utf-8")
    loop.now += LOOP_POLL_SECONDS
    loop.run(1, "--status")
    assert observation.read_text(encoding="utf-8") == stored
    assert idle_intervals(loop.state_dir) == []
