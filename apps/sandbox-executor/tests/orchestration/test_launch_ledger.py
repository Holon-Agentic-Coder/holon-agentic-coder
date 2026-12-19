from __future__ import annotations

import json
from pathlib import Path

from sandbox_executor.orchestration.launch_ledger import CardMoveRecord, LaunchLedger, LaunchRecord

SECRET_VALUE = "ghp_super_secret_value"


def _launch(slot_id: str, entry_id: str, outcome: str, timestamp: float, **overrides: object) -> LaunchRecord:
    return LaunchRecord(
        slot_id=slot_id,
        entry_id=entry_id,
        entry_class="launch_ready",
        outcome=outcome,
        timestamp=timestamp,
        **overrides,
    )


def test_ledger_rows_append_in_order_with_one_row_per_pick(tmp_path: Path) -> None:
    ledger = LaunchLedger(tmp_path / "launches.jsonl")
    ledger.record_launch(_launch("slot-1", "e1", "launched", 10.0))
    ledger.record_launch(_launch("slot-2", "e2", "failed", 11.0))
    rows = ledger.rows()
    assert [row["kind"] for row in rows] == ["launch", "launch"]
    assert [row["entry_id"] for row in rows] == ["e1", "e2"]
    assert [row["outcome"] for row in rows] == ["launched", "failed"]


def test_idle_rows_carry_their_cause(tmp_path: Path) -> None:
    ledger = LaunchLedger(tmp_path / "launches.jsonl")
    ledger.record_idle(slot_id="slot-1", cause="cap_full", timestamp=12.0)
    ledger.record_idle(slot_id="slot-2", cause="queue_empty", timestamp=13.0)
    assert [(row["slot_id"], row["cause"]) for row in ledger.rows()] == [
        ("slot-1", "cap_full"),
        ("slot-2", "queue_empty"),
    ]


def test_restart_reader_reports_already_launched_and_still_alive(tmp_path: Path) -> None:
    ledger = LaunchLedger(tmp_path / "launches.jsonl")
    ledger.record_launch(_launch("slot-1", "e1", "launched", 1.0))
    assert ledger.launched_entry_ids() == {"e1"}
    assert not ledger.entry_needs_relaunch("e1", still_alive=True)
    assert ledger.entry_needs_relaunch("e1", still_alive=False)
    assert ledger.entry_needs_relaunch("never-seen", still_alive=True)


def test_failed_launches_do_not_block_a_relaunch(tmp_path: Path) -> None:
    ledger = LaunchLedger(tmp_path / "launches.jsonl")
    ledger.record_launch(_launch("slot-1", "e1", "failed", 1.0))
    assert ledger.entry_needs_relaunch("e1", still_alive=True)


def test_env_var_values_never_reach_a_ledger_row(tmp_path: Path) -> None:
    ledger = LaunchLedger(tmp_path / "launches.jsonl")
    ledger.record_launch(_launch("slot-1", "e1", "launched", 1.0, env_var_names=("RUNNER_TOKEN",)))
    ledger.record_idle(slot_id="slot-1", cause="cap_full", timestamp=2.0)
    ledger.record_park_notification(slot_id="slot-1", entry_id="e1", timestamp=3.0)
    text = (tmp_path / "launches.jsonl").read_text(encoding="utf-8")
    assert SECRET_VALUE not in text
    assert "RUNNER_TOKEN" in text
    assert ledger.rows()[0]["env_var_names"] == ["RUNNER_TOKEN"]


def test_park_notifications_are_recorded_for_notify_once(tmp_path: Path) -> None:
    ledger = LaunchLedger(tmp_path / "launches.jsonl")
    assert ledger.park_notified_slot_ids() == set()
    ledger.record_park_notification(slot_id="slot-1", entry_id="e1", timestamp=5.0)
    assert ledger.park_notified_slot_ids() == {"slot-1"}


def test_absent_ledger_reads_as_empty(tmp_path: Path) -> None:
    assert LaunchLedger(tmp_path / "absent.jsonl").rows() == []


def test_ledger_is_append_only_across_restarts(tmp_path: Path) -> None:
    path = tmp_path / "launches.jsonl"
    LaunchLedger(path).record_idle(slot_id="slot-1", cause="cap_full", timestamp=1.0)
    restarted = LaunchLedger(path)
    restarted.record_launch(_launch("slot-1", "e9", "launched", 2.0))
    assert [row["kind"] for row in restarted.rows()] == ["idle", "launch"]
    assert json.loads(path.read_text(encoding="utf-8").splitlines()[0])["cause"] == "cap_full"


def test_card_move_rows_filter_by_kind_without_disturbing_other_readers(tmp_path: Path) -> None:
    ledger = LaunchLedger(tmp_path / "launches.jsonl")
    ledger.record_launch(_launch("slot-1", "e1", "launched", 1.0))
    ledger.record_idle(slot_id="slot-1", cause="cap_full", timestamp=2.0)
    ledger.record_park_notification(slot_id="slot-1", entry_id="e1", timestamp=3.0)
    ledger.record_card_move(
        CardMoveRecord(slot_id="slot-2", card_id="c1", column="In progress", moved=True, cause=None, timestamp=4.0)
    )
    ledger.record_card_move(
        CardMoveRecord(
            slot_id="slot-3", card_id="c2", column="Ready", moved=False, cause="github_backoff", timestamp=5.0
        )
    )
    rows = ledger.card_move_rows()
    assert [(row["card_id"], row["column"], row["moved"]) for row in rows] == [
        ("c1", "In progress", True),
        ("c2", "Ready", False),
    ]
    assert [row["kind"] for row in rows] == ["card_move", "card_move"]
    assert ledger.launched_entry_ids() == {"e1"}
    assert ledger.park_notified_slot_ids() == {"slot-1"}
