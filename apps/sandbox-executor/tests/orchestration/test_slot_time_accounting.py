from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import cli
from sandbox_executor.orchestration.flow_exit import slot_state_path
from sandbox_executor.orchestration.slot_idle_causes import ALL_CARDS_PARKED, OVERLAP_OPEN_PR
from sandbox_executor.orchestration.slot_stage_budgets import BUDGETS_FILE, METRICS_FILE
from sandbox_executor.orchestration.stage_metrics import SlotIdleInterval, StageAttempt, StageMetricsLog
from tests.orchestration.slot_rigs import (
    LOOP_POLL_SECONDS,
    LOOP_START,
    TableModeLoop,
    idle_intervals,
    running_intervals,
)
from tests.orchestration.test_slot_orchestrator_card_moves import StubLauncher

LAUNCH_READY_CARD: dict[str, object] = {"entry_id": "42", "files": ["pkg/a.py"], "launch_ready": True}


def _slot_metrics_json(capsys: pytest.CaptureFixture[str], log_path: Path, *extra: str) -> dict[str, Any]:
    capsys.readouterr()
    args = cli.build_parser().parse_args(["slot-metrics", "--log", str(log_path), "--json", *extra])
    assert args._run(args) == 0
    return json.loads(capsys.readouterr().out)


def _slot_metrics_text(capsys: pytest.CaptureFixture[str], log_path: Path, *extra: str) -> str:
    capsys.readouterr()
    args = cli.build_parser().parse_args(["slot-metrics", "--log", str(log_path), *extra])
    assert args._run(args) == 0
    return capsys.readouterr().out


def test_a1_restart_mid_flow_reports_full_6000s_running_and_zero_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.cards.append(LAUNCH_READY_CARD)
    loop.run(2)
    loop.now += 40.0
    loop.run(1, "--once")
    loop.now += 20.0
    restarted = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    restarted.now, restarted.monotonic = loop.now, loop.monotonic
    restarted.cards.append(LAUNCH_READY_CARD)
    restarted.run(99)
    slot_state_path(tmp_path / "state", "slot-1").write_text(json.dumps({"status": "ready"}), encoding="utf-8")
    restarted.cards.clear()
    restarted.now += LOOP_POLL_SECONDS
    restarted.run(1, "--once")
    payload = _slot_metrics_json(
        capsys, tmp_path / "state" / METRICS_FILE, "--since", str(LOOP_START), "--until", str(LOOP_START + 6000.0)
    )
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is False
    assert slot["running_seconds"] == pytest.approx(6000.0)
    assert (slot["idle_seconds"], slot["no_orchestrator_seconds"], slot["missing_seconds"]) == (0.0, 0.0, 0.0)


def test_a2_sequence_of_once_passes_covers_6000s_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    launcher = StubLauncher()
    loop = TableModeLoop(tmp_path, monkeypatch, launcher)
    loop.cards.append(LAUNCH_READY_CARD)
    for _pass in range(100):
        loop.run(1, "--once")
        loop.now += LOOP_POLL_SECONDS
    slot_state_path(tmp_path / "state", "slot-1").write_text(json.dumps({"status": "ready"}), encoding="utf-8")
    loop.cards.clear()
    loop.run(1, "--once")
    payload = _slot_metrics_json(
        capsys, tmp_path / "state" / METRICS_FILE, "--since", str(LOOP_START), "--until", str(LOOP_START + 6000.0)
    )
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is False
    assert slot["running_seconds"] == pytest.approx(6000.0, abs=LOOP_POLL_SECONDS)
    assert slot["running_seconds"] + slot["idle_seconds"] == pytest.approx(6000.0)
    assert slot["missing_seconds"] == pytest.approx(0.0)


