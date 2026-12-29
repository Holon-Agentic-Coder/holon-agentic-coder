from __future__ import annotations

import io
import json
import string
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sandbox_executor.flow_observability import (
    DEFAULT_LOG_RELPATH,
    NOT_MEASURED,
    TEST_SCOPES,
    TOOL_KINDS,
    TURN_OBSERVABILITY_SCHEMA,
    build_turn_record,
    classify_test_scope,
    classify_tool_kind,
    read_observability_rows,
    record_turn_observability,
    summarise_flow_observability,
)
from sandbox_executor.redaction import REDACTION_MARKER
from sandbox_executor.review_turn_trace import SCOPED_REVIEW, full_suite_refusal
from sandbox_executor.turn_telemetry import TokenUsage
from sandbox_executor.turns import TurnConfig, TurnResult, run_turn

from tests import seeded_secrets


class _FakeClock:
    def __init__(self, times: list[float]) -> None:
        self._times = list(times)
        self._last = times[-1]

    def __call__(self) -> float:
        if self._times:
            self._last = self._times.pop(0)
        return self._last


class _FakeProcess:
    def __init__(self, stdout_bytes: bytes, stderr_bytes: bytes = b"", returncode: int = 0) -> None:
        self.stdout = io.BytesIO(stdout_bytes)
        self.stderr = io.BytesIO(stderr_bytes)
        self.returncode: int | None = returncode
        self.pid = 4242

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode if self.returncode is not None else 0


def test_schema_and_sentinels_declare_all_required_fields() -> None:
    assert NOT_MEASURED == "not_measured"
    assert TURN_OBSERVABILITY_SCHEMA["not_measured_sentinel"] == NOT_MEASURED
    fields = TURN_OBSERVABILITY_SCHEMA["fields"]
    expected = {
        "timestamp_utc",
        "stage",
        "runner",
        "model",
        "model_wait_seconds",
        "tokens_in",
        "tokens_out",
        "tokens_cached_read",
        "tokens_cache_write",
        "tool_calls",
        "edits",
        "test_runs",
        "idle_seconds",
        "wall_seconds",
    }
    assert expected.issubset(fields.keys())
    assert set(TOOL_KINDS) == {"read", "search", "edit", "shell", "test_run"}
    assert set(TEST_SCOPES) == {"targeted", "full_suite"}


def test_tool_kind_and_test_scope_classification() -> None:
    assert classify_tool_kind("read_file") == "read"
    assert classify_tool_kind("grep") == "search"
    assert classify_tool_kind("edit_file") == "edit"
    assert classify_tool_kind("bash", "git status") == "shell"
    assert classify_tool_kind("bash", "uv run pytest apps/sandbox-executor/tests/test_turns.py") == "test_run"
    assert classify_tool_kind("command_execution", "uv run task test") == "test_run"
    assert classify_test_scope("uv run pytest apps/sandbox-executor/tests/test_turns.py") == "targeted"
    assert classify_test_scope("pytest -k test_foo") == "targeted"
    assert classify_test_scope("pytest tests/test_a.py::test_x") == "targeted"
    assert classify_test_scope("uv run task test") == "full_suite"
    assert classify_test_scope("uv run pytest") == "full_suite"


