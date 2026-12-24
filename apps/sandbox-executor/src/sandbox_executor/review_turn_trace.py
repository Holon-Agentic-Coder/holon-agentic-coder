from __future__ import annotations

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

from sandbox_executor.redaction import TRUNCATION_MARKER, redact_command_args
from sandbox_executor.review_request import ScopedInputs
from sandbox_executor.turns import TurnResult

logger = logging.getLogger(__name__)

SCOPED_INPUTS_KEY = "scoped_inputs"
MAX_TEXT_CHARS = 200
MAX_LOGGED_CALLS = 60
_OUTPUT_FORMAT_FLAG = "--output-format"
_VERBOSE_FLAG = "--verbose"
_SEPARATORS = frozenset({";", "&", "&&", "|", "||", "(", ")"})
_RUNNER_VALUE_FLAGS = {
    "task": frozenset({"-d", "--dir", "-t", "--taskfile", "-C", "--concurrency"}),
    "make": frozenset({"-C", "--directory", "-f", "--file", "--makefile", "-I", "--include-dir", "-o", "--old-file"})
    | frozenset({"-W", "--what-if", "--assume-new", "--assume-old"}),
    "npm": frozenset({"--prefix", "-w", "--workspace"}),
    "cargo": frozenset({"-C", "--config", "-Z"}),
    "go": frozenset({"-C"}),
}
# why: make -j and -l take a count only when one follows, so make -j test still runs the test target.
_NUMERIC_VALUE_FLAGS = frozenset({"-j", "--jobs", "-l", "--load-average", "--max-load"})
_PROGRAM_RUNNERS = frozenset({"pytest", "jest", "vitest"})
_NON_RUN_FLAGS = frozenset(
    {"-h", "--help", "-V", "--version", "--co", "--collect-only", "--fixtures", "--markers", "--setup-plan"}
)
_NARROWING_FLAGS = frozenset({"--filter"})
_EXPRESSION_FLAGS = ("-k", "-m")
_VALUE_FLAGS = frozenset(
    {"-c", "-p", "-o", "-n", "--cov", "--rootdir", "--dist", "--deselect"}
    | {"--junitxml", "--basetemp", "--ignore", "--confcutdir"}
)
_AND_RE = re.compile(r"\band\b")
_REDIRECT_RE = re.compile(r"^[&]?[<>]+[&]?$")
_TEST_FILE_SUFFIXES = (".py", ".ts", ".tsx", ".js", ".jsx")
_TIMEOUT_VALUE_FLAGS = frozenset({"-s", "--signal", "-k", "--kill-after"})
_UV_VALUE_FLAGS = frozenset(
    {"--with", "--with-requirements", "--with-editable", "-p", "--python", "--package", "--project", "--directory"}
    | {"--env-file", "--extra", "--group", "--index", "--default-index", "--index-url", "--extra-index-url"}
    | {"--from", "--cache-dir", "--config-file", "--color"}
)
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_]\w*=")
_SHELLS = frozenset({"sh", "bash", "zsh"})
_SHELL_VALUE_FLAGS = frozenset({"-o", "+o", "-O", "+O", "--rcfile", "--init-file"})
_COMMAND_KINDS = frozenset({"test_run", "shell"})
_NPX_VALUE_FLAGS = frozenset({"-p", "--package"})
_NPX_CALL_FLAGS = frozenset({"-c", "--call"})
_PREFIX_VALUE_FLAGS = {
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}),
    "nohup": frozenset(),
    "nice": frozenset({"-n", "--adjustment"}),
    "sudo": frozenset({"-u", "--user", "-g", "--group", "-C", "--close-from", "-D", "--chdir", "-h", "--host"})
    | frozenset({"-p", "--prompt", "-r", "--role", "-t", "--type", "-U", "--other-user", "-T", "--command-timeout"}),
    "xargs": frozenset({"-a", "--arg-file", "-d", "--delimiter", "-E", "-I", "-L", "-n", "--max-args"})
    | frozenset({"-P", "--max-procs", "-s", "--max-chars"}),
    "stdbuf": frozenset({"-i", "--input", "-o", "--output", "-e", "--error"}),
}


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


def full_suite_commands(turns: Sequence[TurnResult]) -> tuple[str, ...]:
    return tuple(
        _safe_text(command)
        for turn in turns
        for call in turn.tool_calls
        if (command := _full_suite_command(call)) is not None
    )


def full_suite_refusal(turns: Sequence[TurnResult]) -> str | None:
    commands = full_suite_commands(turns)
    if not commands:
        return None
    more = f" (and {len(commands) - 1} more)" if len(commands) > 1 else ""
    return f"scoped review ran the full test suite: {commands[0]}{more}"


def _full_suite_command(call: Any) -> str | None:
    # why: the tool-kind regex labels a wrapped or flagged suite run (uv run --frozen task test) shell, not test_run.
    if not isinstance(call, Mapping) or call.get("kind") not in _COMMAND_KINDS:
        return None
    command = call.get("command")
    if not isinstance(command, str) or not command.strip():
        return None
    return command if _runs_full_suite(command) else None


# why: a runner named as an argument (grep pytest) runs nothing.
def _runs_full_suite(command: str) -> bool:
    return any(
        (args := _runner_args(segment)) is not None and _unnarrowed(args)
        for line in command.splitlines()
        for segment in _segments(line)
    )


