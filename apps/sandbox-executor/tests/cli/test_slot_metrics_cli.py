from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor import cli
from sandbox_executor.cli.commands import discover, slot_metrics
from sandbox_executor.orchestration.metrics_summary import summarise
from sandbox_executor.orchestration.stage_metrics import STAGE_ATTEMPT_SCHEMA, StageAttempt, StageMetricsLog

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


def _output(capsys: pytest.CaptureFixture[str], *argv: str) -> str:
    assert slot_metrics.run(cli.build_parser().parse_args(["slot-metrics", *argv])) == 0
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


def test_the_schema_output_equals_the_row_schema_and_needs_no_log(capsys: pytest.CaptureFixture[str]) -> None:
    assert json.loads(_output(capsys, "--schema")) == STAGE_ATTEMPT_SCHEMA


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