def test_claude_stream_json_extracts_model_wait_tools_edits_tests_and_idle() -> None:
    lines = [
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "model": "claude-sonnet-4-6",
                    "content": [
                        {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "src/a.py"}},
                        {
                            "type": "tool_use",
                            "id": "t2",
                            "name": "edit_file",
                            "input": {"path": "src/a.py", "old_string": "a\nb", "new_string": "a\nb\nc"},
                        },
                        {
                            "type": "tool_use",
                            "id": "t3",
                            "name": "bash",
                            "input": {"command": "uv run pytest tests/test_a.py"},
                        },
                    ],
                },
            }
        ),
        json.dumps(
            {
                "type": "user",
                "message": {
                    "content": [
                        {"type": "tool_result", "tool_use_id": "t1", "duration_seconds": 0.4, "is_error": False},
                        {"type": "tool_result", "tool_use_id": "t2", "duration_seconds": 0.6, "is_error": False},
                        {"type": "tool_result", "tool_use_id": "t3", "duration_seconds": 1.5, "is_error": False},
                    ]
                },
            }
        ),
        json.dumps({"type": "result", "duration_api_ms": 2000}),
    ]
    cfg = SimpleNamespace(stage="execute")
    res = TurnResult(returncode=0, elapsed_seconds=5.0, token_usage=TokenUsage(input_tokens=120, output_tokens=45))
    record = build_turn_record(cfg, res, "\n".join(lines), "2026-12-20T17:00:00+00:00", cmd=["claude", "-p"])
    assert record["runner"] == "claude"
    assert record["model"] == "claude-sonnet-4-6"
    assert record["model_wait_seconds"] == 2.0
    assert record["tokens_in"] == 120
    assert record["tokens_out"] == 45
    assert record["tokens_cached_read"] == NOT_MEASURED
    assert record["tokens_cache_write"] == NOT_MEASURED
    assert record["idle_seconds"] == 0.5
    assert record["wall_seconds"] == 5.0
    assert [tc["kind"] for tc in record["tool_calls"]] == ["read", "edit", "test_run"]
    assert record["edits"] == [{"path": "src/a.py", "lines_changed": 3}]
    assert record["test_runs"] == [
        {"command": "uv run pytest tests/test_a.py", "duration_seconds": 1.5, "passed": True, "scope": "targeted"}
    ]


def test_codex_and_agy_stream_json_events_are_normalised() -> None:
    codex_lines = [
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "file_change",
                    "path": "app/main.py",
                    "diff": "--- a/app/main.py\n+++ b/app/main.py\n-old\n+new1\n+new2\n",
                    "duration_ms": 500,
                },
            }
        ),
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "command_execution",
                    "command": "uv run task test",
                    "exit_code": 1,
                    "duration_seconds": 2.5,
                },
            }
        ),
    ]
    codex_rec = build_turn_record(
        SimpleNamespace(stage="execute"),
        TurnResult(returncode=0, elapsed_seconds=4.0),
        "\n".join(codex_lines),
        "2026-12-20T17:01:00+00:00",
        cmd=["codex", "--model", "gpt-5"],
    )
    assert codex_rec["runner"] == "codex"
    assert codex_rec["model"] == "gpt-5"
    assert codex_rec["model_wait_seconds"] == NOT_MEASURED
    assert codex_rec["idle_seconds"] == NOT_MEASURED
    assert codex_rec["edits"] == [{"path": "app/main.py", "lines_changed": 3}]
    assert codex_rec["test_runs"] == [
        {"command": "uv run task test", "duration_seconds": 2.5, "passed": False, "scope": "full_suite"}
    ]

    agy_lines = [
        json.dumps(
            {
                "event": "step_update",
                "step_update": {"step_index": 1, "step_type": "thinking", "duration_seconds": 1.2},
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 2,
                    "step_type": "tool_call",
                    "tool_name": "grep",
                    "duration_seconds": 0.3,
                    "state": "DONE",
                },
            }
        ),
    ]
    agy_rec = build_turn_record(
        SimpleNamespace(stage="plan"),
        TurnResult(returncode=0, elapsed_seconds=2.0),
        "\n".join(agy_lines),
        "2026-12-20T17:02:00+00:00",
        cmd=["agy", "--model=gemini-4"],
    )
    assert agy_rec["runner"] == "agy"
    assert agy_rec["model"] == "gemini-4"
    assert agy_rec["model_wait_seconds"] == 1.2
    assert agy_rec["idle_seconds"] == 0.5
    assert agy_rec["tool_calls"][0]["kind"] == "search"


