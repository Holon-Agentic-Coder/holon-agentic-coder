from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor import cli
from sandbox_executor.cli.commands import discover, flow_timing
from sandbox_executor.flow_observability import (
    NOT_MEASURED,
    TURN_OBSERVABILITY_SCHEMA,
    read_observability_rows,
    summarise_flow_observability,
)

_SAMPLE_ROWS = [
    {
        "timestamp_utc": "2026-12-20T17:00:00+00:00",
        "stage": "plan",
        "runner": "claude",
        "model": "claude-sonnet-4-6",
        "model_wait_seconds": 3.0,
        "tokens_in": 120,
        "tokens_out": 40,
        "tool_calls": [{"kind": "read", "duration_seconds": 1.0, "command": "", "files": ["a.py"]}],
        "edits": [],
        "test_runs": [],
        "idle_seconds": 0.0,
        "wall_seconds": 4.0,
    },
    {
        "timestamp_utc": "2026-12-20T17:00:05+00:00",
        "stage": "execute",
        "runner": "codex",
        "model": "gpt-5",
        "model_wait_seconds": NOT_MEASURED,
        "tokens_in": NOT_MEASURED,
        "tokens_out": NOT_MEASURED,
        "tool_calls": [
            {"kind": "edit", "duration_seconds": 1.0, "command": "", "files": ["a.py"]},
            {"kind": "test_run", "duration_seconds": 3.0, "command": "uv run pytest tests/test_a.py", "files": []},
        ],
        "edits": [{"path": "a.py", "lines_changed": 5}],
        "test_runs": [
            {"command": "uv run pytest tests/test_a.py", "duration_seconds": 3.0, "passed": True, "scope": "targeted"}
        ],
        "idle_seconds": NOT_MEASURED,
        "wall_seconds": 6.0,
    },
]


def _write_log(tmp_path: Path) -> str:
    path = tmp_path / "turns.jsonl"
    path.write_text("\n".join(json.dumps(row) for row in _SAMPLE_ROWS) + "\n", encoding="utf-8")
    return str(path)


def _timing_output(capsys: pytest.CaptureFixture[str], *argv: str) -> str:
    assert flow_timing.run(cli.build_parser().parse_args(["flow-timing", *argv])) == 0
    return capsys.readouterr().out


def test_flow_timing_command_is_discovered_and_wired_into_parser() -> None:
    names = [module.__name__.rsplit(".", 1)[-1] for module in discover()]
    assert "flow_timing" in names
    assert cli.build_parser().parse_args(["flow-timing", "--schema"])._run is flow_timing.run


def test_schema_flag_prints_turn_observability_schema_without_log(capsys: pytest.CaptureFixture[str]) -> None:
    assert json.loads(_timing_output(capsys, "--schema")) == TURN_OBSERVABILITY_SCHEMA


def test_json_flag_matches_summarise_flow_observability(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log_path = _write_log(tmp_path)
    payload = json.loads(_timing_output(capsys, "--log", log_path, "--json"))
    assert payload == summarise_flow_observability(read_observability_rows(log_path))


def test_text_output_prints_stage_breakdown_largest_bucket_not_measured_and_cycles(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log_path = _write_log(tmp_path)
    output = _timing_output(capsys, "--log", log_path)
    assert "stage plan: turns 1, wall 4.0s, tokens in 120 out 40, largest bucket model_wait" in output
    assert (
        "  model claude-sonnet-4-6: turns 1, tokens_in 120, tokens_out 40, "
        "tokens_cached_read not_measured, tokens_cache_write not_measured\n  buckets: "
    ) in output
    assert "model_wait 3.0s (75.0%)" in output
    assert (
        "stage execute: turns 1, wall 6.0s, tokens in not_measured out not_measured, largest bucket test_run" in output
    )
    assert (
        "  model gpt-5: turns 1, tokens_in not_measured, tokens_out not_measured, "
        "tokens_cached_read not_measured, tokens_cache_write not_measured\n  buckets: "
    ) in output
    assert "model_wait not_measured" in output
    assert "test_run 3.0s (50.0%)" in output
    assert "cycles: count 1, median 10.0s, time to first green 10.0s" in output


def test_missing_log_file_returns_empty_summary_with_zero_exit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = str(tmp_path / "missing.jsonl")
    assert json.loads(_timing_output(capsys, "--log", missing, "--json")) == summarise_flow_observability([])


def test_schema_includes_turn_kind_and_keeps_version_one(capsys: pytest.CaptureFixture[str]) -> None:
    schema = json.loads(_timing_output(capsys, "--schema"))
    assert schema["version"] == 1
    assert "turn_kind" in schema["fields"]


def test_old_and_mixed_logs_produce_identical_stage_summaries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old_log = _write_log(tmp_path)
    mixed_rows = [
        _SAMPLE_ROWS[0],
        {**_SAMPLE_ROWS[1], "turn_kind": "executor"},
    ]
    mixed_path = tmp_path / "mixed.jsonl"
    mixed_path.write_text("\n".join(json.dumps(row) for row in mixed_rows) + "\n", encoding="utf-8")

    old_json = json.loads(_timing_output(capsys, "--log", old_log, "--json"))
    mixed_json = json.loads(_timing_output(capsys, "--log", str(mixed_path), "--json"))
    assert mixed_json == old_json

    old_text = _timing_output(capsys, "--log", old_log)
    mixed_text = _timing_output(capsys, "--log", str(mixed_path))
    assert mixed_text == old_text