def _segments(line: str) -> Iterator[list[str]]:
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        tokens = line.split()
    segment: list[str] = []
    for token in tokens:
        if token in _SEPARATORS:
            yield segment
            segment = []
        else:
            segment.append(token)
    yield segment


def _runner_args(tokens: list[str]) -> list[str] | None:
    tokens = _program_tokens(tokens)
    if (script := _inline_script(tokens)) is not None:
        return next((args for segment in _segments(script) if (args := _runner_args(segment)) is not None), None)
    if tokens and Path(tokens[0]).name in _PROGRAM_RUNNERS:
        return tokens[1:]
    if tokens and (value_flags := _RUNNER_VALUE_FLAGS.get(Path(tokens[0]).name)) is not None:
        at = _runner_options_end(tokens, value_flags)
        return tokens[at + 1 :] if tokens[at : at + 1] == ["test"] else None
    return None


def _runner_options_end(tokens: list[str], value_flags: frozenset[str]) -> int:
    at = 1
    while at < len(tokens) and tokens[at].startswith("-"):
        numeric = tokens[at] in _NUMERIC_VALUE_FLAGS and "".join(tokens[at + 1 : at + 2]).isdigit()
        at += 2 if tokens[at] in value_flags or numeric else 1
    return min(at, len(tokens))


def _inline_script(tokens: list[str]) -> str | None:
    head = Path(tokens[0]).name if tokens else ""
    if head in _SHELLS:
        return _shell_script(tokens)
    return _npx_script(tokens) if head == "npx" else None


# why: short flags cluster, so bash -lc and sh -ec carry the inline-script flag too.
def _shell_script(tokens: list[str]) -> str | None:
    at = 1
    while at < len(tokens) and tokens[at].startswith(("-", "+")) and tokens[at] not in {"-", "--"}:
        token = tokens[at]
        if token in _SHELL_VALUE_FLAGS:
            at += 2
            continue
        if token.startswith("-") and not token.startswith("--") and "c" in token[1:]:
            return next(iter(tokens[at + 1 :]), None)
        at += 1
    return None


def _npx_script(tokens: list[str]) -> str | None:
    at = 1
    while at < len(tokens) and tokens[at].startswith("-"):
        flag, inline, value = tokens[at].partition("=")
        if flag in _NPX_CALL_FLAGS:
            return value if inline else next(iter(tokens[at + 1 :]), None)
        at += 2 if tokens[at] in _NPX_VALUE_FLAGS else 1
    return None


def _program_tokens(tokens: list[str]) -> list[str]:
    while tokens and (prefix := _wrapper_length(tokens)):
        tokens = tokens[prefix:]
    return tokens


def _wrapper_length(tokens: list[str]) -> int:
    head = Path(tokens[0]).name
    if _ASSIGNMENT_RE.match(tokens[0]):
        return 1
    if head in _PREFIX_VALUE_FLAGS:
        return _options_end(tokens, 1, _PREFIX_VALUE_FLAGS[head])
    if head == "npx":
        # why: npx -c runs its value as a command line, which _inline_script re-splits.
        return 0 if _npx_script(tokens) is not None else _options_end(tokens, 1, _NPX_VALUE_FLAGS)
    if head == "timeout":
        # why: the duration follows timeout's own options, so it is one past their end.
        return min(_options_end(tokens, 1, _TIMEOUT_VALUE_FLAGS) + 1, len(tokens))
    if head in {"uv", "uvx"}:
        return _uv_run_length(tokens)
    return 2 if head.startswith("python") and tokens[1:2] == ["-m"] else 0


# why: uv global options (uv --directory x run) may precede run, and uv tool run is uvx spelled out.
def _uv_run_length(tokens: list[str]) -> int:
    at = _options_end(tokens, 1, _UV_VALUE_FLAGS)
    if Path(tokens[0]).name == "uvx":
        return at
    for subcommand in (["run"], ["tool", "run"]):
        if tokens[at : at + len(subcommand)] == subcommand:
            return _options_end(tokens, at + len(subcommand), _UV_VALUE_FLAGS)
    return 0


def _options_end(tokens: list[str], start: int, value_flags: frozenset[str]) -> int:
    at = start
    while at < len(tokens) and tokens[at].startswith("-"):
        at += 2 if tokens[at] in value_flags else 1
    return min(at, len(tokens))


# why: only a test file, a node id or a selection flag narrows; an exclusion or a directory still runs a suite.
def _unnarrowed(args: list[str]) -> bool:
    operands = iter(args)
    for arg in operands:
        flag = arg.split("=", 1)[0]
        if flag in _NON_RUN_FLAGS or flag in _NARROWING_FLAGS:
            return False
        if arg.startswith(_EXPRESSION_FLAGS):
            expression = arg[2:].removeprefix("=") or next(operands, "")
            if not all(term.strip().startswith("not ") for term in _AND_RE.split(expression)):
                return False
        elif _REDIRECT_RE.match(arg) or arg in _VALUE_FLAGS:
            next(operands, None)
        elif not arg.startswith("-") and ("::" in arg or arg.endswith(_TEST_FILE_SUFFIXES)):
            return False
    return True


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
    scope = f" ({'full_suite' if _runs_full_suite(command) else 'targeted'})" if kind == "test_run" else ""
    seconds = _measured_seconds(call)
    time_taken = "not measured" if seconds is None else f"{seconds:.3f}s"
    subject = command or ", ".join(_strings(call.get("files")) or ())
    return f"{kind}{scope} {time_taken}: {_safe_text(subject) or 'no command or file reported'}"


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
