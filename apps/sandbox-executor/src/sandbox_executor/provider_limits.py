from __future__ import annotations

import enum
import json
import re
from dataclasses import dataclass
from datetime import datetime

from sandbox_executor.provider_reset_time import (
    ResetTime as ResetTime,
)
from sandbox_executor.provider_reset_time import (
    parse_reset_time as parse_reset_time,
)
from sandbox_executor.provider_reset_time import (
    parse_reset_time_detail as parse_reset_time_detail,
)

CLAUDE_MODEL_FAMILIES = ("fable", "opus", "sonnet", "haiku")
JUDGED_TAIL_LINES = 8

_ESTABLISHED_WORDING = (
    re.compile(
        r"(?:HTTP|status|code|error)[\s:=]*429\b|\b429\b\W*(?:too\s+many|quota|rate|resource)|RESOURCE_EXHAUSTED"
        r"|quota\s+(?:exceeded|exhausted)|exceeded\s+(?:your|the)\s+(?:current\s+)?quota"
        r"|rate[\s_-]?limit(?:ed)?|too\s+many\s+requests|usage\s+limit"
        r"|spend(?:ing)?\s+limit|billing\s+(?:hard\s+)?limit|credit\s+balance\s+is\s+too\s+low|out\s+of\s+credits",
        re.IGNORECASE,
    ),
)
_WINDOW_LIMIT_RE = re.compile(r"\b(?:session|daily|weekly)[\s-]limit", re.IGNORECASE)
_FAMILIES_PATTERN = "|".join(CLAUDE_MODEL_FAMILIES)
_VERSION_PATTERN = r"\d+(?:\.\d+)*"
_MODEL_FAMILY_LIMIT_RE = re.compile(
    rf"\b(?:(?:hit|reached)\s+your\s+(?:{_FAMILIES_PATTERN})(?:\s+{_VERSION_PATTERN})?"
    rf"|(?:{_FAMILIES_PATTERN})\s+{_VERSION_PATTERN})\s+limit\b",
    re.IGNORECASE,
)
_ADDED_WORDING = (_WINDOW_LIMIT_RE, _MODEL_FAMILY_LIMIT_RE, re.compile(r"\busage-limit", re.IGNORECASE))
_ALL_WORDING = (*_ESTABLISHED_WORDING, *_ADDED_WORDING)

_EXPLICIT_MODEL_LIMIT_RE = re.compile(
    r"for\s+this\s+model"
    r"|\bmodel(?:'s)?\s+(?:spend|spending|rate|usage|token)\s+limit"
    r"|per-model\s+limit",
    re.IGNORECASE,
)
_SWITCH_MODEL_HINT_RE = re.compile(r"switch\s+to\s+(?:another|a\s+different)\s+model", re.IGNORECASE)
_ACCOUNT_WORDING = (
    re.compile(
        r"(?:\borg\b|\borg's|organi[sz]ation|\baccount\b|\bworkspace\b|\bbilling\b)[^\n]{0,40}?"
        r"(?:limit|quota|spend|spending|budget)",
        re.IGNORECASE,
    ),
    re.compile(r"credit\s+balance\s+is\s+too\s+low|individual\s+quota\s+reached", re.IGNORECASE),
    _WINDOW_LIMIT_RE,
)

_STANDALONE_RESET_LINE_RE = re.compile(r"^\s*(?:resets?|retry[-_\s]?after|try\s+again|available)\b", re.IGNORECASE)
_AGY_ERROR_PREFIX = "AGY_ERROR:"
_INDIVIDUAL_QUOTA_PREFIX = "error: individual quota reached"
_JSON_ERROR_KEYS = ("short_error", "error", "message", "status", "detail", "reason", "type", "code", "error_code")
# why: single-quote delimiters exclude apostrophes between word chars so contractions like You've or org's stay intact.
_QUOTED_SPAN_RE = re.compile(
    r'"[^"\n]*"'
    r"|`[^`\n]*`"
    r"|(?<![A-Za-z0-9_])'(?:[^'\n]|(?<=[A-Za-z0-9_])'(?=[A-Za-z0-9_]))*'(?![A-Za-z0-9_])"
)


class LimitScope(enum.StrEnum):
    MODEL = "model"
    ACCOUNT = "account"
    UNNAMED = "unnamed"


@dataclass(frozen=True)
class LimitVerdict:
    scope: LimitScope
    reset_at: datetime | None = None
    unknown_zone: str | None = None

    @property
    def account_wide(self) -> bool:
        return self.scope is LimitScope.ACCOUNT


