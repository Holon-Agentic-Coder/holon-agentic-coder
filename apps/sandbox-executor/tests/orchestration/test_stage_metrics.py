from __future__ import annotations

from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.stage_metrics import (
    ALLOWED_GAP_FIELD,
    CLEAN_EXIT_CLASSES,
    NOT_MEASURED,
    SLOT_DISABLED_ROW,
    SLOT_DISABLED_SCHEMA,
    SLOT_MISSING_ROW,
    SLOT_MISSING_SCHEMA,
    SLOT_RUNNING_ROW,
    SLOT_RUNNING_SCHEMA,
    STAGE_ATTEMPT_ROW,
    STAGE_ATTEMPT_SCHEMA,
    TOKEN_DELTA_FIELD,
    OrchestratorGap,
    SlotDisabledInterval,
    SlotIdleInterval,
    SlotMissingInterval,
    SlotRunningInterval,
    StageAttempt,
    StageMetricsLog,
    card_totals,
)

PINNED_FIELDS = [
    "kind",
    "slot_id",
    "card_id",
    "stage",
    "agent",
    "model",
    "started_at",
    "ended_at",
    "exit_class",
    "tokens_in",
    "tokens_out",
    "cached_tokens",
    "tool_calls",
    "tool_failures",
    "working_seconds",
    "ci_wait_seconds",
    "human_wait_seconds",
    "idle_seconds",
    "idle_cause",
]


def _attempt(**overrides: Any) -> StageAttempt:
    fields: dict[str, Any] = {
        "slot_id": "slot-1",
        "card_id": "card-x",
        "stage": "launch",
        "agent": "codex",
        "model": "gpt-5",
        "started_at": 100.0,
        "ended_at": 105.0,
        "exit_class": "ok",
        "working_seconds": None,
        "ci_wait_seconds": None,
        "human_wait_seconds": None,
        "idle_seconds": None,
        "idle_cause": None,
    }
    fields.update(overrides)
    return StageAttempt(**fields)


def test_a_row_carries_exactly_the_documented_fields() -> None:
    row = _attempt().to_row()
    assert sorted(row.keys()) == sorted(PINNED_FIELDS)
    assert row["kind"] == STAGE_ATTEMPT_ROW


def test_an_unreported_wall_time_split_is_recorded_as_not_measured_never_zero() -> None:
    row = _attempt().to_row()
    for field in ("working_seconds", "ci_wait_seconds", "human_wait_seconds", "idle_seconds", "idle_cause"):
        assert row[field] == NOT_MEASURED
        assert row[field] != 0


def test_a_reported_wall_time_split_is_kept_exactly_including_a_reported_zero() -> None:
    row = _attempt(
        working_seconds=0.0,
        ci_wait_seconds=0.0,
        human_wait_seconds=0.0,
        idle_seconds=0.0,
        idle_cause="waiting for review",
    ).to_row()
    assert row["working_seconds"] == 0.0
    assert row["ci_wait_seconds"] == 0.0
    assert row["human_wait_seconds"] == 0.0
    assert row["idle_seconds"] == 0.0
    assert row["idle_cause"] == "waiting for review"


def test_the_row_schema_lists_exactly_the_row_fields_in_insertion_order() -> None:
    assert list(STAGE_ATTEMPT_SCHEMA.keys()) == list(_attempt(token_delta=True).to_row().keys())


def test_an_attempt_row_omits_only_the_optional_token_delta_field() -> None:
    assert set(STAGE_ATTEMPT_SCHEMA) - set(_attempt().to_row()) == {TOKEN_DELTA_FIELD}


def test_clean_exit_classes_cover_ok_and_finished_flows_but_not_halted_or_parked() -> None:
    assert frozenset({"ok", "ready", "awaiting_independent_check"}) == CLEAN_EXIT_CLASSES
    assert "halted" not in CLEAN_EXIT_CLASSES
    assert "parked" not in CLEAN_EXIT_CLASSES


def test_a_recorded_log_reads_back_with_the_documented_field_names(tmp_path: Path) -> None:
    log_path = tmp_path / "stages.jsonl"
    StageMetricsLog(log_path).record(_attempt(working_seconds=1.5, idle_cause="waiting for a human"))
    rows = StageMetricsLog(log_path).rows()
    assert rows
    field_names: set[str] = set()
    for row in rows:
        field_names.update(row.keys())
    assert field_names == set(STAGE_ATTEMPT_SCHEMA.keys()) - {TOKEN_DELTA_FIELD}


def test_a_counter_the_runner_did_not_report_is_recorded_as_not_measured_never_zero() -> None:
    row = _attempt().to_row()
    for field in ("tokens_in", "tokens_out", "cached_tokens", "tool_calls", "tool_failures"):
        assert row[field] == NOT_MEASURED
        assert row[field] != 0