def test_plain_text_runner_uses_not_measured_and_never_estimates() -> None:
    ts = datetime.now(UTC).isoformat()
    assert datetime.fromisoformat(ts).tzinfo is not None
    record = build_turn_record(
        SimpleNamespace(stage="review"),
        TurnResult(returncode=0, elapsed_seconds=3.25),
        "plain stdout without telemetry\n",
        ts,
        cmd=["local-llm"],
    )
    assert record["wall_seconds"] == 3.25
    assert record["runner"] == NOT_MEASURED
    assert record["model"] == NOT_MEASURED
    assert record["model_wait_seconds"] == NOT_MEASURED
    assert record["tokens_in"] == NOT_MEASURED
    assert record["tokens_out"] == NOT_MEASURED
    assert record["tokens_cached_read"] == NOT_MEASURED
    assert record["tokens_cache_write"] == NOT_MEASURED
    assert record["idle_seconds"] == NOT_MEASURED
    assert record["tool_calls"] == []
    assert record["edits"] == []
    assert record["test_runs"] == []


def test_summarise_flow_observability_computes_stage_buckets_and_cycles() -> None:
    rows = [
        {
            "stage": "plan",
            "wall_seconds": 4.0,
            "model_wait_seconds": 3.0,
            "idle_seconds": 0.5,
            "tokens_in": 100,
            "tokens_out": 50,
            "tool_calls": [{"kind": "read", "duration_seconds": 0.5, "command": "", "files": ["a.py"]}],
            "edits": [],
            "test_runs": [],
        },
        {
            "stage": "execute",
            "model": "gpt-5",
            "wall_seconds": 6.0,
            "model_wait_seconds": 1.0,
            "idle_seconds": 0.5,
            "tokens_in": 200,
            "tokens_out": 80,
            "tool_calls": [
                {"kind": "edit", "duration_seconds": 1.5, "command": "", "files": ["a.py"]},
                {"kind": "test_run", "duration_seconds": 3.0, "command": "pytest tests/test_a.py", "files": []},
            ],
            "edits": [{"path": "a.py", "lines_changed": 4}],
            "test_runs": [
                {"command": "pytest tests/test_a.py", "duration_seconds": 3.0, "passed": False, "scope": "targeted"}
            ],
        },
        {
            "stage": "execute",
            "model": "gpt-5",
            "wall_seconds": 4.0,
            "model_wait_seconds": 1.0,
            "idle_seconds": 0.0,
            "tokens_in": 150,
            "tokens_out": 40,
            "tool_calls": [
                {"kind": "edit", "duration_seconds": 1.0, "command": "", "files": ["a.py"]},
                {"kind": "test_run", "duration_seconds": 2.0, "command": "uv run task test", "files": []},
            ],
            "edits": [{"path": "a.py", "lines_changed": 2}],
            "test_runs": [
                {"command": "uv run task test", "duration_seconds": 2.0, "passed": True, "scope": "full_suite"}
            ],
        },
    ]
    summary = summarise_flow_observability(rows)
    plan = summary["stages"]["plan"]
    assert plan["turns"] == 1
    assert plan["wall_seconds"] == 4.0
    assert plan["largest_bucket"] == "model_wait"
    assert plan["buckets"]["model_wait"] == {"seconds": 3.0, "percent": 75.0}
    assert plan["buckets"]["edit"] == {"seconds": NOT_MEASURED, "percent": NOT_MEASURED}
    no_figure = dict.fromkeys(("tokens_in", "tokens_out", "tokens_cached_read", "tokens_cache_write"), NOT_MEASURED)
    assert plan["tokens_by_model"] == {NOT_MEASURED: {"turns": 1, **no_figure}}

    execute = summary["stages"]["execute"]
    assert execute["turns"] == 2
    assert execute["wall_seconds"] == 10.0
    assert execute["tokens_in"] == 350
    assert execute["tokens_out"] == 120
    assert execute["tokens_by_model"] == {
        "gpt-5": {
            "turns": 2,
            "tokens_in": 350,
            "tokens_out": 120,
            "tokens_cached_read": NOT_MEASURED,
            "tokens_cache_write": NOT_MEASURED,
        }
    }
    assert execute["largest_bucket"] == "test_run"
    assert execute["buckets"]["test_run"] == {"seconds": 5.0, "percent": 50.0}

    cycles = summary["cycles"]
    assert cycles["cycle_count"] == 2
    assert cycles["median_cycle_seconds"] == 7.0
    assert cycles["time_to_first_green_seconds"] == 14.0

    empty_summary = summarise_flow_observability([])
    assert empty_summary["stages"] == {}
    assert empty_summary["cycles"] == {
        "cycle_count": 0,
        "median_cycle_seconds": NOT_MEASURED,
        "time_to_first_green_seconds": NOT_MEASURED,
    }


