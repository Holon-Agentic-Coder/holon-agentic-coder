from __future__ import annotations

import contextlib
import itertools
import json
import logging
import re
import shlex
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sandbox_executor.agy_tool_arguments import QUOTED, call_commands, shell_script
from sandbox_executor.redaction import TRUNCATION_MARKER, redact_command_args
from sandbox_executor.review_command_words import is_command_call, program_index
from sandbox_executor.review_ensemble_trailer import (
    _check_consistency,
    _extract_trailer_block,
    _load_trailer_object,
    _parse_counts,
    _parse_findings,
    _parse_verdict,
)
from sandbox_executor.review_ensemble_types import ReviewCounts, ReviewerVerdict, TrailerError
from sandbox_executor.review_full_suite_command import _segments, acting_segments, runs_full_suite
from sandbox_executor.review_request import ScopedInputs
from sandbox_executor.review_scoped_guard import judge_scoped_turn
from sandbox_executor.turns import TurnResult

logger = logging.getLogger(__name__)

SCOPED_INPUTS_KEY = "scoped_inputs"
SCOPED_REVIEW = "scoped review"
SCOPED_REFUSAL = f"{SCOPED_REVIEW} refused"
_UNMEASURED = "its commands were not measured"
UNMEASURED_REFUSAL = f"{SCOPED_REFUSAL}, {_UNMEASURED}"
REFUSED_TWICE = f"{SCOPED_REFUSAL} twice: "
UNMEASURED_STARTS = (UNMEASURED_REFUSAL, f"{REFUSED_TWICE}{_UNMEASURED}")
REQUEST_NAME = "request.json"
REWRITTEN_REQUEST_REFUSAL = f"{SCOPED_REFUSAL}, its {REQUEST_NAME} was missing or rewritten"
MAX_TEXT_CHARS = 200
MAX_LOGGED_CALLS = 60
_OUTPUT_FORMAT_FLAG = "--output-format"
_VERBOSE_FLAG = "--verbose"
_HERE_DOCUMENT_SIGN = "<<"
_HERE_DOCUMENT = re.compile(
    rf"""(?sm)(?<!\S)\#[^\n]*|{QUOTED}|\\.|(?<!<)<<-?[ \t]*(['"]?)([A-Za-z_][\w.-]*)\1([^\n]*)\n"""
    r"(?:.*?\n)??[ \t]*\2[ \t]*$"
)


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


def full_suite_refusal(turns: Sequence[TurnResult], records: Sequence[Mapping[str, Any]] = ()) -> str | None:
    calls = [call for turn in turns for call in turn.tool_calls]
    if not calls:
        return f"{UNMEASURED_REFUSAL}: the runner reported no tool events"
    commands = [command for call in calls for command in _judged_commands(call)]
    judgement = judge_scoped_turn([command for command in commands if command], records)
    if judgement.reason is not None:
        return f"{SCOPED_REVIEW} {judgement.reason}: {_safe_text(judgement.subject)}"
    if "" in commands:
        return _unmeasured_command_refusal(calls)
    return None


def _unmeasured_command_refusal(calls: Sequence[Any]) -> str:
    for call in calls:
        if _judged_commands(call) != [""]:
            continue
        if "tool" not in call and "argument_keys" not in call:
            return f"{UNMEASURED_REFUSAL}: a command call carried no command"
        tool = call.get("tool")
        tool_label = _safe_text(tool) if isinstance(tool, str) and tool.strip() else "unknown"
        keys = _strings(call.get("argument_keys")) or ()
        keys_label = ", ".join(map(_safe_text, keys)) or "none"
        return (
            f"{UNMEASURED_REFUSAL}: a command call carried no command (tool {tool_label}, argument keys: {keys_label})"
        )
    return f"{UNMEASURED_REFUSAL}: a command call carried no command"


def scoped_commands(turns: Sequence[TurnResult]) -> list[str]:
    calls = (call for turn in turns for call in turn.tool_calls)
    return [command for call in calls for command in _judged_commands(call) if command]


# why: each command is judged on its own, because a quote or here-document left open in one would hide the next.
def _judged_commands(call: Any) -> list[str]:
    if not isinstance(call, Mapping) or not is_command_call(call):
        return []
    return [text for command in call_commands(call) or [""] for text in _judged_texts(command)]


# why: the scoped check drops here-document lines before it reads quotes, so it can lose the script of a recorded list;
# why: such a script is judged on its own and only its shell stays in the other text, so one run is not counted twice.
def _judged_texts(command: str) -> list[str]:
    with contextlib.suppress(ValueError):
        words = shlex.split(command)
        # why: only a recorded list is one single command; in other text the words of a later command could be mixed in.
        script = shell_script(words) if shlex.join(words) == command else None
        if script and (program := program_index(words)) is not None and _hides_script(command, script):
            return [shlex.join(words[: program + 1]), *_script_texts(script)]
    return [command]


def _hides_script(command: str, script: str) -> bool:
    shown = acting_segments(command)
    return _HERE_DOCUMENT_SIGN in script or any(segment not in shown for segment in acting_segments(script))


# why: the check would drop the lines of a here-document in the script of an inner shell too, so that one is taken out.
def _script_texts(script: str) -> list[str]:
    inner_scripts = []
    for segment in _segments(_HERE_DOCUMENT.sub(_without_document, script)) or ():
        inner = shell_script(segment.words)
        if inner and inner in segment.words:
            shell = r"\s+".join(map(re.escape, segment.raw[: (at := segment.words.index(inner))]))
            script = re.sub(rf"({shell}\s+){re.escape(segment.raw[at])}", r"\1:", script, count=1)
            inner_scripts.append(inner)
    return [script, *(text for inner in inner_scripts for text in _script_texts(inner))]


def _without_document(found: re.Match[str]) -> str:
    return found[3] if found[2] else found[0]


# why: a refused report is discarded, so this line is all that says what the turn found; only numbers leave the report.
def log_refused_verdict(scratch: str, report_text: str) -> None:
    try:
        verdict, counts = _stated_verdict(report_text)
    except TrailerError:
        _emit(scratch, "refused turn verdict: could not be read")
        return
    found = f"critical {counts.critical}, important {counts.important}, nit {counts.nit}"
    _emit(scratch, f"refused turn verdict: {verdict}, {found}")


# why: an approval that lists a finding is no valid verdict, but this line reports what the turn stated, so only the
# why: counts are held to the listed findings, as for a report that asks for changes.
def _stated_verdict(report_text: str) -> tuple[ReviewerVerdict, ReviewCounts]:
    trailer = _load_trailer_object(_extract_trailer_block(report_text))
    verdict, counts = _parse_verdict(trailer["verdict"]), _parse_counts(trailer)
    _check_consistency(ReviewerVerdict.CHANGES_REQUESTED, counts, _parse_findings(trailer["findings"]))
    return verdict, counts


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
    kind, commands = str(call.get("kind") or "unknown"), call_commands(call)
    judged = itertools.chain.from_iterable(map(_judged_texts, commands))
    full_suite = any(runs_full_suite(words) for text in judged for words in acting_segments(text))
    scope = f" ({'full_suite' if full_suite else 'targeted'})" if kind == "test_run" else ""
    seconds = _measured_seconds(call)
    time_taken = "not measured" if seconds is None else f"{seconds:.3f}s"
    subjects = commands or [", ".join(_strings(call.get("files")) or ())]
    return f"{kind}{scope} {time_taken}: {'; '.join(map(_safe_text, subjects)) or 'no command or file reported'}"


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
