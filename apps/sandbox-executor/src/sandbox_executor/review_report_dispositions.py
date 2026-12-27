from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.markdown_table import markdown_row
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.resolver_evidence import OPEN, UNSPECIFIED_REASON, default_disposition, settle_rejection

# why: keep review_report_dispositions out of the review_ensemble -> review_target -> entrypoint -> review_report cycle.
_MAX_REASON_CHARS = 500
_SEVERITIES = ("critical", "important", "nit")

MAX_SUMMARY_CHARS = 300
MAX_PATH_CHARS = 200
MAX_BLOCK_ENTRIES = 50
DISPOSITIONS = ("applied", "rejected", OPEN)
VALID_REJECTION_REASONS = (
    "not diff-grounded",
    "inaccurate",
    "out of scope",
    "conflicting with a higher-severity finding",
    "no-convergence",
)
NOT_SUPPLIED = "not supplied"
_MAX_DISPOSITION_ID_CHARS = 40
_MAX_COMMIT_SHA_CHARS = 40
_MAX_ACTION_ID_CHARS = 64
_DEFAULT_FINDING_ID = "FIND-1"
OUT_OF_TOUCH_SET_MARKER = "requires out-of-touch-set edit:"
OUT_OF_TOUCH_SET_MARKER_RE = re.compile(re.escape(OUT_OF_TOUCH_SET_MARKER) + r"(?P<named>[^\n]*)", re.IGNORECASE)


@dataclass(frozen=True)
class FindingRow:
    id: str
    severity: str
    path: str
    line: int | None
    reviewers: tuple[int, ...]
    summary: str
    recommendation: str


@dataclass(frozen=True)
class FindingDisposition:
    id: str
    severity: str
    path: str
    line: int | None
    summary: str
    recommendation: str = NOT_SUPPLIED
    disposition: str = "rejected"
    rejection_reason: str | None = None
    commit_sha: str | None = None
    introduced_by_action_id: str | None = None
    evidence: str | None = None


def _sanitise_inline(text: str) -> str:
    clean = " ".join(text.split())
    return clean.replace("`", "'").replace("<", "&lt;").replace(">", "&gt;")


def _inline(text: Any, limit: int) -> str:
    clean = _sanitise_inline(redact_agent_secrets(str(text or "")))
    return clean if len(clean) <= limit else clean[: limit - 3] + "..."


def _split_out_of_touch_set_clauses(redacted: str) -> tuple[str, tuple[str, ...]]:
    prose_parts: list[str] = []
    clauses: list[str] = []
    cursor = 0
    for match in OUT_OF_TOUCH_SET_MARKER_RE.finditer(redacted):
        prose_parts.append(redacted[cursor : match.start()])
        named = _sanitise_inline(match.group("named"))
        clauses.append(f"{OUT_OF_TOUCH_SET_MARKER} {named}" if named else OUT_OF_TOUCH_SET_MARKER)
        cursor = match.end()
    prose_parts.append(redacted[cursor:])
    return _sanitise_inline(" ".join(prose_parts)), tuple(clauses)


def _inline_evidence(raw: Any, limit: int) -> str:
    redacted = redact_agent_secrets(str(raw or ""))
    prose, clauses = _split_out_of_touch_set_clauses(redacted)
    if not clauses:
        return prose if len(prose) <= limit else prose[: limit - 3] + "..."
    suffix = "; ".join(clauses)
    if not prose:
        return suffix
    sep = " " if prose.endswith((".", ";", ":")) else "; "
    if len(prose) + len(sep) + len(suffix) <= limit:
        return f"{prose}{sep}{suffix}"
    prose_budget = limit - len(sep) - len(suffix)
    if prose_budget < 4:
        return suffix
    truncated_prose = prose[: prose_budget - 3].rstrip() + "..."
    return f"{truncated_prose}{sep}{suffix}"


def _positive_line_number(raw_line: Any) -> int | None:
    return raw_line if isinstance(raw_line, int) and not isinstance(raw_line, bool) and raw_line >= 1 else None


