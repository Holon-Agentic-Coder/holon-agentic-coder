from __future__ import annotations

import itertools
import json
import logging
import re
import string
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import fields, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import review_turn_trace, turn_supervision
from sandbox_executor.budgets import BudgetBreach, TurnBudgets
from sandbox_executor.flow_observability import (
    DEFAULT_LOG_RELPATH,
    NOT_MEASURED,
    build_turn_record,
    read_observability_rows,
)
from sandbox_executor.redaction import REDACTION_MARKER
from sandbox_executor.review_ensemble import ReviewerResult, ReviewerStatus, run_reviewer
from sandbox_executor.review_request import ScopedInputs
from sandbox_executor.review_turn_trace import (
    MAX_LOGGED_CALLS,
    MAX_TEXT_CHARS,
    SCOPED_INPUTS_KEY,
    log_scoped_turns,
    read_scoped_inputs,
    with_event_stream,
)
from sandbox_executor.turn_streams import _StreamReader
from sandbox_executor.turn_telemetry import TokenUsage
from sandbox_executor.turns import TurnConfig, TurnResult

from tests import seeded_secrets
from tests.review_scoped_fixtures import agy_event, recorded_calls
from tests.test_review_ensemble import FakeRunner, make_request, report, seams
from tests.test_turn_supervisor import CHILD_PID, Harness

STALL_SECONDS, TURN_SECONDS = 90, 300
FULL_SUITE = "uv run task test"
TARGETED_TEST = "uv run pytest tests/test_app.py"


def _event(kind: str, second: float, block: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": kind,
        "session_id": "s-1",
        "timestamp": f"2026-12-23T10:00:{second:06.3f}Z",
        "message": {"content": [block]},
    }


def _tool_run(
    started: float, ended: float | None, tool: str, tool_input: dict[str, str], **result: Any
) -> Iterator[dict[str, Any]]:
    call_id = f"call-{started}"
    yield _event("assistant", started, {"type": "tool_use", "id": call_id, "name": tool, "input": tool_input})
    if ended is not None:
        yield _event("user", ended, {"type": "tool_result", "tool_use_id": call_id, "content": "ok", **result})


INIT = {"type": "system", "subtype": "init", "session_id": "s-1"}
RESULT = {
    "type": "result",
    "session_id": "s-1",
    "is_error": False,
    "result": "Report written.",
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 7, "output_tokens": 3},
}


def _hosted_turn(cwd: Path, *tool_runs: Iterable[dict[str, Any]]) -> TurnResult:
    events = [INIT, *itertools.chain.from_iterable(tool_runs), RESULT]
    stdout = "".join(json.dumps(event) + "\n" for event in events)
    return Harness(exit_at=1, stdout=stdout.encode()).run(cwd=str(cwd))


def _token() -> str:
    rng = seeded_secrets.generator("review-turn-trace:command")
    return "".join(rng.choice(string.ascii_letters) for _ in range(24))


def test_hosted_stream_gives_timed_tool_calls_and_the_result_fields(tmp_path: Path) -> None:
    turn = _hosted_turn(
        tmp_path,
        _tool_run(1, 1.25, "Read", {"file_path": "src/app.py"}),
        _tool_run(2, 14.5, "Bash", {"command": TARGETED_TEST}),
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
        _tool_run(1, 9, "Bash", {"command": "git status"}, duration_ms=1500),
        _tool_run(10, None, "Bash", {"command": "git log"}),
    )
    assert [call["duration_seconds"] for call in turn.tool_calls] == [1.5, NOT_MEASURED]


@pytest.mark.parametrize("template", ["deploy --auth-token {} --dry-run", 'curl -H "Authorization: Bearer {}" host'])
def test_secret_arguments_are_masked_on_the_result_and_in_the_written_row(tmp_path: Path, template: str) -> None:
    secret = _token()
    turn = _hosted_turn(tmp_path, _tool_run(1, 2, "Bash", {"command": template.format(secret)}))
    row = read_observability_rows(tmp_path / DEFAULT_LOG_RELPATH)[0]
    assert row["tool_calls"] == list(turn.tool_calls)
    assert secret not in json.dumps(row)
    assert turn.tool_calls[0]["command"].startswith(template.split(" ", 1)[0])


