from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor import cli
from sandbox_executor.cli.commands import discover, slot_metrics
from sandbox_executor.orchestration.metrics_summary import summarise
from sandbox_executor.orchestration.slot_idle_causes import IDLE_CAUSE_DESCRIPTIONS, IDLE_CAUSES, SKIP_CAUSE_ORDER
from sandbox_executor.orchestration.stage_metrics import (
    ALLOWED_GAP_FIELD,
    DEFAULT_ALLOWED_SILENCE_SECONDS,
    ORCHESTRATOR_GAP_SCHEMA,
    SLOT_DISABLED_SCHEMA,
    SLOT_IDLE_SCHEMA,
    SLOT_MISSING_SCHEMA,
    SLOT_RUNNING_SCHEMA,
    STAGE_ATTEMPT_SCHEMA,
    OrchestratorGap,
    SlotIdleInterval,
    StageAttempt,
    StageMetricsLog,
)

_LOG_LINE_ONE = StageAttempt(
    slot_id="slot-1",
    card_id="card-x",
    stage="launch",
    agent="codex",
    model="gpt-5",
    started_at=1.0,
    ended_at=2.0,
    exit_class="ok",
    tokens_in=10,
    tokens_out=5,
    cached_tokens=2,
    working_seconds=0.5,
    idle_cause="waiting for review",
)
_LOG_LINE_TWO = StageAttempt(
    slot_id="slot-1",
    card_id="card-x",
    stage="review",
    agent="codex",
    model="gpt-5",
    started_at=3.0,
    ended_at=4.0,
    exit_class="ready",
    tokens_in=20,
    tokens_out=15,
    cached_tokens=3,
)


def _log_path(tmp_path: Path) -> str:
    path = tmp_path / "stages.jsonl"
    log = StageMetricsLog(path)
    log.record(_LOG_LINE_ONE)
    log.record(_LOG_LINE_TWO)
    return str(path)


def _log_path_with_idle_time(tmp_path: Path) -> str:
    log_path = _log_path(tmp_path)
    log = StageMetricsLog(log_path)
    log.record(SlotIdleInterval("slot-1", 100.0, 160.0, "slot_closed"))
    log.record(SlotIdleInterval("slot-1", 160.0, 220.0, "flow_cap"))
    log.record(SlotIdleInterval("slot-1", 220.0, 250.5, "queue_empty"))
    log.record(SlotIdleInterval("slot-2", 100.0, 160.0, "base_ci_wait"))
    log.record(OrchestratorGap(250.5, 600.0))
    return log_path


def _output(capsys: pytest.CaptureFixture[str], *argv: str, now: float = 600.0) -> str:
    assert slot_metrics.run(cli.build_parser().parse_args(["slot-metrics", *argv]), now=lambda: now) == 0
    return capsys.readouterr().out


def test_the_command_is_discovered_and_wired_into_the_parser() -> None:
    names = [module.__name__.rsplit(".", 1)[-1] for module in discover()]
    assert "slot_metrics" in names
    assert cli.build_parser().parse_args(["slot-metrics", "--schema"])._run is slot_metrics.run


def test_the_text_output_prints_one_line_per_group_and_the_orchestrator_token_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output = _output(capsys, "--log", _log_path(tmp_path))
    assert "slot slot-1: attempts 2, seconds 2.0, tokens in 30 out 20, clean-finish 1.0, review iterations 1" in output
    assert (
        "agent/model codex/gpt-5: attempts 2, seconds 2.0, tokens in 30 out 20, clean-finish 1.0, review iterations 1"
        in output
    )
    assert "card card-x: attempts 2, seconds 2.0, tokens in 30 out 20, clean-finish 1.0, review iterations 1" in output
    assert output.strip().endswith("orchestrator tokens: 0")


