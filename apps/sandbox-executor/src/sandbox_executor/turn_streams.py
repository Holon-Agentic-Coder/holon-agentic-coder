import contextlib
import json
import logging
import re
import shlex
import signal
import threading
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol

from sandbox_executor import agy_tool_arguments as _agy_args
from sandbox_executor.agy_stream_output import DecodedAgyOutput, decode_agy_output, stderr_with_agy_error
from sandbox_executor.claude_json_output import decode_claude_json_output
from sandbox_executor.redaction import (
    REDACTION_MARKER,
    _is_secret_flag,
    redact_command,
    redact_command_args,
    redact_text,
)
from sandbox_executor.review_command_words import program_index
from sandbox_executor.review_full_suite_command import acting_segments
from sandbox_executor.turn_telemetry import (
    TokenUsage,
    ToolCallStats,
    parse_token_usage,
    parse_tool_call_stats,
)

# why: the turn logger name is shared so every warning caplog assertion on it keeps matching after the split.
logger = logging.getLogger("sandbox_executor.turns")

READER_JOIN_TIMEOUT_SECONDS = 5.0
# why: only the quoted JSON key/value form counts, so prose the agent printed ("stop_reason=max_tokens") is never
# why: mistaken for a runner-reported truncation.
_STOP_REASON = re.compile(r'"stop_?reason"\s*:\s*"([A-Za-z_]+)"', re.IGNORECASE)
_TOOL_KINDS = {"tool_call", "tool_use", "tool_result", "function_call", "input_json_delta", "mcp_tool_use"} | {
    "mcp_tool_result"
}
_THINK_KINDS = {"thinking", "thought", "thinking_delta", "reasoning", "reasoning_delta", "step_thinking"}
_PING_KINDS = {"ping", "keep_alive", "keepalive", "heartbeat", "init", "message_start", "message_delta"} | {
    "content_block_stop"
}
_WHOLE_MESSAGE_TYPES = {"assistant", "user"}
_SSE_KEEPALIVE_EVENTS = {"event: ping", "event: keep-alive", "event: keepalive", "event: heartbeat"}
_EVENT_TYPES = frozenset({"tool", "tool_call", "tool_use", "function_call", "mcp_tool_use", "server_tool_use"})
TOOL_CALL_ROW = {
    "tool": "str",
    "duration_seconds": "float|not_measured",
    "command": "str",
    "files": ["str"],
    "argument_keys": ["str"],
}
# why: longer than the longest URL token the shared sweep reads and far below the length at which it shortens a text.
_PROBE_LENGTH = 4096
_LINE_CONTINUATION = re.compile(r"\\\r?\n")
_COMMAND_FLAG = re.compile(r"(?<![\w-])--?[\w-]+")
# why: a quote before a space or an operator ends the enclosing `sh -c "..."`; it does not open more of the value.
_FLAG_VALUE = rf"""(?=\S)(?:{_agy_args.QUOTED})?(?:(?!\\?["'][\s;&|)]){_agy_args.QUOTED}|\\.|\S)*"""
_AFTER_CLOSING_QUOTE = re.compile(r"[\s;&|)]")
_JOINED_START = re.compile(r"[^\s=:;&|]+$")
# why: the script of a shell is one whole argument, so it never starts inside a quote that an earlier word left open.
_BEFORE_SCRIPT = re.compile(r"(?:^|[\s/])(?:ba|z)?sh -[A-Za-z]*c[A-Za-z]*$")
_COLON_KEY = re.compile(r"(?i)(?::|(?:authorization:|:\s+)bearer)\s*$")


def _json_event_kind(payload: Mapping[str, Any]) -> str:
    # why: a hosted event is a whole message, so the silence after it is thinking; as text it would start the short
    # why: stall window and stop a healthy turn.
    if isinstance(payload.get("session_id"), str) and isinstance(payload.get("type"), str):
        return "tool_call" if payload["type"] in _WHOLE_MESSAGE_TYPES else "keep_alive"
    su, delta, block = payload.get("step_update"), payload.get("delta"), payload.get("content_block")
    raw = (
        su.get("step_type") if isinstance(su, Mapping) else None,
        delta.get("type") if isinstance(delta, Mapping) else None,
        block.get("type") if isinstance(block, Mapping) else None,
        payload.get("type"),
        payload.get("event"),
    )
    labels = {v.strip().casefold() for v in raw if isinstance(v, str) and v.strip()}
    for kind, group in (("tool_call", _TOOL_KINDS), ("thinking", _THINK_KINDS), ("keep_alive", _PING_KINDS)):
        if labels & group:
            return kind
    is_text = isinstance(block, Mapping) and str(block.get("type", "")).casefold() == "text"
    return "keep_alive" if payload.get("type") == "content_block_start" and not is_text else "text"