def finding_signature(severity: Any, path: Any, line: Any, summary: Any) -> tuple[str, str, int | None, str]:
    sev = str(severity or "nit").strip().lower()
    norm_sev = sev if sev in _SEVERITIES else "nit"
    norm_path = _inline(path, MAX_PATH_CHARS)
    norm_line = _positive_line_number(line)
    norm_summary = _inline(summary, MAX_SUMMARY_CHARS)
    return (norm_sev, norm_path, norm_line, norm_summary)


def serialize_finding_for_resolver(
    row: FindingRow,
    *,
    introduced_by_action_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": row.id,
        "severity": row.severity,
        "path": row.path,
        "line": row.line,
        "file_line": row.path if row.line is None else f"{row.path}:{row.line}",
        "reviewers": list(row.reviewers),
        "summary": row.summary,
        "recommendation": row.recommendation,
    }
    if introduced_by_action_id:
        payload["introduced_by_action_id"] = introduced_by_action_id
    return payload


def serialize_finding_disposition(item: FindingDisposition) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": item.id,
        "severity": item.severity,
        "path": item.path,
        "line": item.line,
        "summary": item.summary,
        "recommendation": item.recommendation,
        "disposition": item.disposition,
        "rejection_reason": item.rejection_reason,
    }
    if item.commit_sha:
        data["commit_sha"] = item.commit_sha
    if item.introduced_by_action_id:
        data["introduced_by_action_id"] = item.introduced_by_action_id
    if item.evidence:
        data["evidence"] = item.evidence
    return data


def _normalise_rejection_reason(raw_reason: Any) -> str:
    clean = _inline(raw_reason, _MAX_REASON_CHARS)
    low = clean.lower()
    for allowed in VALID_REJECTION_REASONS:
        if low == allowed or low.startswith(allowed):
            return allowed
    return UNSPECIFIED_REASON


def _authoritative_finding_severity(entry: Mapping[str, Any], fallback: FindingRow | None) -> str:
    raw_severity = str((fallback.severity if fallback else None) or entry.get("severity") or "nit").strip().lower()
    return raw_severity if raw_severity in _SEVERITIES else (fallback.severity if fallback else "nit")


def _entry_text(entry: Mapping[str, Any], keys: tuple[str, ...], fallback_text: str, limit: int) -> str:
    for key in keys:
        value = entry.get(key)
        if value:
            return _inline(value, limit)
    return _inline(fallback_text, limit)


def _resolve_finding_metadata(
    entry: Mapping[str, Any],
    fallback: FindingRow | None,
) -> tuple[str, str, str, int | None, str, str]:
    ident = (
        _entry_text(entry, ("id",), fallback.id if fallback else _DEFAULT_FINDING_ID, _MAX_DISPOSITION_ID_CHARS)
        or _DEFAULT_FINDING_ID
    )
    severity = _authoritative_finding_severity(entry, fallback)
    path = _entry_text(entry, ("path", "file"), fallback.path if fallback else "", MAX_PATH_CHARS)
    line = _positive_line_number(entry.get("line", fallback.line if fallback else None))
    summary = _entry_text(entry, ("summary",), fallback.summary if fallback else "", MAX_SUMMARY_CHARS)
    recommendation = (
        _entry_text(entry, ("recommendation",), fallback.recommendation if fallback else "", MAX_SUMMARY_CHARS)
        or NOT_SUPPLIED
    )
    return ident, severity, path, line, summary, recommendation


def _resolve_disposition_status(entry: Mapping[str, Any], severity: str) -> tuple[str, str | None, str | None]:
    raw_disp = str(entry.get("disposition") or entry.get("review_disposition") or "").strip().lower()
    disposition = raw_disp if raw_disp in DISPOSITIONS else default_disposition(severity)
    reason: str | None = None
    evidence = _inline_evidence(entry.get("evidence") or "", _MAX_REASON_CHARS) or None
    if disposition == "rejected":
        reason = _normalise_rejection_reason(entry.get("rejection_reason") or entry.get("reason"))
        disposition, reason, evidence = settle_rejection(severity, reason, evidence)
    return disposition, reason, evidence


