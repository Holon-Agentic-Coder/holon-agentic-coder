from __future__ import annotations

import json
import os
import tempfile
import unittest
from typing import Any
from unittest.mock import MagicMock, patch

from sandbox_executor.calibration.actual_evidence import measured_tokens
from sandbox_executor.entrypoint import executor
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

_TOKEN_ROW_KEYS = ("input_tokens", "output_tokens", "cached_tokens", "tokens")
_TOOL_CALL_ROW_KEYS = ("tool_call_count", "tool_call_failure_count")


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
    ok = MagicMock(returncode=0, stdout="OK", stderr="")

    def side_effect(args: list[str], cwd: str | None = None, **_kwargs: Any) -> MagicMock:
        if cwd and _cuts_branch(args):
            _write_plan_ledger(cwd)
        return ok

    return side_effect


def _make_runner() -> MagicMock:
    runner = MagicMock()
    runner.get_version.return_value = "1.0.0"
    runner.uses_stdin = False
    runner.build_cmd.return_value = ["agy", "--model", "gemini-4-neon", "prompt"]
    return runner


def _summary_rows(repo_dir: str) -> list[dict[str, Any]]:
    ledger_path = os.path.join(repo_dir, "holon-knowledge/ledger/executions.jsonl")
    return [row for row in read_merged_rows(ledger_path) if row.get("entry_type") == "summary"]