@pytest.mark.parametrize(
    ("template", "recorded"),
    [
        ("deploy --auth-token  {0} --dry-run", "deploy --auth-token {1} --dry-run"),
        ("deploy --auth-token \\\n  {0} --dry-run", "deploy --auth-token {1} --dry-run"),
        ("deploy --auth-token \\ \n{0} --dry-run", "deploy --auth-token {1}\n{1} --dry-run"),
        ("deploy --auth-token\t{0}\nls", "deploy --auth-token {1}\nls"),
        ('deploy --auth-token "one {0} two" --dry-run', "deploy --auth-token {1} --dry-run"),
        ("deploy --deploy-key='one {0}' --dry-run", "deploy --deploy-key={1} --dry-run"),
        ("deploy --password 'it'\\''s {0}' -v", "deploy --password {1} -v"),
        ("deploy --password one\\ {0} -v", "deploy --password {1} -v"),
        ("# don't\ndeploy --auth-token 'one {0}' -v", "# don't\ndeploy --auth-token {1} -v"),
        ("bash -c \"deploy --auth-token 'one {0}' -v\"", 'bash -c "deploy --auth-token {1} -v"'),
        ('bash -c "deploy --auth-token \\"one {0}\\" -v"', 'bash -c "deploy --auth-token {1} -v"'),
        ('bash -c "deploy --auth-token {0}" && echo "done"', 'bash -c "deploy --auth-token {1} && echo "done"'),
        ("deploy --auth-token --dry-run {0}", "deploy --auth-token --dry-run {0}"),
    ],
)
def test_the_whole_value_of_a_secret_flag_is_masked(tmp_path: Path, template: str, recorded: str) -> None:
    secret = _token()
    turn = _hosted_turn(tmp_path, _tool_run(1, 2, "Bash", {"command": template.format(secret)}))
    assert turn.tool_calls[0]["command"] == recorded.format(secret, REDACTION_MARKER)


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\x85"])
def test_a_raw_unicode_line_separator_keeps_the_call_and_its_time(separator: str) -> None:
    events = _tool_run(1, 3, "Bash", {"command": f"echo a{separator}b"}, content=f"a{separator}b")
    stdout = "\n".join(json.dumps(event, ensure_ascii=False) for event in events)
    record = build_turn_record(TurnConfig(), TurnResult(0), stdout, "2026-12-23T10:00:00Z")
    assert [(call["command"], call["duration_seconds"]) for call in record["tool_calls"]] == [("echo a b", 2.0)]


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
        stdout._unread_chunks.append(json.dumps(event).encode() + b"\n")
        stdout.count += 1
        turn_supervision._poll_progress(state, config, [stdout, stderr], CHILD_PID, now)

    assert state.last_progress == 5.0
    assert turn_supervision._evaluate_breach(state, config, now=5.0 + STALL_SECONDS * 2) is None
    breach = turn_supervision._evaluate_breach(state, config, now=5.0 + TURN_SECONDS)
    assert breach is not None and breach.budget_name == "turn"


HOSTED_ARGV = ["claude", "--model", "model-x", "--output-format", "json", "-p"]
STREAMED_ARGV = ["claude", "--model", "model-x", "--output-format", "stream-json", "--verbose", "-p"]
SCOPED_INPUTS = ScopedInputs(("src/app.py",), ("src/big.py",), ("src/gone.py",), ("SEC-7",))
SCOPED_FIELDS = [field.name for field in fields(ScopedInputs)]
UTC_STAMPED = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z Reviewer ")


class HostedRunner(FakeRunner):
    def build_cmd(self, model_name: str, prompt_file: str, intent_file: str, full_prompt: str) -> list[str]:
        super().build_cmd(model_name, prompt_file, intent_file, full_prompt)
        return list(HOSTED_ARGV)


class ScriptedTurns:
    def __init__(self, turns: Sequence[TurnResult]) -> None:
        self.turns = list(turns)
        self.commands: list[list[str]] = []

    def __call__(self, cmd: list[str], **kwargs: Any) -> TurnResult:
        self.commands.append(cmd)
        Path(kwargs["watch_path"]).write_text(report("All good."), encoding="utf-8")
        return self.turns.pop(0)


def _review(repo: Path, turns: ScriptedTurns, inputs: ScopedInputs | None = SCOPED_INPUTS) -> ReviewerResult:
    request = replace(make_request(repo), scoped_inputs=inputs)
    reviewer_seams: dict[str, Any] = {**seams(turns), "runner_factory": lambda _agent: HostedRunner()}  # type: ignore[arg-type]
    return run_reviewer(request, 2, "claude-agent", "model-x", **reviewer_seams)