def test_a3_resumed_flow_after_halt_accounts_for_initial_and_resumed_running_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    launcher = StubLauncher()
    loop = TableModeLoop(tmp_path, monkeypatch, launcher)
    loop.cards.append(LAUNCH_READY_CARD)
    loop.run(3)
    slot_state_path(tmp_path / "state", "slot-1").write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    loop.now += LOOP_POLL_SECONDS
    loop.run(1, "--once")
    slot_state_path(tmp_path / "state", "slot-1").unlink()
    loop.now += LOOP_POLL_SECONDS
    loop.run(3)
    slot_state_path(tmp_path / "state", "slot-1").write_text(json.dumps({"status": "parked"}), encoding="utf-8")
    loop.cards.clear()
    loop.now += LOOP_POLL_SECONDS
    loop.run(2)
    payload = _slot_metrics_json(
        capsys, tmp_path / "state" / METRICS_FILE, "--since", str(LOOP_START), "--until", str(loop.now)
    )
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is False
    assert slot["missing_seconds"] == pytest.approx(0.0)
    assert slot["running_seconds"] + slot["idle_seconds"] == pytest.approx(loop.now - LOOP_START)
    assert slot["running_seconds"] == pytest.approx(420.0)
    assert slot["idle_seconds"] == pytest.approx(60.0)


def test_a4_flow_still_running_at_window_end_reports_full_running_seconds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.cards.append(LAUNCH_READY_CARD)
    loop.run(6)
    assert running_intervals(loop.state_dir)
    payload = _slot_metrics_json(
        capsys, loop.state_dir / METRICS_FILE, "--since", str(LOOP_START), "--until", str(loop.now)
    )
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is False
    assert slot["running_seconds"] == pytest.approx(300.0)
    assert slot["missing_seconds"] == pytest.approx(0.0)


def test_a5_since_and_until_cut_through_running_and_idle_intervals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.between_passes = [lambda: None, lambda: loop.cards.append(LAUNCH_READY_CARD)]
    loop.run(6)
    payload = _slot_metrics_json(
        capsys,
        loop.state_dir / METRICS_FILE,
        "--since",
        str(LOOP_START + 30.0),
        "--until",
        str(LOOP_START + 240.0),
    )
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is False
    assert slot["idle_seconds"] == pytest.approx(90.0)
    assert slot["running_seconds"] == pytest.approx(120.0)
    assert slot["missing_seconds"] == pytest.approx(0.0)


def test_a6_no_orchestrator_gap_while_flow_running_is_counted_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.cards.append(LAUNCH_READY_CARD)
    loop.run(2)
    loop.now += 1000.0
    loop.run(2)
    payload = _slot_metrics_json(
        capsys, loop.state_dir / METRICS_FILE, "--since", str(LOOP_START), "--until", str(loop.now)
    )
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is False
    assert slot["running_seconds"] == pytest.approx(120.0)
    assert slot["no_orchestrator_seconds"] == pytest.approx(1000.0)
    assert slot["idle_seconds"] == pytest.approx(0.0)
    assert slot["missing_seconds"] == pytest.approx(0.0)
    assert slot["running_seconds"] + slot["idle_seconds"] + slot["no_orchestrator_seconds"] == pytest.approx(
        loop.now - LOOP_START
    )


def test_c1_budget_parked_card_is_not_queue_empty_while_empty_queue_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.cards.append(LAUNCH_READY_CARD)
    loop.run(1, "--once")
    (loop.state_dir / BUDGETS_FILE).write_text(json.dumps([{"stage": "flow", "max_tokens": 1000}]), encoding="utf-8")
    slot_state_path(loop.state_dir, "slot-1").write_text(
        json.dumps({"status": "parked", "tokens_in": 600, "tokens_out": 600}), encoding="utf-8"
    )
    loop.now += LOOP_POLL_SECONDS
    loop.run(2)
    assert idle_intervals(loop.state_dir)[-1][3] == ALL_CARDS_PARKED
    loop.cards.clear()
    loop.now += LOOP_POLL_SECONDS
    loop.run(2)
    assert idle_intervals(loop.state_dir)[-1][3] == "queue_empty"


