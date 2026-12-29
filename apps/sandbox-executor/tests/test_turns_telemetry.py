from __future__ import annotations

import io
import json
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor import turn_telemetry
from sandbox_executor.artefacts import EXECUTION_SPEC
from sandbox_executor.budgets import StageTimer, TurnBudgets
from sandbox_executor.flow_observability import build_turn_record
from sandbox_executor.turns import (
    AuthoringOutcome,
    TokenUsage,
    ToolCallStats,
    TurnResult,
    aggregate_token_usage,
    aggregate_tool_call_stats,
    parse_token_usage,
    parse_tool_call_stats,
    run_turn,
    supervise_authoring_turn,
)

from tests.test_turn_supervisor import CHILD_PID, FakeClock, Harness, TickStream


def _fake_proc(stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        stdout=io.BytesIO(stdout),
        stderr=io.BytesIO(stderr),
        returncode=returncode,
        poll=lambda: returncode,
        wait=lambda: returncode,
        pid=CHILD_PID,
    )


class TestTurnTokenAndTimingTelemetry:
    def test_turn_result_backward_compatibility_and_frozen_token_usage(self) -> None:
        minimal = TurnResult(returncode=0)
        assert minimal.token_usage is None
        assert minimal.tool_call_stats is None
        assert minimal.elapsed_seconds == 0.0
        assert not minimal.truncated

        positional = TurnResult(0, "out", "err", None, 4.5, "max_tokens", ("sleep 5",))
        assert positional.token_usage is None
        assert positional.tool_call_stats is None
        assert positional.elapsed_seconds == 4.5
        assert positional.truncated
        assert positional.background_commands == ("sleep 5",)

        usage = TokenUsage(input_tokens=10, output_tokens=5)
        with pytest.raises(FrozenInstanceError):
            usage.input_tokens = 20  # type: ignore[misc]

        stats = ToolCallStats(tool_call_count=3, tool_call_failure_count=1)
        with pytest.raises(FrozenInstanceError):
            stats.tool_call_count = 4  # type: ignore[misc]

    def test_turns_reexports_turn_telemetry_symbols(self) -> None:
        assert TokenUsage is turn_telemetry.TokenUsage
        assert ToolCallStats is turn_telemetry.ToolCallStats
        assert parse_token_usage is turn_telemetry.parse_token_usage
        assert aggregate_token_usage is turn_telemetry.aggregate_token_usage
        assert parse_tool_call_stats is turn_telemetry.parse_tool_call_stats
        assert aggregate_tool_call_stats is turn_telemetry.aggregate_tool_call_stats

    def test_parse_token_usage_jsonl_nested_usage(self) -> None:
        stdout = (
            '{"type":"assistant","message":"working"}\n'
            '{"type":"result","usage":{"input_tokens":1200,"output_tokens":350,'
            '"cache_read_input_tokens":800,"total_tokens":2350}}\n'
        )
        assert parse_token_usage(stdout) == TokenUsage(
            input_tokens=1200,
            output_tokens=350,
            cached_tokens=800,
            total_tokens=2350,
        )

    def test_parse_token_usage_alternative_schemas_and_summary_lines(self) -> None:
        openai_line = (
            '{"token_usage":{"prompt_tokens":400,"completion_tokens":120,"cached_tokens":50,"total_tokens":520}}'
        )
        assert parse_token_usage(openai_line) == TokenUsage(
            input_tokens=400,
            output_tokens=120,
            cached_tokens=50,
            total_tokens=520,
        )

        gemini_line = (
            '{"usageMetadata":{"promptTokenCount":900,"candidatesTokenCount":210,'
            '"cachedContentTokenCount":300,"totalTokenCount":1110}}'
        )
        assert parse_token_usage(gemini_line) == TokenUsage(
            input_tokens=900,
            output_tokens=210,
            cached_tokens=300,
            total_tokens=1110,
        )

        embedded_line = 'INFO runner: {"usage_metadata":{"prompt_token_count":70,"candidates_token_count":30}}'
        assert parse_token_usage(embedded_line) == TokenUsage(
            input_tokens=70,
            output_tokens=30,
            cached_tokens=None,
            total_tokens=None,
        )

        kv_summary = "tokens input_tokens=120 output_tokens=45 cached_tokens=30 total_tokens=165"
        assert parse_token_usage("", kv_summary) == TokenUsage(
            input_tokens=120,
            output_tokens=45,
            cached_tokens=30,
            total_tokens=165,
        )

        colon_summary = "summary: prompt_tokens: 80, completion_tokens: 20"
        assert parse_token_usage(colon_summary) == TokenUsage(
            input_tokens=80,
            output_tokens=20,
            cached_tokens=None,
            total_tokens=None,
        )

    def test_parse_token_usage_partial_fields_and_zero_preserved(self) -> None:
        partial = '{"usage":{"input_tokens":50,"output_tokens":0}}'
        assert parse_token_usage(partial) == TokenUsage(
            input_tokens=50,
            output_tokens=0,
            cached_tokens=None,
            total_tokens=None,
        )

    def test_parse_token_usage_maps_agy_cache_read_tokens(self) -> None:
        agy_usage = '{"usage":{"input_tokens":19195,"output_tokens":21,"cache_read_tokens":0,"total_tokens":19216}}'
        assert parse_token_usage(agy_usage) == TokenUsage(
            input_tokens=19195,
            output_tokens=21,
            cached_tokens=0,
            total_tokens=19216,
        )

    def test_parse_token_usage_latest_record_wins_across_streams(self) -> None:
        stdout = '{"usage":{"input_tokens":10,"output_tokens":5}}\n{"usage":{"input_tokens":25,"output_tokens":15}}\n'
        stderr = "input_tokens=40 output_tokens=20 total_tokens=60\n"
        assert parse_token_usage(stdout, stderr) == TokenUsage(
            input_tokens=40,
            output_tokens=20,
            cached_tokens=None,
            total_tokens=60,
        )
        assert parse_token_usage(stdout, "non-usage warning line\n") == TokenUsage(
            input_tokens=25,
            output_tokens=15,
            cached_tokens=None,
            total_tokens=None,
        )

    @pytest.mark.parametrize(
        "sample",
        [
            "",
            "plain prose mentioning input_tokens and total_tokens without counts",
            '{"usage":{"input_tokens":120',
            '{"usage":{}}',
            '{"usage":{"input_tokens":-5,"output_tokens":-1}}',
            '{"usage":{"input_tokens":true,"output_tokens":false}}',
            '{"usage":{"input_tokens":"120","output_tokens":"45"}}',
            '{"usage":{"input_tokens":12.5}}',
            "input_tokens=-10 output_tokens=true total_tokens=12.5",
            'input_tokens="120" output_tokens=abc',
        ],
    )
    def test_parse_token_usage_absent_and_malformed_returns_none(self, sample: str) -> None:
        assert parse_token_usage(sample) is None

    def test_run_turn_populates_token_usage_and_monotonic_elapsed(self) -> None:
        clock = FakeClock()
        clock.now = 100.0
        stdout = (
            b'{"type":"assistant","text":"done"}\n'
            b'{"usage":{"input_tokens":300,"output_tokens":75,"cached_tokens":100,"total_tokens":375}}\n'
        )
        proc = _fake_proc(stdout=stdout)

        def fake_popen(_cmd: list[str], **_kwargs: object) -> SimpleNamespace:
            clock.now += 12.25
            return proc

        result = run_turn(
            ["agent"],
            popen_factory=fake_popen,
            clock=clock,
            sleeper=lambda _: None,
            tool_sampler=None,
            child_lister=None,
        )

        assert result.returncode == 0
        assert result.token_usage == TokenUsage(
            input_tokens=300,
            output_tokens=75,
            cached_tokens=100,
            total_tokens=375,
        )
        assert result.elapsed_seconds == pytest.approx(12.25)

    def test_run_turn_absent_or_malformed_tokens_still_records_elapsed(self) -> None:
        clock = FakeClock()
        clock.now = 50.0
        proc = _fake_proc(stdout=b'{"usage":{"input_tokens":true}}\n', stderr=b"plain log\n")

        def fake_popen(_cmd: list[str], **_kwargs: object) -> SimpleNamespace:
            clock.now += 3.5
            return proc

        result = run_turn(
            ["agent"],
            popen_factory=fake_popen,
            clock=clock,
            sleeper=lambda _: None,
            tool_sampler=None,
            child_lister=None,
        )

        assert result.returncode == 0
        assert result.token_usage is None
        assert result.elapsed_seconds == pytest.approx(3.5)

    def test_run_turn_records_elapsed_on_budget_breach_and_spawn_oserror(self) -> None:
        stream = TickStream()
        h = Harness(exit_at=None, stdout=stream)
        h.on_tick = lambda now: stream.feed(b'{"usage":{"input_tokens":50,"output_tokens":10}}\n') if now == 1 else None
        result = h.run(turn=60, stall=30)
        assert result.breach is not None
        assert result.elapsed_seconds >= 30.0
        assert result.elapsed_seconds == pytest.approx(h.clock.now)
        assert result.token_usage == TokenUsage(input_tokens=50, output_tokens=10)

        clock = FakeClock()
        clock.now = 20.0

        def failing_popen(_cmd: list[str], **_kwargs: object) -> SimpleNamespace:
            clock.now += 2.75
            raise OSError("missing binary")

        spawn_failed = run_turn(
            ["missing-agent"],
            popen_factory=failing_popen,
            clock=clock,
            sleeper=lambda _: None,
            tool_sampler=None,
            child_lister=None,
        )
        assert spawn_failed.returncode == 127
        assert spawn_failed.token_usage is None
        assert spawn_failed.elapsed_seconds == pytest.approx(2.75)

        times = iter([10.0, 8.0])

        def backward_popen(_cmd: list[str], **_kwargs: object) -> SimpleNamespace:
            raise OSError("boom")

        clamped = run_turn(
            ["missing-agent"],
            popen_factory=backward_popen,
            clock=lambda: next(times),
            sleeper=lambda _: None,
            tool_sampler=None,
            child_lister=None,
        )
        assert clamped.elapsed_seconds == 0.0

    def test_authoring_outcome_empty_and_tokenless_turns(self) -> None:
        empty = AuthoringOutcome()
        assert empty.token_usage is None
        assert empty.elapsed_seconds == 0.0

        single = AuthoringOutcome(turns=[TurnResult(returncode=0, elapsed_seconds=4.5, token_usage=None)])
        assert single.token_usage is None
        assert single.elapsed_seconds == pytest.approx(4.5)

        multi = AuthoringOutcome(
            turns=[
                TurnResult(returncode=0, elapsed_seconds=3.25, token_usage=None),
                TurnResult(returncode=0, elapsed_seconds=-2.0, token_usage=TokenUsage()),
                TurnResult(returncode=0, elapsed_seconds=1.75, token_usage=None),
            ]
        )
        assert multi.token_usage is None
        assert multi.elapsed_seconds == pytest.approx(5.0)

    def test_authoring_outcome_aggregates_multi_turn_and_mixed_token_usage(self) -> None:
        multi = AuthoringOutcome(
            turns=[
                TurnResult(
                    returncode=0,
                    elapsed_seconds=10.5,
                    token_usage=TokenUsage(input_tokens=120, output_tokens=30, cached_tokens=40, total_tokens=150),
                ),
                TurnResult(
                    returncode=0,
                    elapsed_seconds=4.25,
                    token_usage=TokenUsage(input_tokens=80, output_tokens=20, cached_tokens=10, total_tokens=100),
                ),
            ]
        )
        assert multi.token_usage == TokenUsage(
            input_tokens=200,
            output_tokens=50,
            cached_tokens=50,
            total_tokens=250,
        )
        assert multi.elapsed_seconds == pytest.approx(14.75)

        mixed = AuthoringOutcome(
            turns=[
                TurnResult(
                    returncode=0,
                    elapsed_seconds=2.0,
                    token_usage=TokenUsage(input_tokens=0, output_tokens=15, cached_tokens=None, total_tokens=None),
                ),
                TurnResult(returncode=0, elapsed_seconds=1.5, token_usage=None),
                TurnResult(
                    returncode=0,
                    elapsed_seconds=0.5,
                    token_usage=TokenUsage(input_tokens=0, output_tokens=None, cached_tokens=0, total_tokens=None),
                ),
            ]
        )
        assert mixed.token_usage == TokenUsage(
            input_tokens=0,
            output_tokens=15,
            cached_tokens=0,
            total_tokens=None,
        )
        assert mixed.elapsed_seconds == pytest.approx(4.0)
        assert aggregate_token_usage([None, TokenUsage()]) is None

    def test_parse_token_usage_maps_cache_creation_to_cache_write_tokens(self) -> None:
        line = '{"type":"result","usage":{"input_tokens":2,"cache_creation_input_tokens":10929,"output_tokens":4}}'
        assert parse_token_usage(line) == TokenUsage(input_tokens=2, output_tokens=4, cache_write_tokens=10929)

    def test_aggregate_token_usage_sums_cache_write_tokens(self) -> None:
        summed = aggregate_token_usage(
            [TokenUsage(input_tokens=1, cache_write_tokens=5), None, TokenUsage(input_tokens=2, cache_write_tokens=7)]
        )
        assert summed == TokenUsage(input_tokens=3, cache_write_tokens=12)
        without_writes = aggregate_token_usage([TokenUsage(input_tokens=1), TokenUsage(output_tokens=2)])
        assert without_writes is not None
        assert without_writes.cache_write_tokens is None

    def test_token_usage_positional_construction_keeps_field_order(self) -> None:
        assert TokenUsage(1, 2, 3, 6) == TokenUsage(input_tokens=1, output_tokens=2, cached_tokens=3, total_tokens=6)
        assert TokenUsage(1, 2, 3, 6).cache_write_tokens is None

    def test_supervise_authoring_turn_aggregates_tokens_and_elapsed_across_followup(self, tmp_path: Path) -> None:
        notes_rel = "executions/E-1.md"
        notes_path = tmp_path / notes_rel
        notes_path.parent.mkdir(parents=True, exist_ok=True)
        calls = 0

        def fake_run(_cmd: list[str], **_kwargs: object) -> TurnResult:
            nonlocal calls
            calls += 1
            if calls == 1:
                notes_path.write_text("# Execution Record: E-1\n\n## Summary\nPartial\n", encoding="utf-8")
                return TurnResult(
                    returncode=0,
                    elapsed_seconds=11.0,
                    token_usage=TokenUsage(input_tokens=500, output_tokens=120, cached_tokens=50, total_tokens=620),
                )
            notes_path.write_text(
                "# Execution Record: E-1\n\n## Summary\nDone\n\n## Actual Metrics\n"
                "| metric | value |\n| --- | --- |\n| success_actual | 1.0 |\n\n"
                "## Steps Executed\n- Step 1\n\n## Tests Run\n- pytest\n",
                encoding="utf-8",
            )
            return TurnResult(
                returncode=0,
                elapsed_seconds=3.5,
                token_usage=TokenUsage(input_tokens=100, output_tokens=40, cached_tokens=25, total_tokens=140),
            )

        clock = FakeClock()
        outcome = supervise_authoring_turn(
            lambda text: ["agent", text],
            "initial prompt",
            artefact_path=str(notes_path),
            artefact_rel=notes_rel,
            spec=EXECUTION_SPEC,
            stage="execute",
            turn_budgets=TurnBudgets(turn_seconds=60.0, stall_seconds=30.0),
            stage_timer=StageTimer("execute", 300.0, clock=clock),
            run=fake_run,
        )

        assert outcome.follow_up == "reprompt"
        assert len(outcome.turns) == 2
        assert outcome.token_usage == TokenUsage(
            input_tokens=600,
            output_tokens=160,
            cached_tokens=75,
            total_tokens=760,
        )
        assert outcome.elapsed_seconds == pytest.approx(14.5)

    def test_run_turn_tool_call_stats_populated_absent_breach_and_oserror(self) -> None:
        clock = FakeClock()
        stdout = b'{"usage":{"input_tokens":50},"tool_call_stats":{"tool_call_count":6,"tool_call_failure_count":1}}\n'
        proc = _fake_proc(stdout=stdout)
        result = run_turn(
            ["agent"],
            popen_factory=lambda _cmd, **_kw: proc,
            clock=clock,
            sleeper=lambda _: None,
            tool_sampler=None,
            child_lister=None,
        )
        assert result.tool_call_stats == ToolCallStats(tool_call_count=6, tool_call_failure_count=1)

        absent_proc = _fake_proc(stdout=b'{"tool_calls":[{"name":"read_file"}]}\n', stderr=b"plain\n")
        absent = run_turn(
            ["agent"],
            popen_factory=lambda _cmd, **_kw: absent_proc,
            clock=clock,
            sleeper=lambda _: None,
            tool_sampler=None,
            child_lister=None,
        )
        assert absent.tool_call_stats is None

        stream = TickStream()
        h = Harness(exit_at=None, stdout=stream)
        payload = b'{"tool_call_count":4,"tool_call_failure_count":1}\n'
        h.on_tick = lambda now: stream.feed(payload) if now == 1 else None
        breached = h.run(turn=60, stall=30)
        assert breached.breach is not None
        assert breached.tool_call_stats == ToolCallStats(tool_call_count=4, tool_call_failure_count=1)

        def failing_popen(_cmd: list[str], **_kw: object) -> SimpleNamespace:
            raise OSError("missing binary")

        spawn_failed = run_turn(
            ["missing-agent"],
            popen_factory=failing_popen,
            clock=clock,
            sleeper=lambda _: None,
            tool_sampler=None,
            child_lister=None,
        )
        assert spawn_failed.returncode == 127
        assert spawn_failed.tool_call_stats is None

    def test_supervise_authoring_turn_aggregates_tool_call_stats_across_followup(self, tmp_path: Path) -> None:
        notes_rel = "executions/E-2.md"
        notes_path = tmp_path / notes_rel
        notes_path.parent.mkdir(parents=True, exist_ok=True)
        calls = 0

        def fake_run(_cmd: list[str], **_kwargs: object) -> TurnResult:
            nonlocal calls
            calls += 1
            if calls == 1:
                notes_path.write_text("# Execution Record: E-2\n\n## Summary\nPartial\n", encoding="utf-8")
                return TurnResult(
                    returncode=0,
                    elapsed_seconds=9.0,
                    tool_call_stats=ToolCallStats(tool_call_count=7, tool_call_failure_count=2),
                )
            notes_path.write_text(
                "# Execution Record: E-2\n\n## Summary\nDone\n\n## Actual Metrics\n"
                "| metric | value |\n| --- | --- |\n| success_actual | 1.0 |\n\n"
                "## Steps Executed\n- Step 1\n\n## Tests Run\n- pytest\n",
                encoding="utf-8",
            )
            return TurnResult(
                returncode=0,
                elapsed_seconds=2.0,
                tool_call_stats=ToolCallStats(tool_call_count=3, tool_call_failure_count=0),
            )

        outcome = supervise_authoring_turn(
            lambda text: ["agent", text],
            "initial prompt",
            artefact_path=str(notes_path),
            artefact_rel=notes_rel,
            spec=EXECUTION_SPEC,
            stage="execute",
            turn_budgets=TurnBudgets(turn_seconds=60.0, stall_seconds=30.0),
            stage_timer=StageTimer("execute", 300.0, clock=FakeClock()),
            run=fake_run,
        )

        assert outcome.follow_up == "reprompt"
        assert outcome.tool_call_stats == ToolCallStats(tool_call_count=10, tool_call_failure_count=2)