def test_the_json_output_parses_and_equals_the_summary(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log_path = _log_path(tmp_path)
    payload = json.loads(_output(capsys, "--log", log_path, "--json"))
    assert payload == summarise(StageMetricsLog(log_path).rows())


def test_the_text_output_prints_the_idle_seconds_per_cause_of_every_slot_and_the_time_with_no_orchestrator(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lines = _output(capsys, "--log", _log_path_with_idle_time(tmp_path)).splitlines()
    assert (
        lines[0] == "slot slot-1: attempts 2, seconds 2.0, tokens in 30 out 20, clean-finish 1.0, review iterations 1"
    )
    assert lines[-8:] == [
        "idle slot slot-1: seconds 150.5, by cause: queue_empty 30.5, flow_cap 60.0, slot_closed 60.0",
        "idle slot slot-2: seconds 60.0, by cause: base_ci_wait 60.0",
        "no orchestrator running: seconds 349.5",
        "slot time slot-1: running 0.0, idle 150.5, no_orchestrator 349.5, missing 0.0",
        "slot time slot-2: running 0.0, idle 60.0, no_orchestrator 349.5, missing 90.5",
        "unaccounted slot slot-2: 160.0..250.5 (90.5s)",
        "incomplete log: missing seconds 90.5, malformed lines 0",
        "orchestrator tokens: 0",
    ]


def test_a_log_without_idle_rows_prints_zero_seconds_with_no_orchestrator_and_no_idle_slot_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lines = _output(capsys, "--log", _log_path(tmp_path)).splitlines()
    assert lines[-2:] == ["no orchestrator running: seconds 0.0", "orchestrator tokens: 0"]
    assert not [line for line in lines if line.startswith("idle slot")]


def test_the_json_output_clips_the_idle_intervals_to_the_window(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log_path = _log_path_with_idle_time(tmp_path)
    payload = json.loads(_output(capsys, "--log", log_path, "--since", "130.0", "--until", "300.0", "--json"))
    assert payload["slot_idle"] == {
        "per_slot": {
            "slot-1": {"idle_seconds": 120.5, "by_cause": {"flow_cap": 60.0, "queue_empty": 30.5, "slot_closed": 30.0}},
            "slot-2": {"idle_seconds": 30.0, "by_cause": {"base_ci_wait": 30.0}},
        },
        "no_orchestrator_seconds": 49.5,
    }
    assert payload == summarise(StageMetricsLog(log_path).rows(), since=130.0, until=300.0)


def test_the_schema_output_equals_the_row_schema_and_needs_no_log(capsys: pytest.CaptureFixture[str]) -> None:
    schema = json.loads(_output(capsys, "--schema"))
    assert {field: schema[field] for field in STAGE_ATTEMPT_SCHEMA} == STAGE_ATTEMPT_SCHEMA
    assert schema["slot_idle_row"] == SLOT_IDLE_SCHEMA
    assert schema["slot_running_row"] == SLOT_RUNNING_SCHEMA
    assert schema["slot_missing_row"] == SLOT_MISSING_SCHEMA
    assert schema["slot_disabled_row"] == SLOT_DISABLED_SCHEMA
    assert schema["orchestrator_gap_row"] == ORCHESTRATOR_GAP_SCHEMA
    assert isinstance(schema[ALLOWED_GAP_FIELD], str)
    assert schema["default_allowed_silence_seconds"] == DEFAULT_ALLOWED_SILENCE_SECONDS
    assert tuple(schema["idle_causes"]) == IDLE_CAUSES
    assert schema["idle_causes"] == IDLE_CAUSE_DESCRIPTIONS
    assert schema["skip_cause_order"] == list(SKIP_CAUSE_ORDER)
    assert set(schema) == {
        *STAGE_ATTEMPT_SCHEMA,
        "slot_idle_row",
        "slot_running_row",
        "slot_missing_row",
        "slot_disabled_row",
        "orchestrator_gap_row",
        ALLOWED_GAP_FIELD,
        "default_allowed_silence_seconds",
        "idle_causes",
        "skip_cause_order",
    }


def test_without_log_or_schema_the_command_exits_with_the_required_message(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        slot_metrics.run(cli.build_parser().parse_args(["slot-metrics"]))
    assert exc_info.value.code == "slot-metrics: --log is required"


def test_a_missing_log_file_reads_as_an_empty_summary(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert json.loads(_output(capsys, "--log", str(tmp_path / "absent.jsonl"), "--json")) == summarise([])


def test_since_and_until_narrow_the_reported_groups(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log_path = _log_path(tmp_path)
    payload = json.loads(_output(capsys, "--log", log_path, "--since", "3.0", "--json"))
    slot_totals = payload["per_slot"]["slot-1"]
    assert isinstance(slot_totals, dict)
    assert slot_totals["attempts"] == 1
    assert payload["window"] == {"since": 3.0, "until": None}