def limit_scope(text: str) -> LimitScope:
    judged = text or ""
    # why: explicit per-model wording names the exhausted scope even when the sentence also mentions the account.
    if _EXPLICIT_MODEL_LIMIT_RE.search(judged) or _MODEL_FAMILY_LIMIT_RE.search(judged):
        return LimitScope.MODEL
    # why: an org or account limit outranks a "switch model" hint because no other model on the provider can succeed.
    if any(pattern.search(judged) for pattern in _ACCOUNT_WORDING):
        return LimitScope.ACCOUNT
    if _SWITCH_MODEL_HINT_RE.search(judged):
        return LimitScope.MODEL
    return LimitScope.UNNAMED


def limit_scope_in_text(text: str, *, established_only: bool = False) -> LimitScope | None:
    judged = text or ""
    wording = _ESTABLISHED_WORDING if established_only else _ALL_WORDING
    if not any(pattern.search(judged) for pattern in wording):
        return None
    return limit_scope(judged)


def named_limit(text: str, now: datetime) -> LimitVerdict:
    scope = limit_scope(text)
    reset = parse_reset_time_detail(text or "", now)
    return LimitVerdict(scope, reset.reset_at, reset.unknown_zone)


def limit_stop_in_error_text(text: str, now: datetime, *, established_only: bool = False) -> LimitVerdict | None:
    scope = limit_scope_in_text(text, established_only=established_only)
    if scope is None:
        return None
    reset = parse_reset_time_detail(text or "", now)
    return LimitVerdict(scope, reset.reset_at, reset.unknown_zone)


def strip_quoted_spans(text: str) -> str:
    if not text:
        return ""
    return _QUOTED_SPAN_RE.sub("", text)


def _extract_json_error_fields(payload: dict[str, object]) -> list[str]:
    parts: list[str] = []
    for key in _JSON_ERROR_KEYS:
        value = payload.get(key)
        if isinstance(value, dict):
            parts.extend(_extract_json_error_fields(value))
        elif isinstance(value, str) and value.strip():
            stripped = value.strip()
            if key in ("code", "error_code"):
                parts.append(f"code {stripped}")
            elif key == "status" and stripped.isdigit():
                parts.append(f"status {stripped}")
            else:
                parts.append(strip_quoted_spans(value))
        elif isinstance(value, int) and not isinstance(value, bool):
            if key in ("code", "error_code"):
                parts.append(f"code {value}")
            elif key == "status":
                parts.append(f"status {value}")
    return parts


def _prepare_error_line(line: str) -> str:
    brace_idx = line.find("{")
    if brace_idx != -1:
        candidate = line[brace_idx:].strip()
        if candidate.endswith("}"):
            try:
                payload = json.loads(candidate)
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict):
                prefix = strip_quoted_spans(line[:brace_idx]).strip()
                fields = _extract_json_error_fields(payload)
                return " ".join(part for part in (prefix, *fields) if part)
        if line.lstrip().startswith(_AGY_ERROR_PREFIX):
            return line
    return strip_quoted_spans(line)


def _prepare_error_text(text: str) -> str:
    if not text:
        return ""
    return "\n".join(_prepare_error_line(line) for line in text.splitlines())


def limit_stop_of_turn(
    exit_code: int | None,
    error_text: str,
    reply_text: str,
    now: datetime,
    *,
    runner_error: str | None = None,
) -> LimitVerdict | None:
    if exit_code == 0:
        return None
    if runner_error and runner_error.strip():
        return limit_stop_in_error_text(_prepare_error_text(_final_error_block(runner_error)), now)
    final_error = _final_error_block(error_text)
    if final_error:
        return limit_stop_in_error_text(_prepare_error_text(final_error), now)
    # why: when error_text is empty, only long-established wording on the final reply line counts as a limit stop.
    return limit_stop_in_error_text(_prepare_error_text(_last_non_empty_line(reply_text)), now, established_only=True)


def limit_scope_of_probe(
    exit_code: int | None,
    output: str,
    *,
    runner_error: str | None = None,
) -> LimitScope | None:
    if runner_error and runner_error.strip():
        return limit_scope_in_text(_prepare_error_text(_final_error_block(runner_error)))
    judged = _prepare_error_text(_final_error_block(output))
    if exit_code == 0:
        return limit_scope_in_text(judged, established_only=True)
    return limit_scope_in_text(judged)


def last_lines(text: str) -> str:
    tail = (text or "").strip().splitlines()[-JUDGED_TAIL_LINES:]
    return "\n".join(tail)


def _final_error_block(text: str) -> str:
    lines = [line for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return ""
    last = lines[-1]
    if len(lines) >= 2 and _STANDALONE_RESET_LINE_RE.match(last) and lines[-2].lstrip().startswith(_AGY_ERROR_PREFIX):
        if len(lines) >= 3 and lines[-3].lstrip().lower().startswith(_INDIVIDUAL_QUOTA_PREFIX):
            return "\n".join(lines[-3:])
        return "\n".join(lines[-2:])
    return last


def _last_non_empty_line(text: str) -> str:
    written_lines = [line for line in (text or "").splitlines() if line.strip()]
    return written_lines[-1] if written_lines else ""