def _stream_line_kind(line: str) -> str:
    stripped = line.strip()
    if not stripped:
        return "none"
    lowered = stripped.casefold()
    if lowered.startswith(":") or lowered in _SSE_KEEPALIVE_EVENTS:
        return "keep_alive"
    if stripped.startswith("{"):
        with contextlib.suppress(ValueError):
            payload = json.loads(stripped)
            if isinstance(payload, Mapping):
                return _json_event_kind(payload)
    return "text"


# why: a text with an open quote runs nothing that can be judged, so the stricter reading of its mask stands, unless
# why: that mask took one value and missed another.
def recorded_command(command: str | Sequence[str]) -> str:
    if not isinstance(command, str):
        return shlex.join(_masked_words(command))
    text, masked = _LINE_CONTINUATION.sub("", command), _masked_text(command)
    values = {text[start:end] for start, end in _agy_args.named_values(text)} - {REDACTION_MARKER}
    misses_value = any(value in masked for value in values)
    if _has_open_quote(text):
        keeps_mask = not misses_value or REDACTION_MARKER not in masked
    else:
        keeps_mask = not misses_value and _agy_args.scoped_reading(masked) == _agy_args.scoped_reading(text)
    return masked if keeps_mask else _agy_args.text_masked_like(text, masked)


# why: the scoped check cannot read a quoted `)` in a substitution, so a text it finds no command in, not even the
# why: harmless one put before it, is open only when a quote is. The line break ends a last comment and its apostrophe.
def _has_open_quote(text: str) -> bool:
    opened = () if acting_segments(f":\n{text}") else _agy_args.opened_quotes(f"{text}\n", set())[0]
    return any(certain and match[1] in ("'", '"') for match, certain in opened)


# why: the values are masked before the shared sweep, which reads one word at a time and would keep the rest of a
# why: quoted value; the search is not a shell parse, so an apostrophe in a comment cannot hide a later flag.
def _masked_text(command: str) -> str:
    text = _LINE_CONTINUATION.sub("", command)
    if flags := {flag for flag in _COMMAND_FLAG.findall(text) if _is_secret_flag(flag)}:
        names = "|".join(map(re.escape, sorted(flags)))
        # why: a stray backslash with a space after it is not the value, and neither is the next flag.
        gap = r"(?:=|\s+(?:\\\s+)*(?!--?[\w-]+(?:\s|$)))"
        text = re.sub(rf"(?s)(?<![\w-])({names})({gap}){_FLAG_VALUE}", rf"\1\2{REDACTION_MARKER}", text)
    swept = redact_command_args([text])[0]
    # why: the full-suite check splits a script at its newlines, so each line is joined on its own and kept apart.
    return "\n".join(redact_command(line.split()) for line in swept.split("\n"))


# why: the words are masked before they are quoted, because a mask over the joined text can take a closing quote with it
# why: and the full-suite check cannot read what is left; each word is masked as text first, because the sweep across
# why: the words would mask only the start of a value with an escaped space and leave its rest without the flag.
def _masked_words(words: Sequence[str]) -> list[str]:
    whole = _mask_split_quotes(words)
    # why: the flag values are found before the text form strips a word, which would turn the value ` -x` into a flag.
    flag_swept = redact_command_args(whole)
    texts = [
        swept if swept == REDACTION_MARKER or _is_secret_flag(word.partition("=")[0]) else recorded_command(word)
        for word, swept in zip(whole, flag_swept, strict=True)
    ]
    recorded: list[str] = []
    for at, (word, swept) in enumerate(zip(texts, redact_command_args(texts), strict=True)):
        is_value = _holds_value_of(before := " ".join(recorded[-2:]), word)
        # why: up to the program, or without a colon, the word before (`X=auth:`, `apps/bearer`) may wait for no value.
        if is_value and (at <= (program := program_index(words) or 0) or not _COLON_KEY.search(before)):
            shapes = (shlex.join([*recorded, shape, *words[at + 1 :]]) for shape in (word, REDACTION_MARKER))
            shown, hidden = map(_agy_args.scoped_reading, shapes)
            is_value = at != program and shown == hidden
        recorded.append(REDACTION_MARKER if is_value or swept == REDACTION_MARKER else word)
    return recorded