@pytest.mark.parametrize("reverse_order", [False, True], ids=["blocked_first", "overlap_first"])
def test_c2_blocked_and_overlapping_cards_give_same_documented_cause_in_both_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reverse_order: bool
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    blocked: dict[str, object] = {"entry_id": "41", "files": ["pkg/b.py"], "launch_ready": True, "blocked_by": ["I-9"]}
    overlapping: dict[str, object] = {"entry_id": "42", "files": ["pkg/a.py"], "launch_ready": True}
    loop.cards.extend([overlapping, blocked] if reverse_order else [blocked, overlapping])
    loop.seams["read_open_pr_files"] = lambda: frozenset({"pkg/a.py"})
    loop.run(2)
    assert idle_intervals(loop.state_dir) == [("slot-1", LOOP_START, LOOP_START + LOOP_POLL_SECONDS, OVERLAP_OPEN_PR)]


def test_e1_legacy_log_keeps_attempt_totals_and_reports_unrecorded_running_as_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log_path = tmp_path / METRICS_FILE
    log = StageMetricsLog(log_path)
    log.record(
        StageAttempt("slot-1", "card-x", "flow", "codex", "gpt-5", 0.0, 100.0, "ok", tokens_in=50, tokens_out=25)
    )
    log.record(SlotIdleInterval("slot-1", 100.0, 160.0, "queue_empty"))
    payload = _slot_metrics_json(capsys, log_path, "--since", "0.0", "--until", "160.0")
    assert payload["per_slot"]["slot-1"]["attempts"] == 1
    assert payload["per_slot"]["slot-1"]["seconds"] == pytest.approx(100.0)
    assert payload["per_agent_model"]["codex/gpt-5"]["tokens_in"] == 50
    assert payload["per_card"]["card-x"]["tokens_out"] == 25
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is True
    assert slot["idle_seconds"] == pytest.approx(60.0)
    assert slot["running_seconds"] == pytest.approx(0.0)
    assert slot["missing_seconds"] == pytest.approx(100.0)
    text = _slot_metrics_text(capsys, log_path, "--since", "0.0", "--until", "160.0")
    assert "slot time slot-1: running 0.0, idle 60.0, no_orchestrator 0.0, missing 100.0" in text
    assert "incomplete log: missing seconds 100.0, malformed lines 0" in text


@pytest.mark.parametrize(
    ("mode", "restart"),
    [("sleep", False), ("forward_step", False), ("forward_step", True)],
    ids=["host_sleep", "forward_step_3600", "forward_step_3600_restart"],
)
def test_f1_after_sleep_or_forward_step_last_wall_hour_reads_3600s_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str, restart: bool
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.cards.append(LAUNCH_READY_CARD)
    loop.run(2)
    if mode == "sleep":
        loop.now += 3600.0
    else:
        loop.step_wall_clock(3600.0)
    active = TableModeLoop(tmp_path, monkeypatch, StubLauncher()) if restart else loop
    if restart:
        active.now = loop.now + LOOP_POLL_SECONDS
        active.monotonic = loop.monotonic + LOOP_POLL_SECONDS
        active.cards.append(LAUNCH_READY_CARD)
    else:
        active.now += LOOP_POLL_SECONDS
    wall_hour_start = active.now
    active.run(61)
    payload = _slot_metrics_json(
        capsys, loop.state_dir / METRICS_FILE, "--since", str(wall_hour_start), "--until", str(active.now)
    )
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is False
    assert slot["running_seconds"] == pytest.approx(3600.0, abs=LOOP_POLL_SECONDS)
    assert slot["missing_seconds"] == pytest.approx(0.0)