AGY_STREAM_STDOUT = (
    b'{"event":"init","init":{"conversation_id":"c-1"}}\n'
    b'{"event":"step_update","step_update":{"state":"ACTIVE","step_type":"agent_response","text_delta":"OK"}}\n'
    b'{"event":"result","result":{"conversation_id":"c-1","status":"SUCCESS","response":"OK\\n",'
    b'"duration_seconds":3.29,"num_turns":1,"usage":{"input_tokens":19195,"output_tokens":21,'
    b'"thinking_tokens":19,"cache_read_tokens":7,"total_tokens":19216}}}\n'
)
AGY_ERROR_STDOUT = (
    b'{"event":"result","result":{"status":"ERROR","response":"","usage":{},'
    b'"error":"error: invalid model selection"}}\n'
)


def _run_turn_with_output(stdout: bytes, stderr: bytes = b"", returncode: int = 0) -> TurnResult:
    proc = _fake_proc(stdout=stdout, stderr=stderr, returncode=returncode)
    return run_turn(
        ["agy"],
        popen_factory=lambda _cmd, **_kwargs: proc,
        clock=FakeClock(),
        sleeper=lambda _: None,
        tool_sampler=None,
        child_lister=None,
    )


AGY_STREAM_WITH_TOOLS_STDOUT = (
    b'{"event":"init","init":{"conversation_id":"c-2"}}\n'
    b'{"event":"step_update","step_update":{"step_index":0,"state":"ACTIVE","step_type":"tool_call"}}\n'
    b'{"event":"step_update","step_update":{"step_index":0,"state":"DONE","step_type":"tool_call"}}\n'
    b'{"event":"step_update","step_update":{"step_index":1,"state":"ACTIVE","step_type":"command_execution"}}\n'
    b'{"event":"step_update","step_update":{"step_index":1,"state":"ERROR","step_type":"command_execution"}}\n'
    b'{"event":"step_update","step_update":{"step_index":2,"state":"ACTIVE","step_type":"agent_response",'
    b'"text_delta":"Done"}}\n'
    b'{"event":"result","result":{"conversation_id":"c-2","status":"SUCCESS","response":"Done\\n",'
    b'"duration_seconds":1.2,"num_turns":1,"usage":{"input_tokens":50,"output_tokens":10,"total_tokens":60}}}\n'
)