def test_record_turn_observability_does_not_raise_on_io_error(tmp_path: Path) -> None:
    blocker = tmp_path / "file_not_dir"
    blocker.write_text("x", encoding="utf-8")
    cfg = SimpleNamespace(stage="execute", observability_log_path=blocker / "turns.jsonl")
    record = record_turn_observability(
        cfg, TurnResult(returncode=0, elapsed_seconds=1.0), "", datetime.now(UTC).isoformat()
    )
    assert record["wall_seconds"] == 1.0


def test_run_turn_records_observability_jsonl_without_changing_turn_result(tmp_path: Path) -> None:
    stream = json.dumps({"type": "tool_call", "tool_name": "read_file", "path": "x.py", "duration_seconds": 0.2}) + "\n"
    proc = _FakeProcess(stream.encode("utf-8"))
    clock = _FakeClock([10.0, 12.5])

    def fake_popen(*args: Any, **kwargs: Any) -> _FakeProcess:
        return proc

    cfg = TurnConfig(
        stage="plan",
        cwd=str(tmp_path),
        clock=clock,
        popen_factory=fake_popen,
        tool_sampler=None,
        child_lister=None,
    )
    result = run_turn(["claude", "--model", "claude-sonnet-4-6"], config=cfg)
    assert result.returncode == 0
    assert result.elapsed_seconds == 2.5

    log_path = tmp_path / DEFAULT_LOG_RELPATH
    rows = read_observability_rows(log_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["stage"] == "plan"
    assert row["runner"] == "claude"
    assert row["model"] == "claude-sonnet-4-6"
    assert row["wall_seconds"] == 2.5
    assert row["tool_calls"] == [
        {
            "kind": "read",
            "tool": "read_file",
            "duration_seconds": 0.2,
            "command": "",
            "files": ["x.py"],
            "argument_keys": ["path"],
        }
    ]


def test_extract_files_and_claude_content_guard_scalars_strings_and_mappings() -> None:
    lines = [
        json.dumps({"type": "tool_call", "tool_name": "edit_file", "changes": 3, "duration_seconds": 0.1}),
        json.dumps({"type": "tool_call", "tool_name": "read_file", "files": "src/single.py", "duration_seconds": 0.1}),
        json.dumps(
            {
                "type": "tool_call",
                "tool_name": "edit_file",
                "changes": {"path": "src/mapped.py"},
                "duration_seconds": 0.1,
            }
        ),
        json.dumps({"type": "assistant", "message": {"content": 123}}),
        json.dumps({"type": "user", "message": {"content": "plain string content"}}),
    ]
    record = build_turn_record(
        SimpleNamespace(stage="execute"),
        TurnResult(returncode=0, elapsed_seconds=1.0),
        "\n".join(lines),
        "2026-12-20T17:03:00+00:00",
        cmd=["claude", "-p"],
    )
    assert [tc["files"] for tc in record["tool_calls"]] == [[], ["src/single.py"], ["src/mapped.py"]]


def test_claude_zero_duration_is_preserved_and_not_dropped_to_not_measured() -> None:
    lines = [
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "model": "claude-sonnet-4-6",
                    "content": [{"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "a.py"}}],
                },
            }
        ),
        json.dumps(
            {
                "type": "user",
                "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "duration_seconds": 0.0}]},
            }
        ),
        json.dumps({"type": "result", "duration_api_ms": 1000}),
    ]
    record = build_turn_record(
        SimpleNamespace(stage="execute"),
        TurnResult(returncode=0, elapsed_seconds=1.5),
        "\n".join(lines),
        "2026-12-20T17:04:00+00:00",
        cmd=["claude", "-p"],
    )
    assert record["tool_calls"][0]["duration_seconds"] == 0.0
    assert record["idle_seconds"] == 0.5


