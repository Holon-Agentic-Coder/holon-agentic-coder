from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import review_scoped_hand_back, review_turn_trace
from sandbox_executor.review_ensemble import ReviewerResult, ReviewerStatus, run_ensemble, run_reviewer
from sandbox_executor.review_ensemble_types import (
    TRAILER_CLOSE,
    ParsedTrailer,
    ReviewCounts,
    ReviewerVerdict,
    ReviewFinding,
)
from sandbox_executor.review_request import ScopedInputs
from sandbox_executor.review_scoped_guard import SCOPED_TEST_FILE_LIMIT, guard_record_path
from sandbox_executor.review_scoped_hand_back import (
    FULL_SUITE_REMEDY,
    GUARD_REMEDY,
    HAND_BACK_HEADING,
    NARROWING_REMEDY,
    REMEDIES,
)
from sandbox_executor.turns import TurnResult

from tests.review_scoped_fixtures import agy_event, recorded_calls
from tests.test_review_ensemble import make_request, report, seams

SCOPED_INPUTS = ScopedInputs(("src/app.py",), (), (), ("SEC-7",))
FULL_SUITE = "uv run task test"
TARGETED_TEST = "uv run pytest tests/test_app.py"
REFUSED = f"scoped review ran the full test suite: {FULL_SUITE}"
Turn = Callable[[Path], TurnResult]


def _ran(*commands: str) -> Turn:
    def turn(report_path: Path) -> TurnResult:
        report_path.write_text(report("All good."), encoding="utf-8")
        calls = tuple(
            {"kind": "shell", "command": command, "duration_seconds": 1.0, "files": []} for command in commands
        )
        return TurnResult(0, tool_calls=calls)

    return turn


class ScriptedTurns:
    def __init__(self, *turns: Turn) -> None:
        self.turns = list(turns)
        self.prompts: list[str] = []

    def __call__(self, cmd: list[str], **kwargs: Any) -> TurnResult:
        self.prompts.append(cmd[-1])
        return self.turns.pop(0)(Path(kwargs["watch_path"]))


def _ensemble(repo: Path, turns: ScriptedTurns) -> ReviewerResult:
    request = replace(make_request(repo), scoped_inputs=SCOPED_INPUTS)
    (result,) = run_ensemble(request, agent="claude-agent", model="model-x", size=1, concurrency=1, **seams(turns))  # type: ignore[arg-type]
    return result


def _reviewer(repo: Path, turns: ScriptedTurns) -> ReviewerResult:
    request = replace(make_request(repo), scoped_inputs=SCOPED_INPUTS)
    return run_reviewer(request, 1, "claude-agent", "model-x", **seams(turns))  # type: ignore[arg-type]


@pytest.fixture
def hand_back_log(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.WARNING, logger=review_scoped_hand_back.logger.name)
    return caplog


def _hand_back_messages(log: pytest.LogCaptureFixture) -> list[str]:
    return [message for record in log.records if (message := record.getMessage()).startswith("Reviewer ")]


@pytest.mark.parametrize("refused_command", [FULL_SUITE, "python -m pytest", "pytest tests/ -k 'connection reset'"])
def test_a_refused_scoped_turn_is_handed_back_once_and_the_clean_rerun_completes(
    tmp_path: Path, hand_back_log: pytest.LogCaptureFixture, refused_command: str
) -> None:
    turns = ScriptedTurns(_ran(refused_command), _ran(TARGETED_TEST))
    result = _ensemble(tmp_path, turns)
    assert result.status is ReviewerStatus.COMPLETED
    assert len(turns.prompts) == 2
    assert HAND_BACK_HEADING not in turns.prompts[0]
    assert HAND_BACK_HEADING in turns.prompts[1] and FULL_SUITE_REMEDY in turns.prompts[1]
    assert f"ran the full test suite: {refused_command}" in turns.prompts[1]
    assert _hand_back_messages(hand_back_log) == [
        f"Reviewer 1 scoped review refused, handed back once: scoped review ran the full test suite: {refused_command}"
    ]


def test_a_second_refusal_rejects_the_reviewer_turn(tmp_path: Path, hand_back_log: pytest.LogCaptureFixture) -> None:
    turns = ScriptedTurns(_ran(FULL_SUITE), _ran("pytest tests/"))
    result = _ensemble(tmp_path, turns)
    assert result.status is ReviewerStatus.FAILED
    assert result.reason == "scoped review refused twice: ran the full test suite: pytest tests/"
    assert len(turns.prompts) == 2 and len(_hand_back_messages(hand_back_log)) == 2