class TestRunTurnAgyStreamDecoding:
    def test_agy_stream_json_yields_plain_text_and_token_usage(self) -> None:
        result = _run_turn_with_output(AGY_STREAM_STDOUT)
        assert result.stdout == "OK\n"
        assert result.token_usage == TokenUsage(
            input_tokens=19195,
            output_tokens=21,
            cached_tokens=7,
            total_tokens=19216,
        )
        assert result.tool_call_stats is None

    def test_agy_stream_json_populates_live_tool_call_stats(self) -> None:
        result = _run_turn_with_output(AGY_STREAM_WITH_TOOLS_STDOUT)
        assert result.stdout == "Done\n"
        assert result.tool_call_stats == ToolCallStats(tool_call_count=2, tool_call_failure_count=1)

    def test_agy_error_result_is_appended_to_stderr_once(self) -> None:
        appended = _run_turn_with_output(AGY_ERROR_STDOUT, stderr=b"startup log", returncode=1)
        assert appended.stdout == ""
        assert appended.stderr == "startup log\nerror: invalid model selection"

        already_present = _run_turn_with_output(
            AGY_ERROR_STDOUT, stderr=b"error: invalid model selection\n", returncode=1
        )
        assert already_present.stderr == "error: invalid model selection\n"

    def test_plain_text_stdout_passes_through_with_existing_token_parsing(self) -> None:
        plain = _run_turn_with_output(b"plain answer\n  with spacing  \n")
        assert plain.stdout == "plain answer\n  with spacing  \n"
        assert plain.token_usage is None

        jsonl = b'{"type":"result","usage":{"input_tokens":30,"output_tokens":4}}\n'
        other_runner = _run_turn_with_output(jsonl)
        assert other_runner.stdout == jsonl.decode()
        assert other_runner.token_usage == TokenUsage(input_tokens=30, output_tokens=4)


