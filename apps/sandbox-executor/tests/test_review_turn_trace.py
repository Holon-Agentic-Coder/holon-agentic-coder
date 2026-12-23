from __future__ import annotations

import json
import string
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import turn_supervision
from sandbox_executor.budgets import TurnBudgets
from sandbox_executor.flow_observability import DEFAULT_LOG_RELPATH, NOT_MEASURED, read_observability_rows
from sandbox_executor.turn_streams import _StreamReader
from sandbox_executor.turn_telemetry import TokenUsage
from sandbox_executor.turns import TurnConfig, TurnResult

from tests import seeded_secrets
from tests.test_turn_supervisor import CHILD_PID, Harness

STALL_SECONDS, TURN_SECONDS = 90, 300
FULL_SUITE = "uv run task test"
TARGETED_TEST = "uv run pytest tests/test_app.py"


def _event(kind: str, second: float, *blocks: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": kind,
        "session_id": "s-1",
        "timestamp": f"2026-12-23T10:00:{second:06.3f}Z",
        "message": {"content": list(blocks)},
    }


def _call(second: float, call_id: str, name: str, **tool_input: str) -> dict[str, Any]:
    return _event("assistant", second, {"type": "tool_use", "id": call_id, "name": name, "input": tool_input})


def _done(second: float, call_id: str, **extra: Any) -> dict[str, Any]:
    return _event("user", second, {"type": "tool_result", "tool_use_id": call_id, "content": "ok", **extra})


INIT = {"type": "system", "subtype": "init", "session_id": "s-1"}
RESULT = {
    "type": "result",
    "session_id": "s-1",
    "is_error": False,
    "result": "Report written.",
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 7, "output_tokens": 3},
}


def _stream(*events: dict[str, Any]) -> bytes:
    return "".join(json.dumps(event) + "\n" for event in events).encode()


def _hosted_turn(cwd: Path, *events: dict[str, Any]) -> TurnResult:
    return Harness(exit_at=1, stdout=_stream(INIT, *events)).run(cwd=str(cwd))


def _token() -> str:
    rng = seeded_secrets.generator("review-turn-trace:command")
    return "".join(rng.choice(string.ascii_letters) for _ in range(24))


def test_hosted_stream_gives_timed_tool_calls_and_the_result_fields(tmp_path: Path) -> None:
    turn = _hosted_turn(
        tmp_path,
        _call(1, "t1", "Read", file_path="src/app.py"),
        _done(1.25, "t1"),
        _call(2, "t2", "Bash", command=TARGETED_TEST),
        _done(14.5, "t2"),
        RESULT,
    )
    assert [(call["kind"], call["command"], call["files"], call["duration_seconds"]) for call in turn.tool_calls] == [
        ("read", "", ["src/app.py"], 0.25),
        ("test_run", TARGETED_TEST, [], 12.5),
    ]
    assert (turn.stdout, turn.stop_reason) == ("Report written.", "end_turn")
    assert turn.token_usage == TokenUsage(input_tokens=7, output_tokens=3, total_tokens=10)


def test_explicit_duration_wins_and_an_unfinished_call_is_not_measured(tmp_path: Path) -> None:
    turn = _hosted_turn(
        tmp_path,
        _call(1, "t1", "Bash", command="git status"),
        _done(9, "t1", duration_ms=1500),
        _call(10, "t2", "Bash", command="git log"),
    )
    assert [call["duration_seconds"] for call in turn.tool_calls] == [1.5, NOT_MEASURED]


@pytest.mark.parametrize("template", ["deploy --auth-token {} --dry-run", 'curl -H "Authorization: Bearer {}" host'])
def test_secret_arguments_are_masked_on_the_result_and_in_the_written_row(tmp_path: Path, template: str) -> None:
    secret = _token()
    turn = _hosted_turn(tmp_path, _call(1, "t1", "Bash", command=template.format(secret)), _done(2, "t1"), RESULT)
    row = read_observability_rows(tmp_path / DEFAULT_LOG_RELPATH)[0]
    assert row["tool_calls"] == list(turn.tool_calls)
    assert secret not in json.dumps(row)
    assert turn.tool_calls[0]["command"].startswith(template.split(" ", 1)[0])


def test_hosted_stream_leaves_a_long_silence_to_the_turn_budget(tmp_path: Path) -> None:
    config = TurnConfig(
        turn_budgets=TurnBudgets(turn_seconds=TURN_SECONDS, stall_seconds=STALL_SECONDS),
        watch_path=str(tmp_path / "report.md"),
        tool_sampler=None,
        child_lister=None,
    )
    state = turn_supervision._init_supervision_state(config, start=0.0)
    stdout, stderr = _StreamReader(None), SimpleNamespace(count=0)
    for now, event in ((1.0, INIT), (5.0, _event("assistant", 5, {"type": "thinking", "thinking": "Hm."}))):
        stdout._unread_chunks.append(_stream(event))
        stdout.count += 1
        turn_supervision._poll_progress(state, config, [stdout, stderr], CHILD_PID, now)

    assert state.last_progress == 5.0
    assert turn_supervision._evaluate_breach(state, config, now=5.0 + STALL_SECONDS * 2) is None
    breach = turn_supervision._evaluate_breach(state, config, now=5.0 + TURN_SECONDS)
    assert breach is not None and breach.budget_name == "turn"