class TestExecutorTokenTelemetry(unittest.TestCase):
    def _run_executor(
        self,
        tmp_dir: str,
        *,
        run_turn_side_effect: Any = None,
        supervise_return: Any = None,
    ) -> list[dict[str, Any]]:
        runner = _make_runner()
        with (
            patch.dict(os.environ, {"HOLON_TARGET_WORKTREE": tmp_dir}),
            patch("sandbox_executor.entrypoint.executor.workspace_mounted", return_value=True),
            patch("sandbox_executor.entrypoint.executor.validate_mounted_workspace", new=_validate_stub),
            patch("sandbox_executor.entrypoint.executor.get_runner", return_value=runner),
            patch("sandbox_executor.entrypoint.executor.run_cmd", side_effect=_make_git_runner_side_effect()),
            patch("sys.argv", ["executor.py", "I-456/P-123/_", "antigravity-agent", "gemini-4-neon"]),
        ):
            if supervise_return is not None:
                with patch(
                    "sandbox_executor.entrypoint.executor.supervise_authoring_turn",
                    return_value=supervise_return,
                ):
                    executor.main()
            else:
                with patch(
                    "sandbox_executor.entrypoint.executor.run_turn",
                    side_effect=run_turn_side_effect,
                ):
                    executor.main()
        return _summary_rows(tmp_dir)

    def test_multi_turn_execution_records_aggregated_tokens_for_measured_tokens(self) -> None:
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

        with tempfile.TemporaryDirectory(prefix="sandbox_token_test_") as tmp_dir:
            rows = self._run_executor(tmp_dir, run_turn_side_effect=fake_turn)

        self.assertEqual(calls, 2)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["input_tokens"], 550)
        self.assertEqual(row["output_tokens"], 150)
        self.assertEqual(row["cached_tokens"], 100)
        self.assertEqual(row["tokens"], 700)
        self.assertEqual(measured_tokens([row]), 700)

    def test_partial_token_usage_omits_none_fields_and_falls_back_in_measured_tokens(self) -> None:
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

        with tempfile.TemporaryDirectory(prefix="sandbox_token_test_") as tmp_dir:
            rows = self._run_executor(tmp_dir, run_turn_side_effect=fake_turn)

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["input_tokens"], 210)
        self.assertEqual(row["output_tokens"], 90)
        self.assertNotIn("cached_tokens", row)
        self.assertNotIn("tokens", row)
        self.assertEqual(measured_tokens([row]), 300)

    def test_zero_token_counts_are_recorded_and_preserved_by_measured_tokens(self) -> None:
        def fake_turn(_cmd: list[str], **kwargs: Any) -> TurnResult:
            notes_path = kwargs["watch_path"]
            os.makedirs(os.path.dirname(notes_path), exist_ok=True)
            with open(notes_path, "w", encoding="utf-8") as handle:
                handle.write(VALID_NOTES)
            return TurnResult(
                returncode=0,
                elapsed_seconds=1.0,
                token_usage=TokenUsage(input_tokens=0, output_tokens=0, cached_tokens=0, total_tokens=0),
            )

        with tempfile.TemporaryDirectory(prefix="sandbox_token_test_") as tmp_dir:
            rows = self._run_executor(tmp_dir, run_turn_side_effect=fake_turn)

        self.assertEqual(len(rows), 1)
        row = rows[0]
        for key in _TOKEN_ROW_KEYS:
            self.assertEqual(row[key], 0)
        self.assertEqual(measured_tokens([row]), 0)

    def test_absent_token_usage_omits_all_token_keys(self) -> None:
        def fake_turn(_cmd: list[str], **kwargs: Any) -> TurnResult:
            notes_path = kwargs["watch_path"]
            os.makedirs(os.path.dirname(notes_path), exist_ok=True)
            with open(notes_path, "w", encoding="utf-8") as handle:
                handle.write(VALID_NOTES)
            return TurnResult(returncode=0, elapsed_seconds=1.5, token_usage=None)

        with tempfile.TemporaryDirectory(prefix="sandbox_token_test_") as tmp_dir:
            rows = self._run_executor(tmp_dir, run_turn_side_effect=fake_turn)

        self.assertEqual(len(rows), 1)
        row = rows[0]
        for key in _TOKEN_ROW_KEYS:
            self.assertNotIn(key, row)
        self.assertIsNone(measured_tokens([row]))

    def test_non_token_usage_mock_attribute_is_ignored_safely(self) -> None:
        mocked_outcome = MagicMock()
        mocked_outcome.first = TurnResult(returncode=0, stdout="OK", stderr="")
        mocked_outcome.report = None
        mocked_outcome.breach = None
        mocked_outcome.follow_up = None
        mocked_outcome.budget_failure = None
        mocked_outcome.token_usage = MagicMock()

        with tempfile.TemporaryDirectory(prefix="sandbox_token_test_") as tmp_dir:
            rows = self._run_executor(tmp_dir, supervise_return=mocked_outcome)

        self.assertEqual(len(rows), 1)
        row = rows[0]
        for key in _TOKEN_ROW_KEYS:
            self.assertNotIn(key, row)
        self.assertIsNone(measured_tokens([row]))

    def test_recording_token_telemetry_preserves_append_only_ledger_prefix(self) -> None:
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

        with tempfile.TemporaryDirectory(prefix="sandbox_token_test_") as tmp_dir:
            ledger_dir = os.path.join(tmp_dir, "holon-knowledge/ledger")
            os.makedirs(ledger_dir, exist_ok=True)
            ledger_path = os.path.join(ledger_dir, "executions.jsonl")
            with open(ledger_path, "w", encoding="utf-8") as handle:
                handle.write(historical_line + "\n")

            self._run_executor(tmp_dir, supervise_return=outcome)

            with open(ledger_path, encoding="utf-8") as handle:
                lines = handle.read().splitlines()

            merged = _summary_rows(tmp_dir)

        self.assertEqual(lines[0], historical_line)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["execution_id"], "E-000-HIST")
        self.assertEqual(merged[1]["tokens"], 42)
        self.assertEqual(merged[1]["input_tokens"], 30)
        self.assertEqual(merged[1]["output_tokens"], 12)
        self.assertEqual(merged[1]["cached_tokens"], 5)

    def test_multi_turn_execution_records_aggregated_tool_call_stats(self) -> None:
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

        with tempfile.TemporaryDirectory(prefix="sandbox_tool_call_test_") as tmp_dir:
            rows = self._run_executor(tmp_dir, run_turn_side_effect=fake_turn)

        self.assertEqual(calls, 2)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["tokens"], 375)
        self.assertEqual(row["tool_call_count"], 10)
        self.assertEqual(row["tool_call_failure_count"], 3)

    def test_partial_tool_call_stats_omits_none_field(self) -> None:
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

        with tempfile.TemporaryDirectory(prefix="sandbox_tool_call_test_") as tmp_dir:
            rows = self._run_executor(tmp_dir, run_turn_side_effect=fake_turn)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["tool_call_count"], 4)
        self.assertNotIn("tool_call_failure_count", rows[0])

    def test_zero_tool_call_counts_are_recorded_as_zero(self) -> None:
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

        with tempfile.TemporaryDirectory(prefix="sandbox_tool_call_test_") as tmp_dir:
            rows = self._run_executor(tmp_dir, run_turn_side_effect=fake_turn)

        self.assertEqual(len(rows), 1)
        for key in _TOOL_CALL_ROW_KEYS:
            self.assertEqual(rows[0][key], 0)

    def test_absent_tool_call_stats_omits_tool_call_keys(self) -> None:
        def fake_turn(_cmd: list[str], **kwargs: Any) -> TurnResult:
            notes_path = kwargs["watch_path"]
            os.makedirs(os.path.dirname(notes_path), exist_ok=True)
            with open(notes_path, "w", encoding="utf-8") as handle:
                handle.write(VALID_NOTES)
            return TurnResult(returncode=0, elapsed_seconds=1.5, tool_call_stats=None)

        with tempfile.TemporaryDirectory(prefix="sandbox_tool_call_test_") as tmp_dir:
            rows = self._run_executor(tmp_dir, run_turn_side_effect=fake_turn)

        self.assertEqual(len(rows), 1)
        for key in _TOOL_CALL_ROW_KEYS:
            self.assertNotIn(key, rows[0])

    def test_non_tool_call_stats_mock_attribute_is_ignored_safely(self) -> None:
        mocked_outcome = MagicMock()
        mocked_outcome.first = TurnResult(returncode=0, stdout="OK", stderr="")
        mocked_outcome.report = None
        mocked_outcome.breach = None
        mocked_outcome.follow_up = None
        mocked_outcome.budget_failure = None
        mocked_outcome.token_usage = None
        mocked_outcome.tool_call_stats = MagicMock()

        with tempfile.TemporaryDirectory(prefix="sandbox_tool_call_test_") as tmp_dir:
            rows = self._run_executor(tmp_dir, supervise_return=mocked_outcome)

        self.assertEqual(len(rows), 1)
        for key in _TOOL_CALL_ROW_KEYS:
            self.assertNotIn(key, rows[0])

    def test_recording_tool_call_telemetry_preserves_append_only_ledger_prefix(self) -> None:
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

        with tempfile.TemporaryDirectory(prefix="sandbox_tool_call_test_") as tmp_dir:
            ledger_dir = os.path.join(tmp_dir, "holon-knowledge/ledger")
            os.makedirs(ledger_dir, exist_ok=True)
            ledger_path = os.path.join(ledger_dir, "executions.jsonl")
            with open(ledger_path, "w", encoding="utf-8") as handle:
                handle.write(historical_line + "\n")

            self._run_executor(tmp_dir, supervise_return=outcome)

            with open(ledger_path, encoding="utf-8") as handle:
                lines = handle.read().splitlines()

            merged = _summary_rows(tmp_dir)

        self.assertEqual(lines[0], historical_line)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["execution_id"], "E-000-HIST")
        self.assertEqual(merged[1]["tool_call_count"], 5)
        self.assertEqual(merged[1]["tool_call_failure_count"], 1)