CLAUDE_RESULT_STDOUT = (
    b'{"type":"result","subtype":"success","is_error":false,"result":"OK","stop_reason":"end_turn",'
    b'"num_turns":1,"usage":{"input_tokens":2,"cache_creation_input_tokens":10929,"cache_read_input_tokens":11950,'
    b'"output_tokens":4},"modelUsage":{"claude-haiku-5-5":{"inputTokens":2,"outputTokens":4,'
    b'"cacheReadInputTokens":11950,"cacheCreationInputTokens":10929}}}\n'
)
CLAUDE_LIMIT_STDOUT = (
    b'{"type":"result","subtype":"success","is_error":true,"result":"Claude AI usage limit reached|1765000000"}\n'
)


class TestRunTurnClaudeJsonDecoding:
    def test_claude_json_result_yields_plain_text_usage_and_stop_reason(self) -> None:
        result = _run_turn_with_output(CLAUDE_RESULT_STDOUT)
        assert result.stdout == "OK"
        assert result.stop_reason == "end_turn"
        assert result.token_usage == TokenUsage(
            input_tokens=2,
            output_tokens=4,
            cached_tokens=11950,
            total_tokens=22885,
            cache_write_tokens=10929,
        )

    def test_claude_error_result_stays_in_stdout_and_is_appended_to_stderr_once(self) -> None:
        appended = _run_turn_with_output(CLAUDE_LIMIT_STDOUT, stderr=b"startup log", returncode=1)
        assert appended.returncode == 1
        assert appended.stdout == "Claude AI usage limit reached|1765000000"
        assert appended.stderr == "startup log\nClaude AI usage limit reached|1765000000"

        already_present = _run_turn_with_output(
            CLAUDE_LIMIT_STDOUT, stderr=b"Claude AI usage limit reached|1765000000\n", returncode=1
        )
        assert already_present.stderr == "Claude AI usage limit reached|1765000000\n"

    def test_plain_text_and_agy_stream_keep_existing_decoding(self) -> None:
        plain = _run_turn_with_output(b'plain answer\n{"stop_reason": "max_tokens"}\n')
        assert plain.stdout == 'plain answer\n{"stop_reason": "max_tokens"}\n'
        assert plain.token_usage is None
        assert plain.stop_reason == "max_tokens"

        agy = _run_turn_with_output(AGY_STREAM_STDOUT)
        assert agy.stdout == "OK\n"
        assert agy.token_usage == TokenUsage(input_tokens=19195, output_tokens=21, cached_tokens=7, total_tokens=19216)
        assert agy.stop_reason is None