def test_a_failure_that_is_no_scoped_refusal_is_not_handed_back(
    tmp_path: Path, hand_back_log: pytest.LogCaptureFixture
) -> None:
    def no_trailer(report_path: Path) -> TurnResult:
        report_path.write_text("# Review\n\nNo trailer.\n", encoding="utf-8")
        return TurnResult(0, tool_calls=({"kind": "read", "command": "", "files": ["src/app.py"]},))

    turns = ScriptedTurns(no_trailer, no_trailer)
    assert _ensemble(tmp_path, turns).status is ReviewerStatus.FAILED
    assert not any(HAND_BACK_HEADING in prompt for prompt in turns.prompts)
    assert _hand_back_messages(hand_back_log) == []


def _deleting_request(report_path: Path) -> TurnResult:
    (report_path.parent / "request.json").unlink()
    return _ran(TARGETED_TEST)(report_path)


def _rewriting_request(report_path: Path) -> TurnResult:
    (report_path.parent / "request.json").write_text(json.dumps({"head_sha": "abc1234"}), encoding="utf-8")
    return _ran(FULL_SUITE)(report_path)


@pytest.mark.parametrize("turn", [_deleting_request, _rewriting_request])
def test_a_missing_or_rewritten_request_is_refused(tmp_path: Path, turn: Turn) -> None:
    result = _reviewer(tmp_path, ScriptedTurns(turn))
    assert result.status is ReviewerStatus.FAILED
    assert result.reason == "scoped review refused, its request.json was missing or rewritten"


def _reported_without_tool_events(report_path: Path) -> TurnResult:
    report_path.write_text(report("All good."), encoding="utf-8")
    return TurnResult(0)


def _empty_command(report_path: Path) -> TurnResult:
    report_path.write_text(report("All good."), encoding="utf-8")
    return TurnResult(0, tool_calls=({"kind": "shell", "command": "", "duration_seconds": 1.0, "files": []},))


def _agy_unknown_command_spelling(report_path: Path) -> TurnResult:
    report_path.write_text(report("All good."), encoding="utf-8")
    calls = recorded_calls(agy_event(1, "run_command", shell_script="pytest tests/test_app.py"))
    return TurnResult(0, tool_calls=calls)


@pytest.mark.parametrize(
    ("turn", "why"),
    [
        (_reported_without_tool_events, "the runner reported no tool events"),
        (_empty_command, "a command call carried no command"),
        (
            _agy_unknown_command_spelling,
            "a command call carried no command (tool run_command, argument keys: shell_script)",
        ),
    ],
)
def test_a_scoped_turn_whose_commands_were_not_measured_is_refused(tmp_path: Path, turn: Turn, why: str) -> None:
    result = _reviewer(tmp_path, ScriptedTurns(turn))
    assert result.status is ReviewerStatus.FAILED
    assert result.reason == f"scoped review refused, its commands were not measured: {why}"


ONE_NIT = ParsedTrailer(
    ReviewerVerdict.APPROVED, ReviewCounts(0, 0, 1), (ReviewFinding("nit", "src/app.py", 3, "Rename it."),)
)
UNMEASURED = "its commands were not measured: a command call carried no command (tool run_command, argument keys: none)"


def _partly_measured(report_text: str) -> Turn:
    def turn(report_path: Path) -> TurnResult:
        report_path.write_text(report_text, encoding="utf-8")
        events = (agy_event(1, "run_command", CommandLine=TARGETED_TEST), agy_event(2, "run_command"))
        return TurnResult(0, tool_calls=recorded_calls(*events))

    return turn


def _verdict_lines(log: pytest.LogCaptureFixture) -> list[str]:
    return [message for message in log.messages if "verdict" in message]