class TestTurnToolCallTelemetry(unittest.TestCase):
    def test_parse_tool_call_stats_json_and_containers(self) -> None:
        cases = [
            ('{"tool_call_count":8,"tool_call_failure_count":2}', ToolCallStats(8, 2)),
            ('{"tool_call_stats":{"tool_calls":5,"tool_call_failures":1}}', ToolCallStats(5, 1)),
            ('{"tool_stats":{"toolCallCount":6,"failed_tool_calls":0}}', ToolCallStats(6, 0)),
            ('{"stats":{"num_tool_calls":4,"toolErrors":2}}', ToolCallStats(4, 2)),
            ('{"telemetry":{"toolCalls":9,"failedToolCalls":3}}', ToolCallStats(9, 3)),
            ('{"metrics":{"tool_call_count":7,"toolCallFailures":1}}', ToolCallStats(7, 1)),
            ('{"usage":{"input_tokens":100,"tool_call_count":3,"tool_errors":1}}', ToolCallStats(3, 1)),
            ('INFO runner: {"summary":{"tool_calls":2,"toolCallFailureCount":0}}', ToolCallStats(2, 0)),
        ]
        for line, expected in cases:
            with self.subTest(line=line):
                self.assertEqual(parse_tool_call_stats(line), expected)

    def test_parse_tool_call_stats_kv_partial_zero_and_latest_wins(self) -> None:
        self.assertEqual(
            parse_tool_call_stats("", "summary tool_call_count=11 tool_call_failure_count=2"),
            ToolCallStats(tool_call_count=11, tool_call_failure_count=2),
        )
        self.assertEqual(
            parse_tool_call_stats("metrics: tool_calls: 4, failed_tool_calls: 0"),
            ToolCallStats(tool_call_count=4, tool_call_failure_count=0),
        )
        self.assertEqual(
            parse_tool_call_stats('{"tool_call_count":0}'),
            ToolCallStats(tool_call_count=0, tool_call_failure_count=None),
        )
        self.assertEqual(
            parse_tool_call_stats("tool_errors=0"),
            ToolCallStats(tool_call_count=None, tool_call_failure_count=0),
        )

        stdout = (
            '{"tool_call_count":2,"tool_call_failure_count":1}\n{"tool_call_count":5,"tool_call_failure_count":2}\n'
        )
        stderr = "tool_call_count=9 tool_call_failure_count=3\n"
        self.assertEqual(
            parse_tool_call_stats(stdout, stderr),
            ToolCallStats(tool_call_count=9, tool_call_failure_count=3),
        )
        self.assertEqual(
            parse_tool_call_stats(stdout, "non-telemetry log line\n"),
            ToolCallStats(tool_call_count=5, tool_call_failure_count=2),
        )

    def test_parse_tool_call_stats_absent_malformed_and_arrays_return_none(self) -> None:
        malformed_samples = [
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
        ]
        for sample in malformed_samples:
            with self.subTest(sample=sample):
                self.assertIsNone(parse_tool_call_stats(sample))

    def test_aggregate_and_authoring_outcome_tool_call_stats(self) -> None:
        self.assertIsNone(AuthoringOutcome().tool_call_stats)
        self.assertIsNone(aggregate_tool_call_stats([None, ToolCallStats()]))

        multi = AuthoringOutcome(
            turns=[
                TurnResult(returncode=0, tool_call_stats=ToolCallStats(tool_call_count=5, tool_call_failure_count=1)),
                TurnResult(returncode=0, tool_call_stats=ToolCallStats(tool_call_count=3, tool_call_failure_count=2)),
            ]
        )
        self.assertEqual(multi.tool_call_stats, ToolCallStats(tool_call_count=8, tool_call_failure_count=3))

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
        self.assertEqual(mixed.tool_call_stats, ToolCallStats(tool_call_count=0, tool_call_failure_count=None))


if __name__ == "__main__":
    unittest.main()
