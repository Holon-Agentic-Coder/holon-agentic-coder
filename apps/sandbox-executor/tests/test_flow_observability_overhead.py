from __future__ import annotations

import copy
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import cli, flow_observability_overhead
from sandbox_executor.cli.commands import flow_timing
from sandbox_executor.flow_observability import (
    NOT_MEASURED,
    TURN_OBSERVABILITY_SCHEMA,
    read_observability_rows,
    summarise_flow_observability,
)
from sandbox_executor.flow_observability_overhead import (
    OUTSIDE_AGENT_BUCKETS,
    OVERHEAD_OBSERVABILITY_SCHEMA,
    append_overhead_record,
    build_overhead_record,
    classify_overhead_bucket,
    combined_observability_schema,
    merge_overhead_into_summary,
    read_overhead_rows,
    summarise_overhead_by_stage,
)

_SAMPLE_TURN_ROW: dict[str, Any] = {
    "timestamp_utc": "2026-12-20T17:00:00+00:00",
    "stage": "execute",
    "runner": "claude",
    "model": "claude-sonnet-4-6",
    "model_wait_seconds": 3.0,
    "tokens_in": 100,
    "tokens_out": 50,
    "tool_calls": [{"kind": "read", "duration_seconds": 1.0, "command": "", "files": ["a.py"]}],
    "edits": [],
    "test_runs": [],
    "idle_seconds": 0.0,
    "wall_seconds": 4.0,
}


def _namespace(*argv: str) -> Any:
    return cli.build_parser().parse_args(["flow-timing", *argv])


def _write_turn_log(path: Path) -> Path:
    path.write_text(json.dumps(_SAMPLE_TURN_ROW) + "\n", encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("step_name", "expected"),
    [
        ("container_start", "container_start"),
        ("Docker_Image_Pull", "container_start"),
        ("sandbox_boot_step", "container_start"),
        ("git_sync_push", "git_sync_push"),
        ("git_rebase_origin", "git_sync_push"),
        ("create_worktree", "git_sync_push"),
        ("ci_wait", "ci_wait"),
        ("github_check_poll", "ci_wait"),
        ("PR_CHECKS", "ci_wait"),
        ("quota_wait", "quota_wait"),
        ("rate_limit_backoff", "quota_wait"),
        ("api_cooldown", "quota_wait"),
        ("slot_wait", "slot_wait"),
        ("admission_gate", "slot_wait"),
        ("overlap_wait_lock", "slot_wait"),
        ("", None),
        ("   ", None),
        ("model_inference", None),
        ("pytest_unit_run", None),
    ],
)
def test_classify_overhead_bucket_maps_known_and_rejects_unknown(step_name: str, expected: str | None) -> None:
    assert classify_overhead_bucket(step_name) == expected


def test_build_overhead_record_validates_rounds_and_uses_clock_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return cls(2026, 12, 20, 18, 0, 0, tzinfo=tz)

    monkeypatch.setattr(flow_observability_overhead, "datetime", _FrozenDatetime)
    record = build_overhead_record("  execute ", "git_sync_push", 1.23456789, detail="push branch")
    assert record == {
        "timestamp_utc": "2026-12-20T18:00:00+00:00",
        "stage": "execute",
        "bucket": "git_sync_push",
        "duration_seconds": 1.234568,
        "detail": "push branch",
    }

    explicit = build_overhead_record("", "ci_wait", 2, timestamp_utc="2026-12-20T18:05:00+00:00")
    assert explicit["stage"] == "turn"
    assert explicit["timestamp_utc"] == "2026-12-20T18:05:00+00:00"
    assert explicit["duration_seconds"] == 2.0
    assert explicit["detail"] == ""


def test_build_overhead_record_rejects_invalid_bucket_and_invalid_durations() -> None:
    with pytest.raises(ValueError, match="Invalid overhead bucket"):
        build_overhead_record("execute", "unknown_bucket", 1.0)

    for bad_duration in (None, -0.5, True, False, float("nan"), float("inf"), float("-inf")):
        row = build_overhead_record("execute", "slot_wait", bad_duration, timestamp_utc="2026-12-20T18:00:00+00:00")
        assert row["duration_seconds"] == NOT_MEASURED