# why: a quoted value can open in one word and close in a later one, and each word alone shows no complete value.
def _mask_split_quotes(words: Sequence[str]) -> list[str]:
    masked = list(words)
    open_quotes: set[str] = set()
    for index in range(len(masked)):
        word, before = masked[index], " ".join(masked[max(0, index - 2) : index])
        opened, open_quotes = _agy_args.opened_quotes(word, set() if _BEFORE_SCRIPT.search(before) else open_quotes)
        for match, certain in opened:
            end, closing = _agy_args.closing_quote(masked, index + 1, match[1])
            if closing is None:
                continue
            value = " ".join([word[match.end() :], *masked[index + 1 : end], closing.string[: closing.start()]])
            if _opens_masked_value(f"{before} {word[: match.start()]}", match[1], value, certain):
                masked[index] = f"{word[: match.start()]}{match[1]}{REDACTION_MARKER}{match[1]}"
                masked[index + 1 : end + 1] = [REDACTION_MARKER] * (end - index)
                masked[end] += _agy_args.text_after_value(closing.string[closing.end() :])
                open_quotes = set()
                break
    return masked


# why: a short stand-in with the same line break is probed, because the masking rules differ only in that and the
# why: shared sweep shortens a long text. A quote that may as well close a value opens one only when text follows it
# why: directly and no quote is joined to it, and behind other text only when the whole stand-in is masked.
def _opens_masked_value(head: str, quote: str, value: str, certain: bool) -> bool:
    text = head[-_PROBE_LENGTH:]
    joined = match[0] if (match := _JOINED_START.search(text)) else ""
    if not certain and (_AFTER_CLOSING_QUOTE.match(value) or {"'", '"'} & set(joined)):
        return False
    # why: a quote joined to a masked start (`API_KEY=a'b c'`) holds more of that value.
    if joined and _masked_text(text).endswith(REDACTION_MARKER):
        return True
    gap = "\n" if "\n" in _LINE_CONTINUATION.sub("", value) else " "
    probe = f"{quote}X{gap}X{quote}"
    return not _masked_text(f"{text}{probe}").endswith(f"X{quote}" if joined and not certain else probe)


# why: a key can end one word and its value fill the next (`password:` then the value); the plain word also finds such a
# why: key when the value itself starts with a quote, which the sweep does not read. Only the text around the border is
# why: probed, because the shared sweep shortens a long text, and that is no masked value.
def _holds_value_of(before: str, word: str) -> bool:
    tail = before[-_PROBE_LENGTH:]
    probes = (word[:_PROBE_LENGTH], "x")
    return bool(before) and any(
        not redact_text(f"{tail} {probe}").endswith(f" {redact_text(probe)}") for probe in probes
    )


tool_fields = _agy_args.merged_tool_fields


# why: a nameless event is kept nameless, so the scoped check treats it as a command tool and never as harmless;
# why: the name is read from the event itself, never from its arguments, which a caller controls.
def tool_call_fields(raw: Mapping[str, Any], commands: Sequence[str | list[str]]) -> dict[str, Any]:
    tool_info, function = _mapping(raw.get("tool_info")), _mapping(raw.get("function"))
    named = (
        raw.get("tool_name")
        or raw.get("name")
        or tool_info.get("tool_name")
        or tool_info.get("name")
        or function.get("name")
    )
    event_type = raw.get("type")
    tool = named or ("" if event_type in _EVENT_TYPES else event_type) or ""
    # why: a line continuation alone is recorded as blank text, and as the first command it would hide the further ones.
    first, *further = dict.fromkeys(filter(str.strip, map(recorded_command, commands))) or ("",)
    return {"tool": str(tool), "command": first, **({"further_commands": further} if further else {})}


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def parse_stop_reason(*texts: str) -> str | None:
    found = None
    for text in texts:
        for match in _STOP_REASON.finditer(text or ""):
            found = match.group(1)
    return found


