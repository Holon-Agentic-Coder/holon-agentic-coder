from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.calibration.actual_evidence import _latest_measurement, _row_token_count
from sandbox_executor.entrypoint import executor
from sandbox_executor.entrypoint.executor import seams
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.turns import (
    AuthoringOutcome,
    TokenUsage,
    ToolCallStats,
    TurnResult,
    aggregate_tool_call_stats,
    parse_tool_call_stats,
)

from tests.executor_fixtures import VALID_NOTES, _cuts_branch, _validate_stub

_TOKEN_ROW_KEYS = ("input_tokens", "output_tokens", "cached_tokens", "cache_write_tokens", "tokens")
_TOOL_CALL_ROW_KEYS = ("tool_call_count", "tool_call_failure_count")


class _FakeRunner:
    uses_stdin = False

    def validate(self) -> None:
        return None

    def get_version(self) -> str:
        return "1.0.0"

    def build_cmd(self, *_args: Any, **_kwargs: Any) -> list[str]:
        return ["agy", "--model", "gemini-4-neon", "prompt"]


def _write_plan_ledger(repo_dir: str) -> None:
    ledger_dir = os.path.join(repo_dir, "holon-knowledge/ledger")
    os.makedirs(ledger_dir, exist_ok=True)
    plan_row = {
        "plan_id": "P-123",
        "intent_branch": "I-456/_",
        "entropy": 2.0,
        "entropy_budget": 5.0,
    }
    with open(os.path.join(ledger_dir, "plans.jsonl"), "w", encoding="utf-8") as handle:
        handle.write(json.dumps(plan_row) + "\n")


def _make_git_runner_side_effect():
    ok = subprocess.CompletedProcess(args=[], returncode=0, stdout="OK", stderr="")

    def side_effect(args: list[str], cwd: str | None = None, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cwd and _cuts_branch(args):
            _write_plan_ledger(cwd)
        return ok

    return side_effect


def _summary_rows(repo_dir: Path) -> list[dict[str, Any]]:
    ledger_path = str(repo_dir / "holon-knowledge/ledger/executions.jsonl")
    return [row for row in read_merged_rows(ledger_path) if row.get("entry_type") == "summary"]


def _run_executor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    run_turn_side_effect: Any = None,
    supervise_return: Any = None,
) -> list[dict[str, Any]]:
    runner = _FakeRunner()
    monkeypatch.setenv("HOLON_TARGET_WORKTREE", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["executor.py", "I-456/P-123/_", "antigravity-agent", "gemini-4-neon"])
    monkeypatch.setattr(seams, "workspace_mounted", lambda *_a, **_kw: True)
    monkeypatch.setattr(seams, "validate_mounted_workspace", _validate_stub)
    monkeypatch.setattr(seams, "get_runner", lambda *_a, **_kw: runner)
    monkeypatch.setattr(seams, "run_cmd", _make_git_runner_side_effect())
    if supervise_return is not None:
        monkeypatch.setattr(seams, "supervise_authoring_turn", lambda *_a, **_kw: supervise_return)
    else:
        monkeypatch.setattr(seams, "run_turn", run_turn_side_effect)
    executor.main()
    return _summary_rows(tmp_path)