def test_append_and_read_overhead_rows_round_trip_and_skip_corrupt_lines(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.jsonl"
    assert read_overhead_rows(missing) == []

    log_path = tmp_path / "nested" / "observability" / "overhead.jsonl"
    first = build_overhead_record("plan", "container_start", 3.5, timestamp_utc="2026-12-20T18:00:00+00:00")
    second = build_overhead_record("execute", "ci_wait", 6.25, timestamp_utc="2026-12-20T18:01:00+00:00")
    append_overhead_record(log_path, first)
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write("\nnot-json\n[1, 2, 3]\n42\n{broken json\n")
    append_overhead_record(log_path, second)

    assert read_overhead_rows(log_path) == [first, second]


def test_summarise_overhead_by_stage_computes_totals_percents_largest_and_sentinels() -> None:
    rows = [
        build_overhead_record("execute", "git_sync_push", 2.0, timestamp_utc="2026-12-20T18:00:00+00:00"),
        build_overhead_record("execute", "git_sync_push", 1.0, timestamp_utc="2026-12-20T18:00:01+00:00"),
        build_overhead_record("execute", "ci_wait", 1.0, timestamp_utc="2026-12-20T18:00:02+00:00"),
        build_overhead_record("execute", "quota_wait", None, timestamp_utc="2026-12-20T18:00:03+00:00"),
        {"stage": "execute", "bucket": "ignored_bucket", "duration_seconds": 99.0},
        build_overhead_record("unmeasured_stage", "slot_wait", None, timestamp_utc="2026-12-20T18:00:04+00:00"),
        build_overhead_record("zero_stage", "container_start", 0.0, timestamp_utc="2026-12-20T18:00:05+00:00"),
    ]
    summarised = summarise_overhead_by_stage(rows)

    exec_entry = summarised["execute"]
    assert exec_entry["outside_agent_seconds"] == 4.0
    assert exec_entry["largest_overhead_bucket"] == "git_sync_push"
    assert exec_entry["buckets"]["git_sync_push"] == {"seconds": 3.0, "percent": 75.0}
    assert exec_entry["buckets"]["ci_wait"] == {"seconds": 1.0, "percent": 25.0}
    assert exec_entry["buckets"]["quota_wait"] == {"seconds": NOT_MEASURED, "percent": NOT_MEASURED}
    assert exec_entry["buckets"]["container_start"] == {"seconds": NOT_MEASURED, "percent": NOT_MEASURED}
    assert exec_entry["buckets"]["slot_wait"] == {"seconds": NOT_MEASURED, "percent": NOT_MEASURED}

    unmeasured = summarised["unmeasured_stage"]
    assert unmeasured["outside_agent_seconds"] == NOT_MEASURED
    assert unmeasured["largest_overhead_bucket"] == NOT_MEASURED
    assert all(
        unmeasured["buckets"][b] == {"seconds": NOT_MEASURED, "percent": NOT_MEASURED} for b in OUTSIDE_AGENT_BUCKETS
    )

    zero_entry = summarised["zero_stage"]
    assert zero_entry["outside_agent_seconds"] == 0.0
    assert zero_entry["largest_overhead_bucket"] == "container_start"
    assert zero_entry["buckets"]["container_start"] == {"seconds": 0.0, "percent": NOT_MEASURED}


def test_merge_overhead_into_summary_preserves_immutability_and_slice1_compatibility() -> None:
    base = summarise_flow_observability([_SAMPLE_TURN_ROW])
    snapshot = copy.deepcopy(base)

    unchanged = merge_overhead_into_summary(base, [{"stage": "execute", "bucket": "invalid", "duration_seconds": 5.0}])
    assert unchanged == snapshot
    assert base == snapshot
    assert "outside_agent" not in unchanged["stages"]["execute"]

    overhead_rows = [
        build_overhead_record("execute", "ci_wait", 5.0, timestamp_utc="2026-12-20T18:00:00+00:00"),
        build_overhead_record("setup", "container_start", 2.5, timestamp_utc="2026-12-20T18:00:01+00:00"),
    ]
    merged = merge_overhead_into_summary(base, overhead_rows)
    assert base == snapshot
    assert merged["stages"]["execute"]["outside_agent"]["outside_agent_seconds"] == 5.0
    assert merged["stages"]["execute"]["outside_agent"]["largest_overhead_bucket"] == "ci_wait"

    setup_stage = merged["stages"]["setup"]
    assert setup_stage["turns"] == 0
    assert setup_stage["wall_seconds"] == 0.0
    assert setup_stage["tokens_in"] == NOT_MEASURED
    assert setup_stage["tokens_out"] == NOT_MEASURED
    assert setup_stage["buckets"] == {}
    assert setup_stage["largest_bucket"] == NOT_MEASURED
    assert setup_stage["outside_agent"]["outside_agent_seconds"] == 2.5


def test_combined_observability_schema_includes_turn_and_overhead_schemas() -> None:
    combined = combined_observability_schema()
    for key, value in TURN_OBSERVABILITY_SCHEMA.items():
        assert combined[key] == value
    assert combined["outside_agent_buckets"] == list(OUTSIDE_AGENT_BUCKETS)
    assert combined["overhead_schema"] == OVERHEAD_OBSERVABILITY_SCHEMA


def test_flow_timing_cli_schema_and_overhead_schema_flags(capsys: pytest.CaptureFixture[str]) -> None:
    assert flow_timing.run(_namespace("--overhead-schema")) == 0
    assert json.loads(capsys.readouterr().out) == OVERHEAD_OBSERVABILITY_SCHEMA

    assert flow_timing.run(_namespace("--schema")) == 0
    assert json.loads(capsys.readouterr().out) == TURN_OBSERVABILITY_SCHEMA


def test_flow_timing_cli_explicit_overhead_log_json_and_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    turns_path = _write_turn_log(tmp_path / "turns.jsonl")
    overhead_path = tmp_path / "custom_overhead.jsonl"
    append_overhead_record(
        overhead_path,
        build_overhead_record("execute", "git_sync_push", 3.0, timestamp_utc="2026-12-20T18:00:00+00:00"),
    )
    append_overhead_record(
        overhead_path,
        build_overhead_record("execute", "ci_wait", 1.0, timestamp_utc="2026-12-20T18:00:01+00:00"),
    )

    assert flow_timing.run(_namespace("--log", str(turns_path), "--overhead-log", str(overhead_path), "--json")) == 0
    payload = json.loads(capsys.readouterr().out)
    outside = payload["stages"]["execute"]["outside_agent"]
    assert outside["outside_agent_seconds"] == 4.0
    assert outside["largest_overhead_bucket"] == "git_sync_push"
    assert outside["buckets"]["git_sync_push"] == {"seconds": 3.0, "percent": 75.0}

    assert flow_timing.run(_namespace("--log", str(turns_path), "--overhead-log", str(overhead_path))) == 0
    text = capsys.readouterr().out
    assert "  outside_agent: total 4.0s, largest git_sync_push," in text
    assert "git_sync_push 3.0s (75.0%)" in text
    assert "ci_wait 1.0s (25.0%)" in text
    assert "slot_wait not_measured" in text


def test_flow_timing_cli_sibling_discovery_and_backward_compatibility(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    turns_path = _write_turn_log(tmp_path / "turns.jsonl")

    assert flow_timing.run(_namespace("--log", str(turns_path), "--json")) == 0
    baseline_payload = json.loads(capsys.readouterr().out)
    assert baseline_payload == summarise_flow_observability(read_observability_rows(turns_path))

    assert flow_timing.run(_namespace("--log", str(turns_path))) == 0
    baseline_text = capsys.readouterr().out
    assert "outside_agent:" not in baseline_text

    sibling_overhead = tmp_path / "overhead.jsonl"
    append_overhead_record(
        sibling_overhead,
        build_overhead_record("execute", "slot_wait", 2.0, timestamp_utc="2026-12-20T18:00:00+00:00"),
    )

    assert flow_timing.run(_namespace("--log", str(turns_path), "--json")) == 0
    discovered_payload = json.loads(capsys.readouterr().out)
    assert discovered_payload["stages"]["execute"]["outside_agent"]["largest_overhead_bucket"] == "slot_wait"


def test_observability_schema_doc_stays_in_sync_with_code_constants() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    doc_text = (repo_root / "docs" / "observability_schema.md").read_text(encoding="utf-8")

    for bucket in OUTSIDE_AGENT_BUCKETS:
        assert bucket in doc_text
    for field_name in TURN_OBSERVABILITY_SCHEMA["fields"]:
        assert field_name in doc_text
    for field_name in OVERHEAD_OBSERVABILITY_SCHEMA["fields"]:
        assert field_name in doc_text
    assert "--overhead-log" in doc_text
    assert "--overhead-schema" in doc_text