def _disposition_from_mapping(
    entry: Mapping[str, Any],
    fallback: FindingRow | None,
    action_ids: Mapping[str, str],
) -> FindingDisposition:
    ident, severity, path, line, summary, recommendation = _resolve_finding_metadata(entry, fallback)
    disposition, reason, evidence = _resolve_disposition_status(entry, severity)
    commit_sha = _inline(entry.get("commit_sha") or "", _MAX_COMMIT_SHA_CHARS) or None
    intro_id = (
        _inline(entry.get("introduced_by_action_id") or action_ids.get(ident) or "", _MAX_ACTION_ID_CHARS) or None
    )
    return FindingDisposition(
        id=ident,
        severity=severity,
        path=path,
        line=line,
        summary=summary,
        recommendation=recommendation,
        disposition=disposition,
        rejection_reason=reason,
        commit_sha=commit_sha,
        introduced_by_action_id=intro_id,
        evidence=evidence,
    )


def _index_raw_dispositions(raw: Any) -> tuple[list[Mapping[str, Any]], dict[str, list[Mapping[str, Any]]]]:
    by_id: dict[str, list[Mapping[str, Any]]] = {}
    ordered_raw: list[Mapping[str, Any]] = []
    if not isinstance(raw, list):
        return ordered_raw, by_id
    for entry in raw[:MAX_BLOCK_ENTRIES]:
        if isinstance(entry, Mapping):
            ordered_raw.append(entry)
            if ident := str(entry.get("id") or "").strip():
                by_id.setdefault(ident, []).append(entry)
    return ordered_raw, by_id


def _describes(entry: Mapping[str, Any], row: FindingRow) -> bool:
    _ident, severity, path, line, summary, _recommendation = _resolve_finding_metadata(entry, row)
    return finding_signature(severity, path, line, summary) == finding_signature(
        row.severity, row.path, row.line, row.summary
    )


# why: reviewer ids such as R1-F1 come back every round, so a carried finding shares its id with a newer one
def _own_entry(
    row: FindingRow, sharing_id: Sequence[FindingRow], entries: Sequence[Mapping[str, Any]]
) -> Mapping[str, Any] | None:
    if len(sharing_id) == 1:
        return entries[0] if entries else None
    if any(entry.get("summary") for entry in entries):
        return next((entry for entry in entries if entry.get("summary") and _describes(entry, row)), None)
    return entries[sharing_id.index(row)] if len(entries) == len(sharing_id) else None


def deserialize_finding_dispositions(
    raw: Any,
    expected_findings: Sequence[FindingRow] = (),
    action_ids: Mapping[str, str] | None = None,
) -> tuple[FindingDisposition, ...]:
    lookup = dict(action_ids or {})
    ordered_raw, by_id = _index_raw_dispositions(raw)

    if not expected_findings:
        return tuple(_disposition_from_mapping(entry, None, lookup) for entry in ordered_raw)

    results: list[FindingDisposition] = []
    for idx, row in enumerate(expected_findings):
        sharing_id = [other for other in expected_findings if other.id == row.id]
        matched = _own_entry(row, sharing_id, by_id.get(row.id, ()))
        if matched is None and idx < len(ordered_raw) and not str(ordered_raw[idx].get("id") or "").strip():
            matched = ordered_raw[idx]
        results.append(_disposition_from_mapping(matched or {}, row, lookup))
    return tuple(results)


def render_dispositions_section(dispositions: Sequence[FindingDisposition]) -> list[str]:
    if not dispositions:
        return []
    lines = [
        "**Adjudicated dispositions:**",
        "",
        "| ID | Severity | File:Line | Disposition | Detail |",
        "| --- | --- | --- | --- | --- |",
    ]
    for item in dispositions:
        location = item.path if item.line is None else f"{item.path}:{item.line}"
        unapplied = item.rejection_reason or item.evidence or ""
        detail = item.commit_sha or "committed" if item.disposition == "applied" else unapplied
        lines.append(markdown_row((item.id, item.severity, location, item.disposition, detail)))
    return lines