class TestExecutorTokenTelemetry:
    def test_multi_turn_execution_records_aggregated_tokens_for_latest_token_measurement(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = 0

        def fake_turn(_cmd: list[str], **kwargs: Any) -> TurnResult:
            nonlocal calls
            calls += 1
            notes_path = kwargs["watch_path"]
            os.makedirs(os.path.dirname(notes_path), exist_ok=True)
            if calls == 1:
                with open(notes_path, "w", encoding="utf-8") as handle:
                    handle.write("# Execution Record: E-1\n\n## Summary\nPartial\n")
                return TurnResult(
                    returncode=0,
                    elapsed_seconds=8.0,
                    token_usage=TokenUsage(input_tokens=400, output_tokens=100, cached_tokens=60, total_tokens=500),
                )
            with open(notes_path, "w", encoding="utf-8") as handle:
                handle.write(VALID_NOTES)
            return TurnResult(
                returncode=0,
                elapsed_seconds=2.5,
                token_usage=TokenUsage(input_tokens=150, output_tokens=50, cached_tokens=40, total_tokens=200),
            )

        rows = _run_executor(tmp_path, monkeypatch, run_turn_side_effect=fake_turn)

        assert calls == 2
        assert len(rows) == 1
        row = rows[0]
        assert row["input_tokens"] == 550
        assert row["output_tokens"] == 150
        assert row["cached_tokens"] == 100
        assert row["tokens"] == 700
        assert _latest_measurement([row], _row_token_count) == 700

    def test_claude_turns_record_summed_cache_write_tokens_for_latest_token_measurement(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = 0

        def fake_turn(_cmd: list[str], **kwargs: Any) -> TurnResult:
            nonlocal calls
            calls += 1
            notes_path = kwargs["watch_path"]
            os.makedirs(os.path.dirname(notes_path), exist_ok=True)
            with open(notes_path, "w", encoding="utf-8") as handle:
                handle.write("# Execution Record: E-1\n\n## Summary\nPartial\n" if calls == 1 else VALID_NOTES)
            return TurnResult(
                returncode=0,
                elapsed_seconds=1.0,
                token_usage=TokenUsage(
                    input_tokens=2,
                    output_tokens=4,
                    cached_tokens=11950,
                    total_tokens=22885,
                    cache_write_tokens=10929,
                ),
            )

        rows = _run_executor(tmp_path, monkeypatch, run_turn_side_effect=fake_turn)

        assert calls == 2
        row = rows[0]
        assert row["cache_write_tokens"] == 21858
        assert row["cached_tokens"] == 23900
        assert row["tokens"] == 45770
        assert _latest_measurement([row], _row_token_count) == 45770

    def test_partial_token_usage_omits_none_fields_and_falls_back_in_latest_token_measurement(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_turn(_cmd: list[str], **kwargs: Any) -> TurnResult:
            notes_path = kwargs["watch_path"]
            os.makedirs(os.path.dirname(notes_path), exist_ok=True)
            with open(notes_path, "w", encoding="utf-8") as handle:
                handle.write(VALID_NOTES)
            return TurnResult(
                returncode=0,
                elapsed_seconds=3.0,
                token_usage=TokenUsage(input_tokens=210, output_tokens=90, cached_tokens=None, total_tokens=None),
            )

        rows = _run_executor(tmp_path, monkeypatch, run_turn_side_effect=fake_turn)

        assert len(rows) == 1
        row = rows[0]
        assert row["input_tokens"] == 210
        assert row["output_tokens"] == 90
        assert "cached_tokens" not in row
        assert "tokens" not in row
        assert _latest_measurement([row], _row_token_count) == 300

    def test_zero_token_counts_are_recorded_and_preserved_by_latest_token_measurement(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_turn(_cmd: list[str], **kwargs: Any) -> TurnResult:
            notes_path = kwargs["watch_path"]
            os.makedirs(os.path.dirname(notes_path), exist_ok=True)
            with open(notes_path, "w", encoding="utf-8") as handle:
                handle.write(VALID_NOTES)
            return TurnResult(
                returncode=0,
                elapsed_seconds=1.0,
                token_usage=TokenUsage(
                    input_tokens=0, output_tokens=0, cached_tokens=0, total_tokens=0, cache_write_tokens=0
                ),
            )

        rows = _run_executor(tmp_path, monkeypatch, run_turn_side_effect=fake_turn)

        assert len(rows) == 1
        row = rows[0]
        for key in _TOKEN_ROW_KEYS:
            assert row[key] == 0
        assert _latest_measurement([row], _row_token_count) == 0

    def test_absent_token_usage_omits_all_token_keys(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_turn(_cmd: list[str], **kwargs: Any) -> TurnResult:
            notes_path = kwargs["watch_path"]
            os.makedirs(os.path.dirname(notes_path), exist_ok=True)
            with open(notes_path, "w", encoding="utf-8") as handle:
                handle.write(VALID_NOTES)
            return TurnResult(returncode=0, elapsed_seconds=1.5, token_usage=None)

        rows = _run_executor(tmp_path, monkeypatch, run_turn_side_effect=fake_turn)

        assert len(rows) == 1
        row = rows[0]
        for key in _TOKEN_ROW_KEYS:
            assert key not in row
        assert _latest_measurement([row], _row_token_count) is None

    def test_non_token_usage_mock_attribute_is_ignored_safely(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_outcome = SimpleNamespace(
            first=TurnResult(returncode=0, stdout="OK", stderr=""),
            report=None,
            breach=None,
            follow_up=None,
            budget_failure=None,
            token_usage=object(),
            tool_call_stats=None,
        )

        rows = _run_executor(tmp_path, monkeypatch, supervise_return=fake_outcome)

        assert len(rows) == 1
        row = rows[0]
        for key in _TOKEN_ROW_KEYS:
            assert key not in row
        assert _latest_measurement([row], _row_token_count) is None

    def test_recording_token_telemetry_preserves_append_only_ledger_prefix(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        historical_line = json.dumps(
            {
                "entry_type": "summary",
                "execution_id": "E-000-HIST",
                "plan_branch": "I-000/P-000/_",
                "status": "success",
            }
        )
        outcome = AuthoringOutcome(
            turns=[
                TurnResult(
                    returncode=0,
                    elapsed_seconds=2.0,
                    token_usage=TokenUsage(input_tokens=30, output_tokens=12, cached_tokens=5, total_tokens=42),
                )
            ]
        )

        ledger_dir = tmp_path / "holon-knowledge/ledger"
        ledger_dir.mkdir(parents=True, exist_ok=True)
        ledger_path = ledger_dir / "executions.jsonl"
        ledger_path.write_text(historical_line + "\n", encoding="utf-8")

        _run_executor(tmp_path, monkeypatch, supervise_return=outcome)

        lines = ledger_path.read_text(encoding="utf-8").splitlines()
        merged = _summary_rows(tmp_path)

        assert lines[0] == historical_line
        assert len(merged) == 2
        assert merged[0]["execution_id"] == "E-000-HIST"
        assert merged[1]["tokens"] == 42
        assert merged[1]["input_tokens"] == 30
        assert merged[1]["output_tokens"] == 12
        assert merged[1]["cached_tokens"] == 5

    def test_multi_turn_execution_records_aggregated_tool_call_stats(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = 0

        def fake_turn(_cmd: list[str], **kwargs: Any) -> TurnResult:
            nonlocal calls
            calls += 1
            notes_path = kwargs["watch_path"]
            os.makedirs(os.path.dirname(notes_path), exist_ok=True)
            if calls == 1:
                with open(notes_path, "w", encoding="utf-8") as handle:
                    handle.write("# Execution Record: E-1\n\n## Summary\nPartial\n")
                return TurnResult(
                    returncode=0,
                    elapsed_seconds=6.0,
                    token_usage=TokenUsage(input_tokens=200, output_tokens=50, total_tokens=250),
                    tool_call_stats=ToolCallStats(tool_call_count=6, tool_call_failure_count=2),
                )
            with open(notes_path, "w", encoding="utf-8") as handle:
                handle.write(VALID_NOTES)
            return TurnResult(
                returncode=0,
                elapsed_seconds=2.0,
                token_usage=TokenUsage(input_tokens=100, output_tokens=25, total_tokens=125),
                tool_call_stats=ToolCallStats(tool_call_count=4, tool_call_failure_count=1),
            )

        rows = _run_executor(tmp_path, monkeypatch, run_turn_side_effect=fake_turn)

        assert calls == 2
        assert len(rows) == 1
        row = rows[0]
        assert row["tokens"] == 375
        assert row["tool_call_count"] == 10
        assert row["tool_call_failure_count"] == 3

    def test_partial_tool_call_stats_omits_none_field(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_turn(_cmd: list[str], **kwargs: Any) -> TurnResult:
            notes_path = kwargs["watch_path"]
            os.makedirs(os.path.dirname(notes_path), exist_ok=True)
            with open(notes_path, "w", encoding="utf-8") as handle:
                handle.write(VALID_NOTES)
            return TurnResult(
                returncode=0,
                elapsed_seconds=2.0,
                tool_call_stats=ToolCallStats(tool_call_count=4, tool_call_failure_count=None),
            )

        rows = _run_executor(tmp_path, monkeypatch, run_turn_side_effect=fake_turn)

        assert len(rows) == 1
        assert rows[0]["tool_call_count"] == 4
        assert "tool_call_failure_count" not in rows[0]

    def test_zero_tool_call_counts_are_recorded_as_zero(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_turn(_cmd: list[str], **kwargs: Any) -> TurnResult:
            notes_path = kwargs["watch_path"]
            os.makedirs(os.path.dirname(notes_path), exist_ok=True)
            with open(notes_path, "w", encoding="utf-8") as handle:
                handle.write(VALID_NOTES)
            return TurnResult(
                returncode=0,
                elapsed_seconds=1.0,
                tool_call_stats=ToolCallStats(tool_call_count=0, tool_call_failure_count=0),
            )

        rows = _run_executor(tmp_path, monkeypatch, run_turn_side_effect=fake_turn)

        assert len(rows) == 1
        for key in _TOOL_CALL_ROW_KEYS:
            assert rows[0][key] == 0

    def test_absent_tool_call_stats_omits_tool_call_keys(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_turn(_cmd: list[str], **kwargs: Any) -> TurnResult:
            notes_path = kwargs["watch_path"]
            os.makedirs(os.path.dirname(notes_path), exist_ok=True)
            with open(notes_path, "w", encoding="utf-8") as handle:
                handle.write(VALID_NOTES)
            return TurnResult(returncode=0, elapsed_seconds=1.5, tool_call_stats=None)

        rows = _run_executor(tmp_path, monkeypatch, run_turn_side_effect=fake_turn)

        assert len(rows) == 1
        for key in _TOOL_CALL_ROW_KEYS:
            assert key not in rows[0]

    def test_non_tool_call_stats_mock_attribute_is_ignored_safely(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_outcome = SimpleNamespace(
            first=TurnResult(returncode=0, stdout="OK", stderr=""),
            report=None,
            breach=None,
            follow_up=None,
            budget_failure=None,
            token_usage=None,
            tool_call_stats=object(),
        )

        rows = _run_executor(tmp_path, monkeypatch, supervise_return=fake_outcome)

        assert len(rows) == 1
        for key in _TOOL_CALL_ROW_KEYS:
            assert key not in rows[0]

    def test_recording_tool_call_telemetry_preserves_append_only_ledger_prefix(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        historical_line = json.dumps(
            {
                "entry_type": "summary",
                "execution_id": "E-000-HIST",
                "plan_branch": "I-000/P-000/_",
                "status": "success",
            }
        )
        outcome = AuthoringOutcome(
            turns=[
                TurnResult(
                    returncode=0,
                    elapsed_seconds=2.0,
                    tool_call_stats=ToolCallStats(tool_call_count=5, tool_call_failure_count=1),
                )
            ]
        )

        ledger_dir = tmp_path / "holon-knowledge/ledger"
        ledger_dir.mkdir(parents=True, exist_ok=True)
        ledger_path = ledger_dir / "executions.jsonl"
        ledger_path.write_text(historical_line + "\n", encoding="utf-8")

        _run_executor(tmp_path, monkeypatch, supervise_return=outcome)

        lines = ledger_path.read_text(encoding="utf-8").splitlines()
        merged = _summary_rows(tmp_path)

        assert lines[0] == historical_line
        assert len(merged) == 2
        assert merged[0]["execution_id"] == "E-000-HIST"
        assert merged[1]["tool_call_count"] == 5
        assert merged[1]["tool_call_failure_count"] == 1

    def test_agy_stream_json_tool_calls_propagate_to_execution_ledger(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        agy_stdout = (
            '{"event":"init","init":{"conversation_id":"c-1"}}\n'
            '{"event":"step_update","step_update":{"step_index":0,"state":"ACTIVE","step_type":"tool_call"}}\n'
            '{"event":"step_update","step_update":{"step_index":0,"state":"DONE","step_type":"tool_call"}}\n'
            '{"event":"step_update","step_update":{"step_index":1,"state":"DONE","step_type":"command_execution"}}\n'
            '{"event":"result","result":{"status":"SUCCESS","response":"OK\\n","usage":{}}}\n'
        )

        def fake_turn(_cmd: list[str], **kwargs: Any) -> TurnResult:
            notes_path = kwargs["watch_path"]
            os.makedirs(os.path.dirname(notes_path), exist_ok=True)
            with open(notes_path, "w", encoding="utf-8") as handle:
                handle.write(VALID_NOTES)
            return TurnResult(
                returncode=0,
                elapsed_seconds=1.5,
                tool_call_stats=parse_tool_call_stats(agy_stdout, ""),
            )

        rows = _run_executor(tmp_path, monkeypatch, run_turn_side_effect=fake_turn)
        assert len(rows) == 1
        assert rows[0]["tool_call_count"] == 2
        assert rows[0]["tool_call_failure_count"] == 0

    def test_agy_response_only_stream_omits_tool_call_keys_in_ledger(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        response_only = (
            '{"event":"init","init":{"conversation_id":"c-2"}}\n'
            '{"event":"step_update","step_update":{"step_index":0,"state":"DONE","step_type":"agent_response"}}\n'
            '{"event":"result","result":{"status":"SUCCESS","response":"OK\\n","usage":{}}}\n'
        )

        def fake_turn(_cmd: list[str], **kwargs: Any) -> TurnResult:
            notes_path = kwargs["watch_path"]
            os.makedirs(os.path.dirname(notes_path), exist_ok=True)
            with open(notes_path, "w", encoding="utf-8") as handle:
                handle.write(VALID_NOTES)
            return TurnResult(
                returncode=0,
                elapsed_seconds=1.0,
                tool_call_stats=parse_tool_call_stats(response_only, ""),
            )

        rows = _run_executor(tmp_path, monkeypatch, run_turn_side_effect=fake_turn)
        assert len(rows) == 1
        for key in _TOOL_CALL_ROW_KEYS:
            assert key not in rows[0]


class TestTurnToolCallTelemetry:
    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            ('{"tool_call_count":8,"tool_call_failure_count":2}', ToolCallStats(8, 2)),
            ('{"tool_call_stats":{"tool_calls":5,"tool_call_failures":1}}', ToolCallStats(5, 1)),
            ('{"tool_stats":{"toolCallCount":6,"failed_tool_calls":0}}', ToolCallStats(6, 0)),
            ('{"stats":{"num_tool_calls":4,"toolErrors":2}}', ToolCallStats(4, 2)),
            ('{"telemetry":{"toolCalls":9,"failedToolCalls":3}}', ToolCallStats(9, 3)),
            ('{"metrics":{"tool_call_count":7,"toolCallFailures":1}}', ToolCallStats(7, 1)),
            ('{"usage":{"input_tokens":100,"tool_call_count":3,"tool_errors":1}}', ToolCallStats(3, 1)),
            ('INFO runner: {"summary":{"tool_calls":2,"toolCallFailureCount":0}}', ToolCallStats(2, 0)),
        ],
    )
    def test_parse_tool_call_stats_json_and_containers(self, line: str, expected: ToolCallStats) -> None:
        assert parse_tool_call_stats(line) == expected

    def test_parse_tool_call_stats_kv_partial_zero_and_latest_wins(self) -> None:
        assert parse_tool_call_stats("", "summary tool_call_count=11 tool_call_failure_count=2") == ToolCallStats(
            tool_call_count=11, tool_call_failure_count=2
        )
        assert parse_tool_call_stats("metrics: tool_calls: 4, failed_tool_calls: 0") == ToolCallStats(
            tool_call_count=4, tool_call_failure_count=0
        )
        assert parse_tool_call_stats('{"tool_call_count":0}') == ToolCallStats(
            tool_call_count=0, tool_call_failure_count=None
        )
        assert parse_tool_call_stats("tool_errors=0") == ToolCallStats(tool_call_count=None, tool_call_failure_count=0)

        stdout = (
            '{"tool_call_count":2,"tool_call_failure_count":1}\n{"tool_call_count":5,"tool_call_failure_count":2}\n'
        )
        stderr = "tool_call_count=9 tool_call_failure_count=3\n"
        assert parse_tool_call_stats(stdout, stderr) == ToolCallStats(tool_call_count=9, tool_call_failure_count=3)
        assert parse_tool_call_stats(stdout, "non-telemetry log line\n") == ToolCallStats(
            tool_call_count=5, tool_call_failure_count=2
        )

    @pytest.mark.parametrize(
        "sample",
        [
            "",
            "plain prose mentioning tool_call_count and tool_call_failure_count",
            '{"tool_call_stats":{"tool_call_count":3',
            '{"tool_call_stats":{}}',
            '{"tool_call_count":-1,"tool_call_failure_count":-2}',
            '{"tool_call_count":true,"tool_call_failure_count":false}',
            '{"tool_call_count":"4","tool_call_failure_count":"1"}',
            '{"tool_call_count":3.5}',
            '{"tool_calls":[{"name":"bash","args":{"cmd":"ls"}}]}',
            'tool_calls=[{"name":"bash"}]',
            "tool_call_count=-3 tool_call_failure_count=true",
            'tool_call_count="5" tool_errors=abc',
        ],
    )
    def test_parse_tool_call_stats_absent_malformed_and_arrays_return_none(self, sample: str) -> None:
        assert parse_tool_call_stats(sample) is None

    def test_aggregate_and_authoring_outcome_tool_call_stats(self) -> None:
        assert AuthoringOutcome().tool_call_stats is None
        assert aggregate_tool_call_stats([None, ToolCallStats()]) is None

        multi = AuthoringOutcome(
            turns=[
                TurnResult(returncode=0, tool_call_stats=ToolCallStats(tool_call_count=5, tool_call_failure_count=1)),
                TurnResult(returncode=0, tool_call_stats=ToolCallStats(tool_call_count=3, tool_call_failure_count=2)),
            ]
        )
        assert multi.tool_call_stats == ToolCallStats(tool_call_count=8, tool_call_failure_count=3)

        mixed = AuthoringOutcome(
            turns=[
                TurnResult(
                    returncode=0,
                    tool_call_stats=ToolCallStats(tool_call_count=0, tool_call_failure_count=None),
                ),
                TurnResult(returncode=0, tool_call_stats=None),
                TurnResult(
                    returncode=0,
                    tool_call_stats=ToolCallStats(tool_call_count=0, tool_call_failure_count=None),
                ),
            ]
        )
        assert mixed.tool_call_stats == ToolCallStats(tool_call_count=0, tool_call_failure_count=None)