def test_f2_two_hour_host_sleep_with_no_bounds_reports_full_elapsed_wall_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.run(2)
    loop.now += 7200.0
    loop.run(2)
    payload = _slot_metrics_json(capsys, loop.state_dir / METRICS_FILE)
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is False
    assert payload["slot_time"]["window_seconds"] == pytest.approx(7320.0)
    assert slot["no_orchestrator_seconds"] == pytest.approx(7200.0)
    assert slot["idle_seconds"] == pytest.approx(120.0)
    assert slot["missing_seconds"] == pytest.approx(0.0)


@pytest.mark.parametrize("restart", [False, True], ids=["single_process", "across_restart"])
def test_f3_backward_step_3600s_reports_540s_running_and_600s_until_now_matches_elapsed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], restart: bool
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.run(2)
    loop.step_wall_clock(-3600.0)
    active = TableModeLoop(tmp_path, monkeypatch, StubLauncher()) if restart else loop
    if restart:
        active.now = loop.now + LOOP_POLL_SECONDS
        active.monotonic = loop.monotonic + LOOP_POLL_SECONDS
    else:
        active.now += LOOP_POLL_SECONDS
    active.cards.append(LAUNCH_READY_CARD)
    flow_start = active.now
    active.run(10)
    payload = _slot_metrics_json(
        capsys, loop.state_dir / METRICS_FILE, "--since", str(flow_start), "--until", str(active.now)
    )
    slot = payload["slot_time"]["per_slot"]["slot-1"]
    assert payload["slot_time"]["incomplete"] is False
    assert slot["running_seconds"] == pytest.approx(540.0)
    assert slot["missing_seconds"] == pytest.approx(0.0)
    active.step_wall_clock(-600.0)
    active.now += LOOP_POLL_SECONDS
    active.run(2)
    until_now = _slot_metrics_json(capsys, loop.state_dir / METRICS_FILE, "--until", str(active.now))
    assert until_now["slot_time"]["incomplete"] is False
    assert until_now["slot_time"]["window_seconds"] == pytest.approx(780.0)


def test_f4_disabled_late_enabled_and_draining_slot_report_complete_and_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.use_slots({"slot_id": "slot-1", "enabled": True}, {"slot_id": "slot-2", "enabled": False})
    loop.cards.append(LAUNCH_READY_CARD)
    loop.run(3)
    loop.use_slots(
        {"slot_id": "slot-1", "enabled": False},
        {"slot_id": "slot-2", "enabled": True},
        {"slot_id": "slot-3", "enabled": True},
    )
    loop.now += LOOP_POLL_SECONDS
    loop.run(3)
    payload = _slot_metrics_json(
        capsys, loop.state_dir / METRICS_FILE, "--since", str(LOOP_START), "--until", str(loop.now)
    )
    assert payload["slot_time"]["incomplete"] is False
    per_slot = payload["slot_time"]["per_slot"]
    assert per_slot["slot-1"]["running_seconds"] == pytest.approx(300.0)
    assert per_slot["slot-1"]["missing_seconds"] == pytest.approx(0.0)
    assert per_slot["slot-2"]["idle_seconds"] == pytest.approx(120.0)
    assert per_slot["slot-2"]["missing_seconds"] == pytest.approx(0.0)
    assert per_slot["slot-3"]["idle_seconds"] == pytest.approx(120.0)
    assert per_slot["slot-3"]["missing_seconds"] == pytest.approx(0.0)


def test_f5_pass_with_no_flow_exit_does_not_read_metrics_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reads = {"count": 0}
    original_read_log = StageMetricsLog.read_log

    def spy_read_log(self: StageMetricsLog) -> Any:
        if self._path.name == METRICS_FILE:
            reads["count"] += 1
        return original_read_log(self)

    monkeypatch.setattr(StageMetricsLog, "read_log", spy_read_log)
    loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    loop.run(3)
    loop.cards.append(LAUNCH_READY_CARD)
    loop.now += LOOP_POLL_SECONDS
    loop.run(3)
    assert reads["count"] == 0