class TestStreamJsonToolCallStats:
    def test_parse_agy_step_update_stream_counts_and_deduplicates(self) -> None:
        stream = (
            '{"event":"init","init":{"conversation_id":"c-1"}}\n'
            '{"event":"step_update","step_update":{"step_index":0,"state":"ACTIVE","step_type":"tool_call"}}\n'
            '{"event":"step_update","step_update":{"step_index":0,"state":"DONE","step_type":"tool_call"}}\n'
            '{"event":"step_update","step_update":{"step_id":"s-2","state":"ACTIVE","step_type":"mcp_tool_use"}}\n'
            '{"event":"step_update","step_update":{"step_id":"s-2","state":"DONE","step_type":"mcp_tool_use",'
            '"error":{"code":"timeout"}}}\n'
            '{"event":"step_update","step_update":{"state":"ACTIVE","step_type":"tool_use"}}\n'
            '{"event":"step_update","step_update":{"state":"DONE","step_type":"tool_use","returncode":1}}\n'
            '{"event":"step_update","step_update":{"step_type":"function_call"}}\n'
            '{"event":"step_update","step_update":{"step_index":9,"state":"DONE","step_type":"agent_response"}}\n'
        )
        assert parse_tool_call_stats(stream) == ToolCallStats(tool_call_count=4, tool_call_failure_count=2)
        assert parse_tool_call_stats(AGY_STREAM_STDOUT.decode()) is None

    def test_parse_claude_stream_json_tool_use_and_tool_result_blocks(self) -> None:
        stream = (
            '{"type":"assistant","message":{"content":['
            '{"type":"text","text":"checking"},'
            '{"type":"tool_use","id":"t1","name":"Bash"},'
            '{"type":"mcp_tool_use","id":"t2","name":"read"}'
            "]}}\n"
            '{"type":"user","message":{"content":['
            '{"type":"tool_result","tool_use_id":"t1","is_error":false},'
            '{"type":"mcp_tool_result","tool_use_id":"t2","is_error":true}'
            "]}}\n"
            '{"type":"content_block_start","content_block":{"type":"server_tool_use","name":"search"}}\n'
            '{"type":"tool_use","id":"t4","name":"Edit"}\n'
            '{"type":"tool_result","tool_use_id":"t4","is_error":true}\n'
            '{"type":"result","subtype":"success","result":"OK"}\n'
        )
        assert parse_tool_call_stats(stream) == ToolCallStats(tool_call_count=4, tool_call_failure_count=2)

    def test_parse_codex_json_item_completed_tool_events(self) -> None:
        stream = (
            '{"type":"item.completed","item":{"type":"command_execution","status":"completed","exit_code":0}}\n'
            '{"type":"item.completed","item":{"type":"command_execution","status":"completed","exit_code":1}}\n'
            '{"type":"item.completed","item":{"type":"mcp_tool_call","status":"failed"}}\n'
            '{"type":"item.completed","item":{"type":"function_call","error":"boom"}}\n'
            '{"type":"item.completed","item":{"type":"agent_message","text":"done"}}\n'
        )
        assert parse_tool_call_stats(stream) == ToolCallStats(tool_call_count=4, tool_call_failure_count=3)

    def test_explicit_summary_stats_override_stream_json_counts(self) -> None:
        stream = (
            '{"event":"step_update","step_update":{"step_index":0,"state":"DONE","step_type":"tool_call"}}\n'
            '{"type":"item.completed","item":{"type":"command_execution","exit_code":1}}\n'
        )
        summary_json = '{"tool_call_count":12,"tool_call_failure_count":3}\n'
        assert parse_tool_call_stats(stream + summary_json) == ToolCallStats(
            tool_call_count=12, tool_call_failure_count=3
        )
        assert parse_tool_call_stats(stream, "tool_call_count=7 tool_call_failure_count=0\n") == ToolCallStats(
            tool_call_count=7, tool_call_failure_count=0
        )

    def test_parse_and_run_turn_prefer_explicit_agy_result_tool_call_stats(self) -> None:
        stream = (
            '{"event":"init","init":{"conversation_id":"c-3"}}\n'
            '{"event":"step_update","step_update":{"step_index":0,"state":"DONE","step_type":"tool_call"}}\n'
            '{"event":"result","result":{"conversation_id":"c-3","status":"SUCCESS","response":"Done\\n",'
            '"usage":{"input_tokens":10,"output_tokens":5},"tool_call_count":9,"tool_call_failure_count":2}}\n'
        )
        assert parse_tool_call_stats(stream) == ToolCallStats(tool_call_count=9, tool_call_failure_count=2)
        result = _run_turn_with_output(stream.encode())
        assert result.stdout == "Done\n"
        assert result.tool_call_stats == ToolCallStats(tool_call_count=9, tool_call_failure_count=2)

        nested_stream = (
            '{"event":"step_update","step_update":{"step_index":0,"state":"DONE","step_type":"tool_call"}}\n'
            '{"event":"result","result":{"status":"SUCCESS","response":"OK\\n","usage":{},'
            '"tool_call_stats":{"tool_call_count":4,"tool_call_failure_count":1}}}\n'
        )
        assert parse_tool_call_stats(nested_stream) == ToolCallStats(tool_call_count=4, tool_call_failure_count=1)

    def test_run_turn_falls_back_to_decoded_stdout_kv_stats_for_json_envelopes(self) -> None:
        claude_envelope = (
            b'{"type":"result","subtype":"success","is_error":false,'
            b'"result":"done\\ntool_call_count=5 tool_call_failure_count=1\\n","usage":{"input_tokens":2}}\n'
        )
        claude_result = _run_turn_with_output(claude_envelope)
        assert claude_result.stdout == "done\ntool_call_count=5 tool_call_failure_count=1\n"
        assert claude_result.tool_call_stats == ToolCallStats(tool_call_count=5, tool_call_failure_count=1)

        agy_envelope = (
            b'{"event":"result","result":{"status":"SUCCESS",'
            b'"response":"summary tool_call_count=3 tool_call_failure_count=0\\n","usage":{"input_tokens":4}}}\n'
        )
        agy_result = _run_turn_with_output(agy_envelope)
        assert agy_result.stdout == "summary tool_call_count=3 tool_call_failure_count=0\n"
        assert agy_result.tool_call_stats == ToolCallStats(tool_call_count=3, tool_call_failure_count=0)

    def test_parse_claude_stream_json_deduplicates_tool_use_by_id(self) -> None:
        stream = (
            '{"type":"content_block_start","content_block":{"type":"tool_use","id":"t1","name":"Bash"}}\n'
            '{"type":"assistant","message":{"content":['
            '{"type":"tool_use","id":"t1","name":"Bash"},'
            '{"type":"mcp_tool_use","id":"t2","name":"read"}'
            "]}}\n"
            '{"type":"tool_use","id":"t1","name":"Bash"}\n'
            '{"type":"content_block_start","content_block":{"type":"server_tool_use","name":"search"}}\n'
            '{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"t2","is_error":true}]}}\n'
        )
        assert parse_tool_call_stats(stream) == ToolCallStats(tool_call_count=3, tool_call_failure_count=1)

    def test_parse_and_run_turn_agy_1_5_25_stream_json_tool_steps(self) -> None:
        transcript = (
            '{"event":"init","init":{"conversation_id":"c-1525"}}\n'
            '{"event":"step_update","step_update":{"step_index":0,"state":"DONE","step_type":"thinking"}}\n'
            '{"event":"step_update","step_update":{"step_index":1,"state":"ACTIVE","step_type":"tool",'
            '"tool_name":"read_file","tool_info":{"name":"read_file","parameters":{"path":"README.md"}}}}\n'
            '{"event":"step_update","step_update":{"step_index":1,"state":"DONE","step_type":"tool",'
            '"tool_name":"read_file","tool_info":{"name":"read_file","output":"ok","error":"","exit_code":0}}}\n'
            '{"event":"step_update","step_update":{"step_index":2,"state":"ACTIVE","step_type":"tool",'
            '"tool_name":"run_command","tool_info":{"name":"run_command","parameters":{"cmd":"pytest"}}}}\n'
            '{"event":"step_update","step_update":{"step_index":2,"state":"DONE","step_type":"tool",'
            '"tool_name":"run_command","tool_info":{"name":"run_command","exit_code":1,"error":"failed"}}}\n'
            '{"event":"step_update","step_update":{"step_index":3,"state":"ERROR","step_type":"tool",'
            '"tool_name":"edit_file","tool_info":{"name":"edit_file","is_error":true}}}\n'
            '{"event":"step_update","step_update":{"step_index":4,"state":"ACTIVE","step_type":"agent_response",'
            '"text_delta":"Done"}}\n'
            '{"event":"result","result":{"conversation_id":"c-1525","status":"SUCCESS","response":"Done\\n",'
            '"duration_seconds":2.1,"num_turns":1,"usage":{"input_tokens":420,"output_tokens":35,'
            '"cache_read_tokens":100,"total_tokens":455}}}\n'
        )
        expected_stats = ToolCallStats(tool_call_count=3, tool_call_failure_count=2)
        assert parse_tool_call_stats(transcript) == expected_stats
        result = _run_turn_with_output(transcript.encode())
        assert result.stdout == "Done\n"
        assert result.token_usage == TokenUsage(
            input_tokens=420,
            output_tokens=35,
            cached_tokens=100,
            total_tokens=455,
        )
        assert result.tool_call_stats == expected_stats