@pytest.fixture
def trace(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.INFO, logger=review_turn_trace.logger.name)
    return caplog


def _trace_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == review_turn_trace.logger.name]


def test_scoped_reviewer_logs_its_inputs_and_each_command_with_its_time_before_refusal(
    tmp_path: Path, trace: pytest.LogCaptureFixture
) -> None:
    turn = _hosted_turn(
        tmp_path,
        _tool_run(1, 1.25, "Read", {"file_path": "src/app.py"}),
        _tool_run(2, 14.5, "Bash", {"command": TARGETED_TEST}),
        _tool_run(15, None, "Bash", {"command": FULL_SUITE}),
    )
    turns = ScriptedTurns([turn])
    assert _review(tmp_path, turns).status is ReviewerStatus.FAILED
    assert _trace_lines(trace) == [
        "Reviewer 2 scoped inputs: files in full: src/app.py; files truncated: src/big.py; "
        "files in the diff only: src/gone.py; addressed findings: SEC-7",
        "Reviewer 2 turn 1 summary: 3 tool calls, 12.750s measured; 1.000s wall, stop reason end_turn",
        "Reviewer 2 turn 1 call 1/3: read 0.250s: src/app.py",
        f"Reviewer 2 turn 1 call 2/3: test_run (targeted) 12.500s: {TARGETED_TEST}",
        f"Reviewer 2 turn 1 call 3/3: test_run (full_suite) not measured: {FULL_SUITE}",
    ]
    assert turns.commands == [STREAMED_ARGV]


def test_a_test_run_the_text_cannot_read_is_labelled_targeted(trace: pytest.LogCaptureFixture) -> None:
    call = {"kind": "test_run", "command": 'bash -c "$TARGETS"', "duration_seconds": 1.0}
    log_scoped_turns("iter-1/reviewer-1", [TurnResult(0, tool_calls=(call,))])
    assert _trace_lines(trace)[1] == 'Reviewer 1 turn 1 call 1/1: test_run (targeted) 1.000s: bash -c "$TARGETS"'


def test_full_reviewer_keeps_its_argv_and_logs_no_trace(tmp_path: Path, trace: pytest.LogCaptureFixture) -> None:
    turns = ScriptedTurns([TurnResult(0, tool_calls=({"kind": "shell", "command": "git log"},))])
    assert _review(tmp_path, turns, inputs=None).status is ReviewerStatus.COMPLETED
    request = json.loads((tmp_path / "tmp/review/iter-1/reviewer-2/request.json").read_text(encoding="utf-8"))
    assert request == {"head_sha": "abc1234", "base_ref": "main", "iteration": 1}
    assert turns.commands == [HOSTED_ARGV]
    assert _trace_lines(trace) == []


def test_turn_without_tool_events_logs_that_commands_were_not_measured(
    tmp_path: Path, trace: pytest.LogCaptureFixture
) -> None:
    _review(tmp_path, ScriptedTurns([TurnResult(0, elapsed_seconds=4.0)]))
    assert _trace_lines(trace)[1:] == [
        "Reviewer 2 turn 1 summary: commands not measured, the runner reported no tool events; "
        "4.000s wall, stop reason unknown",
        "Reviewer 2 refused turn verdict: APPROVED, critical 0, important 0, nit 0",
    ]


def test_reviewer_stopped_by_a_budget_still_has_its_commands_logged(
    tmp_path: Path, trace: pytest.LogCaptureFixture
) -> None:
    calls = ({"kind": "shell", "command": "git log", "duration_seconds": 3.0, "files": []},)
    stopped = TurnResult(-15, breach=BudgetBreach("review", "turn", 300.0, 301.0), tool_calls=calls)
    result = _review(tmp_path, ScriptedTurns([stopped]))
    assert result.status is ReviewerStatus.FAILED
    assert "stopped by the turn budget" in _trace_lines(trace)[1]
    assert _trace_lines(trace)[2] == "Reviewer 2 turn 1 call 1/1: shell 3.000s: git log"


