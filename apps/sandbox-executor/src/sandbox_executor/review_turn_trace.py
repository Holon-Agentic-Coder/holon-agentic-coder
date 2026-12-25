from __future__ import annotations

import itertools
import json
import logging
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sandbox_executor.redaction import TRUNCATION_MARKER, redact_command_args
from sandbox_executor.review_command_words import is_command_call
from sandbox_executor.review_full_suite_command import FULL_SUITE, command_refusal
from sandbox_executor.review_request import ScopedInputs
from sandbox_executor.turns import TurnResult

logger = logging.getLogger(__name__)

SCOPED_INPUTS_KEY = "scoped_inputs"
SCOPED_REVIEW = "scoped review"
SCOPED_REFUSAL = f"{SCOPED_REVIEW} refused"
UNMEASURED_REFUSAL = f"{SCOPED_REFUSAL}, its commands were not measured"
REQUEST_NAME = "request.json"
REWRITTEN_REQUEST_REFUSAL = f"{SCOPED_REFUSAL}, its {REQUEST_NAME} was missing or rewritten"
MAX_TEXT_CHARS = 200
MAX_LOGGED_CALLS = 60
_OUTPUT_FORMAT_FLAG = "--output-format"
_VERBOSE_FLAG = "--verbose"


def with_event_stream(argv: list[str]) -> list[str]:
    for at, pair in enumerate(itertools.pairwise(argv)):
        if pair == (_OUTPUT_FORMAT_FLAG, "json"):
            # why: the hosted CLI refuses stream-json in print mode without --verbose.
            verbose = [] if _VERBOSE_FLAG in argv else [_VERBOSE_FLAG]
            return [*argv[: at + 1], "stream-json", *verbose, *argv[at + 2 :]]
    return argv


def _strings(value: Any) -> tuple[str, ...] | None:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return None
    return tuple(value)


def read_scoped_inputs(request_file: str) -> ScopedInputs | None:
    try:
        payload = json.loads(Path(request_file).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    marker = payload.get(SCOPED_INPUTS_KEY) if isinstance(payload, Mapping) else None
    if not isinstance(marker, Mapping):
        return None
    groups = [group for field in fields(ScopedInputs) if (group := _strings(marker.get(field.name))) is not None]
    return ScopedInputs(*groups) if len(groups) == len(fields(ScopedInputs)) else None


def log_scoped_inputs(scratch: str, inputs: ScopedInputs) -> None:
    groups = (
        ("files in full", inputs.files_in_full),
        ("files truncated", inputs.files_truncated),
        ("files in the diff only", inputs.files_in_diff_only),
        ("addressed findings", inputs.finding_ids),
    )
    listed = "; ".join(f"{name}: {', '.join(map(_safe_text, items)) or 'none'}" for name, items in groups)
    _emit(scratch, f"scoped inputs: {listed}")


def log_scoped_turns(scratch: str, turns: Sequence[TurnResult]) -> None:
    for number, turn in enumerate(turns, start=1):
        for line in _turn_lines(turn):
            _emit(scratch, f"turn {number} {line}")


def full_suite_refusal(turns: Sequence[TurnResult]) -> str | None:
    calls = [call for turn in turns for call in turn.tool_calls]
    refused = list(_refused_commands(calls))
    if not refused and not calls:
        return f"{UNMEASURED_REFUSAL}: the runner reported no tool events"
    if not refused and any(_recorded_command(call) == "" for call in calls):
        return f"{UNMEASURED_REFUSAL}: a command call carried no command"
    if not refused:
        return None
    (command, reason), others = refused[0], len(refused) - 1
    more = f" (and {others} more)" if others else ""
    return f"{SCOPED_REVIEW} {reason}: {_safe_text(command)}{more}"


# why: calls are judged in trace order, so a script that an earlier edit or command wrote is known when it is run.
def _refused_commands(calls: Sequence[Any]) -> Iterator[tuple[str, str]]:
    written: set[str] = set()
    for call in calls:
        if (command := _recorded_command(call)) and (reason := command_refusal(command, written)) is not None:
            yield command, reason
        if isinstance(call, Mapping) and call.get("kind") == "edit":
            written.update(_strings(call.get("files")) or ())


def _recorded_command(call: Any) -> str | None:
    if not isinstance(call, Mapping) or not is_command_call(call):
        return None
    command = call.get("command")
    return command if isinstance(command, str) and command.strip() else ""


def _turn_lines(turn: TurnResult) -> Iterator[str]:
    calls = turn.tool_calls
    ending = f"{turn.elapsed_seconds:.3f}s wall, {_ending(turn)}"
    if not calls:
        yield f"summary: commands not measured, the runner reported no tool events; {ending}"
        return
    seconds = [_measured_seconds(call) or 0.0 for call in calls]
    yield f"summary: {len(calls)} tool calls, {sum(seconds):.3f}s measured; {ending}"
    for position, call in enumerate(calls[:MAX_LOGGED_CALLS], start=1):
        yield f"call {position}/{len(calls)}: {_call_text(call)}"
    if unlisted := seconds[MAX_LOGGED_CALLS:]:
        yield f"calls not listed: {len(unlisted)}, {sum(unlisted):.3f}s measured"


def _ending(turn: TurnResult) -> str:
    if turn.breach is not None:
        return f"stopped by the {turn.breach.budget_name} budget"
    return f"stop reason {_safe_text(turn.stop_reason or 'unknown')}"


def _call_text(call: Mapping[str, Any]) -> str:
    kind, command = str(call.get("kind") or "unknown"), str(call.get("command") or "")
    scope = f" ({_scope(command_refusal(command))})" if kind == "test_run" else ""
    seconds = _measured_seconds(call)
    time_taken = "not measured" if seconds is None else f"{seconds:.3f}s"
    subject = command or ", ".join(_strings(call.get("files")) or ())
    return f"{kind}{scope} {time_taken}: {_safe_text(subject) or 'no command or file reported'}"


def _scope(refusal: str | None) -> str:
    return "targeted" if refusal is None else "full_suite" if refusal == FULL_SUITE else "unchecked"


def _measured_seconds(call: Mapping[str, Any]) -> float | None:
    seconds = call.get("duration_seconds")
    return float(seconds) if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) else None


# why: an agent chose this text, so it is redacted before the cut, and a newline or escape in it cannot forge a line.
def _safe_text(text: str) -> str:
    redacted = redact_command_args([text])[0]
    line = " ".join("".join(char if char.isprintable() else " " for char in redacted).split())
    return line if len(line) <= MAX_TEXT_CHARS else line[: MAX_TEXT_CHARS - len(TRUNCATION_MARKER)] + TRUNCATION_MARKER


# why: the review-loop container configures no log handler, so its stdout is what reaches the flow log.
def _emit(scratch: str, message: str) -> None:
    line = f"{Path(scratch).name.replace('-', ' ').capitalize()} {message}"
    logger.info("%s", line)
    if not logger.hasHandlers():
        print(f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ} {line}", flush=True)