CACHE_ROW_FIELDS = {"tokens_cached_read", "tokens_cache_write"}


def _cache_counts_on_turn_row(reported_usage: dict[str, int]) -> dict[str, int | str]:
    usage = parse_token_usage(json.dumps({"usage": {"input_tokens": 7, "output_tokens": 3, **reported_usage}}))
    result = TurnResult(returncode=0, elapsed_seconds=1.0, token_usage=usage)
    row = build_turn_record(SimpleNamespace(stage="execute"), result, "", "2026-12-29T09:00:00+00:00")
    return {field: row[field] for field in CACHE_ROW_FIELDS}


@pytest.mark.parametrize(
    ("reported_name", "row_field"),
    [
        ("cache_read_input_tokens", "tokens_cached_read"),
        ("cached_input_tokens", "tokens_cached_read"),
        ("cache_read_tokens", "tokens_cached_read"),
        ("cachedContentTokenCount", "tokens_cached_read"),
        ("cache_creation_input_tokens", "tokens_cache_write"),
        ("cache_write_tokens", "tokens_cache_write"),
    ],
)
@pytest.mark.parametrize("reported_count", [4096, 0])
def test_reported_cache_count_reaches_its_turn_row_field(
    reported_name: str, row_field: str, reported_count: int
) -> None:
    (unreported_field,) = CACHE_ROW_FIELDS - {row_field}
    assert _cache_counts_on_turn_row({reported_name: reported_count}) == {
        row_field: reported_count,
        unreported_field: "not_measured",
    }


def test_usage_without_cache_names_leaves_both_cache_row_fields_not_measured() -> None:
    assert _cache_counts_on_turn_row({}) == dict.fromkeys(CACHE_ROW_FIELDS, "not_measured")