@pytest.mark.parametrize(
    ("report_text", "line"),
    [
        (report("Private words.", ONE_NIT), "APPROVED, critical 0, important 0, nit 1"),
        (
            report("Private words.", replace(ONE_NIT, verdict=ReviewerVerdict.CHANGES_REQUESTED)),
            "CHANGES_REQUESTED, critical 0, important 0, nit 1",
        ),
        (report("Private words.", replace(ONE_NIT, counts=ReviewCounts(0, 0, 0))), "could not be read"),
        (report("Private words."), "APPROVED, critical 0, important 0, nit 0"),
        (report("Private words.").replace(TRAILER_CLOSE, ""), "could not be read"),
    ],
)
def test_a_refused_unmeasured_turn_logs_its_verdict_and_counts_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, report_text: str, line: str
) -> None:
    caplog.set_level(logging.INFO, logger=review_turn_trace.logger.name)
    result = _reviewer(tmp_path, ScriptedTurns(*[_partly_measured(report_text)] * 3))
    assert (result.status, result.reason) == (ReviewerStatus.FAILED, f"scoped review refused, {UNMEASURED}")
    assert _verdict_lines(caplog) == [f"Reviewer 1 refused turn verdict: {line}"]
    assert not any("Private words" in message or "Rename it" in message for message in caplog.messages)


def test_a_turn_refused_twice_as_not_measured_logs_both_verdicts(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=review_turn_trace.logger.name)
    turns = ScriptedTurns(_partly_measured(report("First.", ONE_NIT)), _partly_measured(report("Second.")))
    result = _ensemble(tmp_path, turns)
    assert result.reason == f"scoped review refused twice: {UNMEASURED}"
    assert result.reason.startswith(review_turn_trace.UNMEASURED_STARTS)
    assert len(_verdict_lines(caplog)) == 2


def test_a_turn_refused_for_a_full_suite_run_logs_no_verdict(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=review_turn_trace.logger.name)
    assert _reviewer(tmp_path, ScriptedTurns(_ran(FULL_SUITE))).reason == REFUSED
    assert _verdict_lines(caplog) == []


def _ran_beyond_the_limit(report_path: Path) -> TurnResult:
    files = [f"tests/test_{number}.py" for number in range(SCOPED_TEST_FILE_LIMIT + 1)]
    record = Path(guard_record_path(str(report_path.parent)))
    record.write_text(json.dumps({"event": "allowed", "files": files}) + "\n", encoding="utf-8")
    return _ran(TARGETED_TEST)(report_path)


def test_a_scoped_turn_with_tool_events_and_no_command_calls_completes(tmp_path: Path) -> None:
    def read_only(report_path: Path) -> TurnResult:
        report_path.write_text(report("All good."), encoding="utf-8")
        return TurnResult(0, tool_calls=({"kind": "read", "command": "", "files": ["src/app.py"]},))

    assert _reviewer(tmp_path, ScriptedTurns(read_only)).status is ReviewerStatus.COMPLETED


def test_a_scoped_turn_that_wrote_no_report_keeps_its_own_failure(tmp_path: Path) -> None:
    result = _reviewer(tmp_path, ScriptedTurns(lambda _report_path: TurnResult(0)))
    assert result.status is ReviewerStatus.FAILED
    assert result.reason is not None and not result.reason.startswith("scoped review refused")


@pytest.mark.parametrize(
    ("refused_turn", "reason", "remedy"),
    [
        (_ran(FULL_SUITE), "scoped review ran the full test suite", FULL_SUITE_REMEDY),
        (_ran_beyond_the_limit, f"scoped review ran beyond the limit of {SCOPED_TEST_FILE_LIMIT}", NARROWING_REMEDY),
        (_ran("env -u PYTEST_PLUGINS pytest tests/test_app.py"), "scoped review removed the test guard", GUARD_REMEDY),
        (_reported_without_tool_events, "scoped review refused, its commands were not measured", REMEDIES[3][1]),
        (_deleting_request, "scoped review refused, its request.json was missing or rewritten", REMEDIES[4][1]),
    ],
)
def test_the_hand_back_names_the_reason_and_what_to_do_about_it(
    tmp_path: Path, refused_turn: Turn, reason: str, remedy: str
) -> None:
    turns = ScriptedTurns(refused_turn, _ran(TARGETED_TEST))
    assert _ensemble(tmp_path, turns).status is ReviewerStatus.COMPLETED
    assert f"({reason}" in turns.prompts[1] and f"Review again and {remedy};" in turns.prompts[1]


def test_the_wide_run_remedy_states_the_limit_and_how_to_narrow() -> None:
    assert f"{SCOPED_TEST_FILE_LIMIT} distinct test files" in NARROWING_REMEDY
    assert "name the test files, or select with `-k` or `-m`" in NARROWING_REMEDY


def test_each_refusal_reason_has_its_own_remedy() -> None:
    assert len({remedy for _, remedy in REMEDIES}) == len(REMEDIES)
    assert review_scoped_hand_back.hand_back_note("scoped review refused, unknown").count(FULL_SUITE_REMEDY) == 1