def test_a_reported_zero_is_kept_as_zero() -> None:
    row = _attempt(tokens_in=0, tokens_out=0, cached_tokens=0, tool_calls=0, tool_failures=0).to_row()
    assert row["tokens_in"] == 0
    assert row["tokens_out"] == 0
    assert row["cached_tokens"] == 0
    assert row["tool_calls"] == 0
    assert row["tool_failures"] == 0


def test_rows_are_appended_in_order_and_survive_a_new_log_object(tmp_path: Path) -> None:
    log = StageMetricsLog(tmp_path / "stages.jsonl")
    log.record(_attempt(slot_id="slot-1", stage="launch", started_at=1.0, ended_at=2.0))
    log.record(_attempt(slot_id="slot-2", stage="resume", started_at=3.0, ended_at=4.0))
    log.record(_attempt(slot_id="slot-1", stage="recut", started_at=5.0, ended_at=6.0))
    reopened = StageMetricsLog(tmp_path / "stages.jsonl")
    rows = reopened.rows()
    assert [row["stage"] for row in rows] == ["launch", "resume", "recut"]


def test_malformed_and_missing_files_read_as_no_rows(tmp_path: Path) -> None:
    path = tmp_path / "stages.jsonl"
    path.write_text("\nnot json\n[1, 2]\n42\n", encoding="utf-8")
    assert StageMetricsLog(path).rows() == []
    assert StageMetricsLog(tmp_path / "absent.jsonl").rows() == []


def test_card_totals_sum_every_attempt_of_one_card_across_slots_and_agents() -> None:
    rows = [
        _attempt(
            slot_id="slot-1",
            agent="codex",
            stage="launch",
            started_at=0.0,
            ended_at=10.0,
            tokens_in=100,
            tokens_out=50,
            cached_tokens=10,
            tool_calls=4,
            tool_failures=1,
        ).to_row(),
        _attempt(
            slot_id="slot-2",
            agent="claude",
            stage="resume",
            started_at=20.0,
            ended_at=25.0,
            tokens_in=200,
            tokens_out=75,
            cached_tokens=5,
            tool_calls=2,
            tool_failures=0,
        ).to_row(),
        _attempt(
            slot_id="slot-1",
            agent="codex",
            stage="recut",
            started_at=30.0,
            ended_at=32.0,
            tokens_in=25,
            tokens_out=25,
            cached_tokens=0,
            tool_calls=1,
            tool_failures=0,
        ).to_row(),
    ]
    totals = card_totals(rows, "card-x")
    assert totals == {
        "attempts": 3,
        "seconds": 17.0,
        "tokens_in": 325,
        "tokens_out": 150,
        "cached_tokens": 15,
        "tool_calls": 7,
        "tool_failures": 1,
        "unmeasured_attempts": 0,
    }


def test_card_totals_ignore_other_cards_and_other_row_kinds() -> None:
    rows = [
        _attempt(tokens_in=10, tokens_out=5).to_row(),
        {**_attempt(card_id="card-y", tokens_in=999, tokens_out=999).to_row()},
        {"kind": "launch", "slot_id": "slot-1", "entry_id": "e1"},
    ]
    totals = card_totals(rows, "card-x")
    assert totals["attempts"] == 1
    assert totals["tokens_in"] == 10
    assert totals["tokens_out"] == 5
    assert totals["seconds"] == 5.0


def test_card_totals_count_unmeasured_attempts_and_leave_their_tokens_out_of_the_sum() -> None:
    rows = [
        _attempt(stage="launch", started_at=0.0, ended_at=3.0, tokens_in=80, tokens_out=40).to_row(),
        {**_attempt(stage="resume", started_at=4.0, ended_at=9.0, tokens_out=30).to_row(), "tokens_in": NOT_MEASURED},
    ]
    totals = card_totals(rows, "card-x")
    assert totals["tokens_in"] == 80
    assert totals["tokens_out"] == 70
    assert totals["unmeasured_attempts"] == 1
    assert totals["seconds"] == 8.0


def test_rows_skip_lines_with_invalid_utf8_and_keep_valid_ones(tmp_path: Path) -> None:
    path = tmp_path / "stages.jsonl"
    path.write_bytes(b'{"kind": "stage_attempt", "card_id": "card-x"}\n\xff\xfe broken utf8\n')
    rows = StageMetricsLog(path).rows()
    assert [row["card_id"] for row in rows] == ["card-x"]
    totals = card_totals(rows, "card-x")
    assert totals["attempts"] == 1