def test_command_text_is_masked_flattened_and_cut(trace: pytest.LogCaptureFixture) -> None:
    secret = _token()
    commands = (
        f"export API_TOKEN={secret}",
        "git log\n2026-12-23T10:00:00Z Reviewer 1 APPROVED\x1b[2K",
        "x" * 500,
        "y" * (MAX_TEXT_CHARS - 20) + f" token={secret}",
    )
    log_scoped_turns("iter-1/reviewer-1", [TurnResult(0, tool_calls=tuple({"command": text} for text in commands))])
    lines = _trace_lines(trace)
    assert len(lines) == 1 + len(commands)
    assert not any(secret[:8] in line for line in lines)
    assert lines[2].endswith(": git log 2026-12-23T10:00:00Z Reviewer 1 APPROVED [2K")
    assert all(line.isprintable() for line in lines)
    assert lines[3].endswith(": " + "x" * (MAX_TEXT_CHARS - 3) + "...")


def test_calls_over_the_cap_are_counted_and_summed(trace: pytest.LogCaptureFixture) -> None:
    call = {"kind": "shell", "command": "ls", "duration_seconds": 0.5, "files": []}
    log_scoped_turns("iter-1/reviewer-1", [TurnResult(0, tool_calls=(call,) * (MAX_LOGGED_CALLS + 4))])
    lines = _trace_lines(trace)
    assert len(lines) == MAX_LOGGED_CALLS + 2
    assert lines[-1] == "Reviewer 1 turn 1 calls not listed: 4, 2.000s measured"


def test_malformed_call_is_logged_without_an_error(trace: pytest.LogCaptureFixture) -> None:
    malformed = ({}, {"kind": "read", "duration_seconds": True, "command": None, "files": [None]})
    log_scoped_turns("iter-1/reviewer-1", [TurnResult(0, tool_calls=malformed)])
    assert _trace_lines(trace)[1:] == [
        "Reviewer 1 turn 1 call 1/2: unknown not measured: no command or file reported",
        "Reviewer 1 turn 1 call 2/2: read not measured: no command or file reported",
    ]


def test_call_with_argument_keys_logs_without_printing_secret_values(trace: pytest.LogCaptureFixture) -> None:
    secret = _token()
    calls = recorded_calls(agy_event(1, "run_command", shell_script=f"API_KEY={secret} ls"))
    assert calls[0]["argument_keys"] == ["shell_script"]
    log_scoped_turns("iter-1/reviewer-1", [TurnResult(0, tool_calls=calls)])
    lines = _trace_lines(trace)
    assert lines[1] == "Reviewer 1 turn 1 call 1/1: shell not measured: no command or file reported"
    assert secret not in "\n".join(lines)


@pytest.mark.parametrize("has_handler", [False, True])
def test_lines_are_printed_only_when_no_handler_is_configured(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], has_handler: bool
) -> None:
    monkeypatch.setattr(review_turn_trace.logger, "hasHandlers", lambda: has_handler)
    log_scoped_turns("iter-1/reviewer-1", [TurnResult(0, tool_calls=({"command": "ls"},))])
    printed = capsys.readouterr().out.splitlines()
    assert len(printed) == (0 if has_handler else 2)
    assert all(UTC_STAMPED.match(line) for line in printed)


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (HOSTED_ARGV, STREAMED_ARGV),
        (["claude", "--verbose", "--output-format", "json"], ["claude", "--verbose", "--output-format", "stream-json"]),
        (["agy", "--output-format", "stream-json", "-p"], ["agy", "--output-format", "stream-json", "-p"]),
        (["codex", "exec", "json"], ["codex", "exec", "json"]),
    ],
)
def test_only_the_json_output_format_becomes_an_event_stream(argv: list[str], expected: list[str]) -> None:
    assert with_event_stream(argv) == expected


@pytest.mark.parametrize(
    "content",
    [
        None,
        "{not json",
        "[]",
        "{}",
        json.dumps({SCOPED_INPUTS_KEY: ["src/app.py"]}),
        json.dumps({SCOPED_INPUTS_KEY: {"files_in_full": ["src/app.py"]}}),
        json.dumps({SCOPED_INPUTS_KEY: {**{name: [] for name in SCOPED_FIELDS}, "files_in_full": [1]}}),
    ],
)
def test_missing_or_malformed_marker_is_not_scoped(tmp_path: Path, content: str | None) -> None:
    request_file = tmp_path / "request.json"
    if content is not None:
        request_file.write_text(content, encoding="utf-8")
    assert read_scoped_inputs(str(request_file)) is None