class _StreamReader(threading.Thread):
    def __init__(self, stream: Any) -> None:
        super().__init__(daemon=True)
        self._stream = stream
        self._chunks: list[bytes] = []
        self._unread_chunks: list[bytes] = []
        self._lock = threading.Lock()
        self.count = 0

    def run(self) -> None:
        if self._stream is None:
            return
        # why: read1 returns as soon as any bytes arrive, so output with no newline (progress dots) is activity.
        read = getattr(self._stream, "read1", None) or self._stream.read
        try:
            while True:
                chunk = read(65536)
                if not chunk:
                    return
                with self._lock:
                    self._chunks.append(chunk)
                    self._unread_chunks.append(chunk)
                    self.count += len(chunk)
        except (OSError, ValueError):
            # why: the pipe closes underneath the reader when the process is killed; what was read is kept.
            return

    def drain_new_chunks(self) -> tuple[int, list[bytes]]:
        with self._lock:
            chunks, self._unread_chunks = self._unread_chunks, []
            return self.count, chunks

    def text(self) -> str:
        with self._lock:
            return b"".join(self._chunks).decode("utf-8", errors="replace")


def _start_stream_readers(proc: Any) -> list[_StreamReader]:
    readers = [_StreamReader(proc.stdout), _StreamReader(proc.stderr)]
    for reader in readers:
        reader.start()
    return readers


def _extract_reader_lines(pending: bytes, chunks: list[bytes]) -> tuple[list[str], bytes]:
    parts = (pending + b"".join(chunks)).split(b"\n")
    lines = [part.decode("utf-8", errors="replace") for part in parts[:-1]]
    tail, stripped = parts[-1], parts[-1].lstrip()
    if not stripped:
        return lines, b""
    if stripped.startswith(b":") or stripped.lower().startswith(b"event:"):
        return lines, tail
    text = tail.decode("utf-8", errors="replace")
    if stripped.startswith(b"{"):
        with contextlib.suppress(ValueError):
            if isinstance(json.loads(text), Mapping):
                return [*lines, text], b""
        return lines, tail
    return [*lines, text], b""


class _PipeConfig(Protocol):
    @property
    def getpgid(self) -> Callable[[int], int]: ...

    @property
    def killpg(self) -> Callable[[int, int], None]: ...


def _join_readers(readers: list[_StreamReader]) -> bool:
    for reader in readers:
        reader.join(timeout=READER_JOIN_TIMEOUT_SECONDS)
    return any(reader.is_alive() for reader in readers)


def _terminate_pipe_holders(pgid: int, readers: list[_StreamReader], config: _PipeConfig) -> None:
    # why: start_new_session=True makes the agent's pid its process group id, which outlives the reaped agent.
    with contextlib.suppress(OSError):
        if pgid == config.getpgid(0):
            return
        # why: SIGKILL only for a holder that ignores SIGTERM; the final wait lets the readers drain the pipes.
        for sig in (signal.SIGTERM, signal.SIGKILL):
            config.killpg(pgid, sig)
            if not _join_readers(readers):
                return


def _drain_readers(proc: Any, readers: list[_StreamReader], config: _PipeConfig) -> tuple[str, str]:
    if not _join_readers(readers):
        return readers[0].text(), readers[1].text()
    logger.warning("Agent pipes still open after exit; terminating the remaining process group")
    _terminate_pipe_holders(proc.pid, readers, config)
    if any(reader.is_alive() for reader in readers):
        logger.warning("Agent pipes still open after SIGKILL; returning the output read so far")
    return readers[0].text(), readers[1].text()


def _decoded_turn_output(
    raw_stdout: str, raw_stderr: str
) -> tuple[str, str, str | None, TokenUsage | None, ToolCallStats | None]:
    claude = decode_claude_json_output(raw_stdout)
    decoded = claude if claude is not None else decode_agy_output(raw_stdout)
    stdout, stderr = decoded.text, stderr_with_agy_error(raw_stderr, decoded.error)
    stop_reason = (claude.stop_reason if claude is not None else None) or parse_stop_reason(stdout, stderr)
    token_usage = decoded.usage if decoded.usage is not None else parse_token_usage(stdout, stderr)
    decoded_stats = decoded.tool_call_stats if isinstance(decoded, DecodedAgyOutput) else None
    stats = decoded_stats or parse_tool_call_stats(raw_stdout, stderr) or parse_tool_call_stats(stdout, stderr)
    return stdout, stderr, stop_reason, token_usage, stats
