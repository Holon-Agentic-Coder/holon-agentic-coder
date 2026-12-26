from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from sandbox_executor.review_ensemble_types import (
    SEVERITIES,
    TRAILER_CLOSE,
    TRAILER_OPEN,
    ParsedTrailer,
    ReviewCounts,
    ReviewerVerdict,
    ReviewFinding,
    TrailerError,
)

_TRAILER_KEYS = frozenset({"verdict", *SEVERITIES, "findings"})
_FINDING_KEYS = frozenset({"severity", "file", "line", "summary"})


def render_review_trailer(parsed: ParsedTrailer) -> str:
    payload = {
        "verdict": str(parsed.verdict),
        "critical": parsed.counts.critical,
        "important": parsed.counts.important,
        "nit": parsed.counts.nit,
        "findings": [
            {"severity": item.severity, "file": item.path, "line": item.line, "summary": item.summary}
            for item in parsed.findings
        ],
    }
    return f"{TRAILER_OPEN}\n{json.dumps(payload, indent=2, ensure_ascii=False)}\n{TRAILER_CLOSE}"


def parse_review_trailer(text: str) -> ParsedTrailer:
    obj = _load_trailer_object(_extract_trailer_block(text))
    verdict = _parse_verdict(obj["verdict"])
    counts = _parse_counts(obj)
    findings = _parse_findings(obj["findings"])
    _check_consistency(verdict, counts, findings)
    return ParsedTrailer(verdict=verdict, counts=counts, findings=findings)


def _extract_trailer_block(text: str) -> str:
    lines = [line.strip() for line in (text or "").rstrip().splitlines()]
    if not lines or lines[-1] != TRAILER_CLOSE:
        raise TrailerError("the report does not end with the closing trailer marker")
    openings = [index for index, line in enumerate(lines) if line == TRAILER_OPEN]
    if not openings:
        raise TrailerError("the report has no opening trailer marker")
    inner = lines[openings[-1] + 1 : -1]
    if TRAILER_CLOSE in inner:
        raise TrailerError("the trailer block contains more than one closing marker")
    return _strip_json_fence("\n".join(inner).strip())


def _strip_json_fence(inner: str) -> str:
    lines = inner.splitlines()
    if len(lines) >= 2 and lines[0].startswith("```") and lines[-1] == "```":
        return "\n".join(lines[1:-1])
    return inner


def _load_trailer_object(inner: str) -> dict[str, Any]:
    try:
        obj = json.loads(inner, object_pairs_hook=_reject_repeated_keys)
    except TrailerError:
        raise
    except json.JSONDecodeError as error:
        raise TrailerError(f"the trailer is not valid JSON: {error.msg}") from error
    # why: json raises these for an oversized integer or a too-deeply nested value.
    except (ValueError, RecursionError) as error:
        raise TrailerError(f"the trailer cannot be decoded ({type(error).__name__})") from error
    if not isinstance(obj, dict):
        raise TrailerError("the trailer must be one JSON object")
    if set(obj) != _TRAILER_KEYS:
        missing = sorted(_TRAILER_KEYS - set(obj))
        unknown = sorted(set(obj) - _TRAILER_KEYS)
        raise TrailerError(f"trailer keys are wrong (missing: {missing}, unknown: {unknown})")
    return obj


# why: plain JSON decoding silently keeps the last value of a repeated key.
def _reject_repeated_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise TrailerError(f"the trailer repeats the key {key!r}")
        obj[key] = value
    return obj


def _parse_verdict(value: Any) -> ReviewerVerdict:
    if not isinstance(value, str) or value not in tuple(ReviewerVerdict):
        raise TrailerError(f"unknown verdict {value!r}")
    return ReviewerVerdict(value)


def _parse_counts(obj: Mapping[str, Any]) -> ReviewCounts:
    for name in SEVERITIES:
        value = obj[name]
        # why: bool is an int subclass, so `True` must not pass as a count.
        if not (isinstance(value, int) and not isinstance(value, bool) and value >= 0):
            raise TrailerError(f"count {name!r} must be a non-negative integer, got {value!r}")
    return ReviewCounts(critical=obj["critical"], important=obj["important"], nit=obj["nit"])


def _parse_findings(raw: Any) -> tuple[ReviewFinding, ...]:
    if not isinstance(raw, list):
        raise TrailerError("findings must be a list")
    return tuple(_parse_finding(item) for item in raw)


def _parse_severity(value: Any) -> str:
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in SEVERITIES:
            return normalized
    raise TrailerError(f"unknown finding severity {value!r}")


def _parse_finding(item: Any) -> ReviewFinding:
    if not isinstance(item, dict) or set(item) != _FINDING_KEYS:
        raise TrailerError(f"each finding must be an object with exactly the keys {sorted(_FINDING_KEYS)}")
    severity = _parse_severity(item["severity"])
    if not all(isinstance(item[key], str) and item[key].strip() for key in ("file", "summary")):
        raise TrailerError("a finding needs a non-empty file and summary")
    line = item["line"]
    if line is not None and not (isinstance(line, int) and not isinstance(line, bool) and line >= 0):
        raise TrailerError(f"finding line must be a non-negative integer or null, got {line!r}")
    return ReviewFinding(severity=severity, path=item["file"], line=item["line"], summary=item["summary"])


def _check_consistency(verdict: ReviewerVerdict, counts: ReviewCounts, findings: tuple[ReviewFinding, ...]) -> None:
    for name in SEVERITIES:
        tally = sum(1 for item in findings if item.severity == name)
        if getattr(counts, name) != tally:
            raise TrailerError(f"count {name!r} is {getattr(counts, name)} but {tally} such findings are listed")
    if verdict is ReviewerVerdict.APPROVED and counts.total:
        raise TrailerError("an APPROVED verdict must report zero findings")