def test_card_totals_skip_rows_without_usable_timestamps_in_the_seconds_sum() -> None:
    rows = [
        _attempt(started_at=0.0, ended_at=10.0).to_row(),
        {"kind": STAGE_ATTEMPT_ROW, "card_id": "card-x", "tokens_in": 5},
        {"kind": STAGE_ATTEMPT_ROW, "card_id": "card-x", "started_at": "oops", "ended_at": 3.0},
    ]
    totals = card_totals(rows, "card-x")
    assert totals["attempts"] == 3
    assert totals["seconds"] == 10.0
    assert totals["tokens_in"] == 5


def test_an_empty_log_gives_zero_totals() -> None:
    totals = card_totals([], "card-x")
    assert totals == {
        "attempts": 0,
        "seconds": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "cached_tokens": 0,
        "tool_calls": 0,
        "tool_failures": 0,
        "unmeasured_attempts": 0,
    }


def test_running_and_missing_intervals_match_their_schemas() -> None:
    running = SlotRunningInterval("slot-1", 10.0, 25.0, "entry-1").to_row()
    missing = SlotMissingInterval("slot-1", 25.0, 40.0, "write_failed").to_row()
    assert list(running.keys()) == list(SLOT_RUNNING_SCHEMA.keys())
    assert list(missing.keys()) == list(SLOT_MISSING_SCHEMA.keys())
    assert running["kind"] == SLOT_RUNNING_ROW
    assert running["running_seconds"] == 15.0
    assert missing["kind"] == SLOT_MISSING_ROW
    assert missing["missing_seconds"] == 15.0


def test_read_log_counts_malformed_lines_and_keeps_appends_after_truncated_line(tmp_path: Path) -> None:
    path = tmp_path / "stages.jsonl"
    path.write_text('{"kind": "slot_running", "slot_id": "slot-1"', encoding="utf-8")
    log = StageMetricsLog(path)
    log.record(SlotRunningInterval("slot-1", 10.0, 20.0, "entry-1"))
    log.record(SlotMissingInterval("slot-1", 20.0, 30.0, "write_failed"))
    log_read = log.read_log()
    assert log_read.malformed_lines == 1
    assert not log_read.unreadable
    assert [row["kind"] for row in log_read.rows] == [SLOT_RUNNING_ROW, SLOT_MISSING_ROW]


def test_disabled_interval_schema_and_read_log_survives_huge_digits_and_deep_nesting(tmp_path: Path) -> None:
    disabled = SlotDisabledInterval("slot-1", 10.0, 40.0, disabled_seconds=30.0).to_row()
    assert list(disabled.keys()) == list(SLOT_DISABLED_SCHEMA.keys())
    assert disabled["kind"] == SLOT_DISABLED_ROW
    assert disabled["disabled_seconds"] == 30.0
    path = tmp_path / "stages.jsonl"
    huge_digits = '{"x": ' + ("9" * 5000) + "}\n"
    deep_nesting = ("[" * 5000) + ("]" * 5000) + "\n"
    path.write_text(huge_digits + deep_nesting, encoding="utf-8")
    log = StageMetricsLog(path)
    log.record(SlotDisabledInterval("slot-1", 10.0, 40.0, disabled_seconds=30.0))
    log_read = log.read_log()
    assert log_read.malformed_lines == 2
    assert [row["kind"] for row in log_read.rows] == [SLOT_DISABLED_ROW]


def test_allowed_gap_field_is_emitted_only_when_set_on_slot_time_intervals() -> None:
    intervals = (
        SlotIdleInterval("slot-1", 0.0, 10.0, "queue_empty"),
        SlotRunningInterval("slot-1", 0.0, 10.0, "e1"),
        SlotMissingInterval("slot-1", 0.0, 10.0, "reason"),
        SlotDisabledInterval("slot-1", 0.0, 10.0),
        OrchestratorGap(0.0, 10.0),
    )
    for interval in intervals:
        assert ALLOWED_GAP_FIELD not in interval.to_row()
    with_gap = (
        SlotIdleInterval("slot-1", 0.0, 10.0, "queue_empty", allowed_gap_seconds=90.0),
        SlotRunningInterval("slot-1", 0.0, 10.0, "e1", allowed_gap_seconds=90.0),
        SlotMissingInterval("slot-1", 0.0, 10.0, "reason", allowed_gap_seconds=90.0),
        SlotDisabledInterval("slot-1", 0.0, 10.0, allowed_gap_seconds=90.0),
        OrchestratorGap(0.0, 10.0, allowed_gap_seconds=90.0),
    )
    for interval in with_gap:
        assert interval.to_row()[ALLOWED_GAP_FIELD] == 90.0