def test_agy_step_index_zero_deduplicates_updates_and_does_not_collide_with_step_one() -> None:
    lines = [
        json.dumps(
            {
                "event": "step_update",
                "step_update": {"step_index": 0, "step_type": "tool_call", "tool_name": "grep", "state": "RUNNING"},
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 0,
                    "step_type": "tool_call",
                    "tool_name": "grep",
                    "duration_seconds": 0.4,
                    "state": "DONE",
                },
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 1,
                    "step_type": "tool_call",
                    "tool_name": "read_file",
                    "path": "a.py",
                    "duration_seconds": 0.2,
                },
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": False,
                    "step_id": "s-bool",
                    "step_type": "tool_call",
                    "tool_name": "read_file",
                    "path": "b.py",
                    "duration_seconds": 0.1,
                },
            }
        ),
    ]
    record = build_turn_record(
        SimpleNamespace(stage="plan"),
        TurnResult(returncode=0, elapsed_seconds=1.0),
        "\n".join(lines),
        "2026-12-20T17:05:00+00:00",
        cmd=["agy"],
    )
    assert len(record["tool_calls"]) == 3
    assert record["tool_calls"][0]["kind"] == "search"
    assert record["tool_calls"][0]["duration_seconds"] == 0.4
    assert record["tool_calls"][1]["files"] == ["a.py"]
    assert record["tool_calls"][2]["files"] == ["b.py"]


def _recorded_calls(*events: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    stdout = "\n".join(json.dumps(event) for event in events)
    record = build_turn_record(TurnConfig(), TurnResult(0), stdout, "2026-12-25T00:00:00Z")
    return tuple(record["tool_calls"])


def _bash_event(command: str) -> dict[str, Any]:
    block = {"type": "tool_use", "id": "call-1", "name": "Bash", "input": {"command": command}}
    return {"type": "assistant", "session_id": "s-1", "message": {"content": [block]}}


def _secret() -> str:
    rng = seeded_secrets.generator("flow-observability:multi-line-command")
    return "".join(rng.choice(string.ascii_letters) for _ in range(24))


def test_an_antigravity_run_command_yields_its_command_with_the_newline_and_is_refused() -> None:
    command = "cd apps/x\nuv run task test"
    step = {"step_index": 3, "step_type": "tool", "tool_name": "run_command", "state": "DONE"}
    tool_info = {"name": "run_command", "parameters": {"cmd": command}}
    calls = _recorded_calls({"event": "step_update", "step_update": {**step, "tool_info": tool_info}})
    assert [call["command"] for call in calls] == [command]
    reason = full_suite_refusal([TurnResult(0, tool_calls=calls)])
    assert reason is not None and reason.startswith(SCOPED_REVIEW)


def test_a_claude_bash_command_keeps_its_newline() -> None:
    command = "cd apps/x\nuv run pytest tests/test_a.py"
    assert [call["command"] for call in _recorded_calls(_bash_event(command))] == [command]


def test_a_secret_on_the_line_after_its_flag_or_in_a_second_line_assignment_is_redacted() -> None:
    secret = _secret()
    calls = _recorded_calls(
        _bash_event(f"deploy --auth-token\n{secret}\nAPI_TOKEN={secret} uv run pytest tests/test_a.py")
    )
    recorded = calls[0]["command"]
    assert secret not in recorded
    assert recorded.split("\n")[1] == REDACTION_MARKER and REDACTION_MARKER in recorded.split("\n")[2]
    assert secret not in (full_suite_refusal([TurnResult(0, tool_calls=calls)]) or "")


def test_a_nameless_tool_use_whose_arguments_carry_a_name_stays_nameless_and_is_refused() -> None:
    block = {"type": "tool_use", "id": "call-1", "input": {"name": "Read", "command": "uv run task test"}}
    calls = _recorded_calls({"type": "assistant", "session_id": "s-1", "message": {"content": [block]}})
    assert [call["tool"] for call in calls] == [""]
    reason = full_suite_refusal([TurnResult(0, tool_calls=calls)])
    assert reason is not None and reason.startswith(SCOPED_REVIEW)


def test_agy_turn_record_keeps_redacted_event_shapes_and_round_trips(tmp_path: Path) -> None:
    secret = _secret()
    command = f"API_TOKEN={secret} uv run pytest tests/test_a.py"
    file_path = "src/private_module.py"
    free_text = "private model response output"
    lines = [
        json.dumps({"event": "init", "session_id": "s-agy-1"}),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 1,
                    "step_type": "tool",
                    "tool_name": "read_file",
                    "state": "DONE",
                    "tool_info": {
                        "name": "read_file",
                        "parameters": {"Path": file_path, "StartLine": 10, "EndLine": 30},
                    },
                },
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 2,
                    "step_type": "tool",
                    "tool_name": "run_command",
                    "state": "DONE",
                    "output": free_text,
                    "tool_info": {
                        "name": "run_command",
                        "parameters": {"CommandLine": command, "conversation_id": "conv-42"},
                    },
                },
            }
        ),
        json.dumps({"event": "result", "result": {"status": "OK", "response": free_text}}),
    ]
    log_path = tmp_path / "turns.jsonl"
    legacy_row = {
        "timestamp_utc": "2026-12-20T00:00:00Z",
        "stage": "plan",
        "runner": "agy",
        "model": "gemini-4",
        "model_wait_seconds": 1.0,
        "tokens_in": 10,
        "tokens_out": 5,
        "tool_calls": [],
        "edits": [],
        "test_runs": [],
        "idle_seconds": 0.5,
        "wall_seconds": 1.5,
    }
    log_path.write_text(json.dumps(legacy_row) + "\n", encoding="utf-8")

    cfg = SimpleNamespace(stage="execute", observability_log_path=log_path)
    record = record_turn_observability(
        cfg,
        TurnResult(returncode=0, elapsed_seconds=2.0),
        "\n".join(lines),
        "2026-12-26T00:00:00Z",
        cmd=["agy", "--model", "gemini-4"],
    )
    assert [(s["event"], s["step_type"], s["tool_name"]) for s in record["event_shapes"]] == [
        ("init", "", ""),
        ("step_update", "tool", "read_file"),
        ("step_update", "tool", "run_command"),
        ("result", "", ""),
    ]
    assert record["event_shapes"][1]["shape"]["step_update"]["tool_info"]["parameters"] == {
        "Path": "str",
        "StartLine": "int",
        "EndLine": "int",
    }
    assert record["event_shapes"][2]["shape"]["step_update"]["tool_info"]["parameters"] == {
        "CommandLine": "str",
        "conversation_id": "str",
    }
    shapes_json = json.dumps(record["event_shapes"])
    for forbidden in (secret, command, file_path, free_text):
        assert forbidden not in shapes_json

    rows = read_observability_rows(log_path)
    assert len(rows) == 2
    assert "event_shapes" not in rows[0]
    assert rows[1]["event_shapes"] == record["event_shapes"]
    summary = summarise_flow_observability(rows)
    assert summary["stages"]["plan"]["turns"] == 1
    assert summary["stages"]["execute"]["turns"] == 1


def test_non_agy_runners_and_plain_text_omit_event_shapes() -> None:
    claude_stdout = json.dumps(
        {
            "type": "assistant",
            "message": {
                "model": "claude-sonnet-4-6",
                "content": [{"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "a.py"}}],
            },
        }
    )
    codex_stdout = json.dumps(
        {
            "type": "item.completed",
            "item": {"type": "command_execution", "command": "git status", "exit_code": 0, "duration_seconds": 0.1},
        }
    )
    claude_rec = build_turn_record(
        SimpleNamespace(stage="execute"), TurnResult(0, elapsed_seconds=1.0), claude_stdout, "2026-12-26T00:00:00Z"
    )
    codex_rec = build_turn_record(
        SimpleNamespace(stage="execute"), TurnResult(0, elapsed_seconds=1.0), codex_stdout, "2026-12-26T00:00:00Z"
    )
    plain_rec = build_turn_record(
        SimpleNamespace(stage="execute"), TurnResult(0, elapsed_seconds=1.0), "plain text\n", "2026-12-26T00:00:00Z"
    )
    assert "event_shapes" not in claude_rec
    assert "event_shapes" not in codex_rec
    assert "event_shapes" not in plain_rec
