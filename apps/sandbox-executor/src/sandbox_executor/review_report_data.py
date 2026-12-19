from __future__ import annotations

import dataclasses
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.review_ensemble_types import TRAILER_OPEN, ReviewerResult, ReviewerStatus
from sandbox_executor.review_report_dispositions import (
    MAX_BLOCK_ENTRIES,
    MAX_PATH_CHARS,
    MAX_SUMMARY_CHARS,
    NOT_SUPPLIED,
    FindingDisposition,
    FindingRow,
    _inline,
    serialize_finding_disposition,
)

MAX_ROLE_CHARS = 60
MAX_REVIEW_WORDS = 25
MAX_BLOCK_CHARS = 20_000
ROLES_OPEN = "<!-- holon-review-roles -->"
ROLES_CLOSE = "<!-- /holon-review-roles -->"
ROLE_VERDICTS = ("PASS", "CHANGES")
_ID_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,23}")
_EVIDENCE = re.compile(r"[\w./-]+(?:::[\w.\[\]-]+)?")
_MAX_SOURCE_CHARS = 40
_MAX_VERDICT_CHARS = 40
_MAX_AGENT_MODEL_CHARS = 80


@dataclass(frozen=True)
class RoleReview:
    role: str
    verdict: str
    review: str


def ci_failure_finding(iteration: int, failing_names: Sequence[str], *, excerpt: str = "") -> FindingRow:
    names = f": {', '.join(failing_names)}" if failing_names else ""
    recommendation = "Run linters and tests locally, apply fixes, and commit the changes."
    if excerpt.strip():
        recommendation = f"{recommendation} Measured failure evidence: {excerpt}"
    return FindingRow(
        id=f"FIND-CI-{iteration:03d}",
        severity="important",
        path="",
        line=None,
        reviewers=(),
        summary=f"CI checks failed in iteration {iteration}{names}.",
        recommendation=recommendation,
    )


@dataclass(frozen=True)
class VerifiedClaim:
    claim: str
    evidence: str


@dataclass(frozen=True)
class ReviewerDetail:
    index: int
    roles: tuple[RoleReview, ...] = ()
    findings: tuple[FindingRow, ...] = ()
    verified: tuple[VerifiedClaim, ...] = ()


@dataclass(frozen=True)
class ReviewData:
    roles: tuple[RoleReview, ...] = ()
    findings: tuple[FindingRow, ...] = ()
    verified: tuple[VerifiedClaim, ...] = ()
    dispositions: tuple[FindingDisposition, ...] = ()


def _words(text: str, limit: int = MAX_REVIEW_WORDS) -> str:
    words = text.split()
    return text if len(words) <= limit else " ".join(words[:limit]) + "..."


def _block_payload(report_text: str | None) -> dict[str, Any]:
    text = report_text or ""
    cut = text.rfind(TRAILER_OPEN)
    head = (text[:cut] if cut >= 0 else text).rstrip()
    if not head.endswith(ROLES_CLOSE):
        return {}
    start = head.rfind(ROLES_OPEN)
    raw = head[start + len(ROLES_OPEN) : -len(ROLES_CLOSE)].strip() if start >= 0 else ""
    if not raw or len(raw) > MAX_BLOCK_CHARS:
        return {}
    try:
        payload = json.loads(raw)
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _entries(raw: Any) -> list[dict[str, Any]]:
    return [item for item in raw[:MAX_BLOCK_ENTRIES] if isinstance(item, dict)] if isinstance(raw, list) else []


def _parse_roles(raw: Any) -> tuple[RoleReview, ...]:
    roles = []
    for item in _entries(raw):
        role = _inline(item.get("role"), MAX_ROLE_CHARS)
        verdict = str(item.get("verdict") or "").strip().upper()
        if role and verdict in ROLE_VERDICTS:
            roles.append(RoleReview(role, verdict, _words(_inline(item.get("review"), MAX_SUMMARY_CHARS))))
    return tuple(roles)


def _parse_verified(raw: Any) -> tuple[VerifiedClaim, ...]:
    claims = []
    for item in _entries(raw):
        claim = _inline(item.get("claim"), MAX_SUMMARY_CHARS)
        evidence = _inline(item.get("evidence"), MAX_PATH_CHARS)
        if claim and _EVIDENCE.fullmatch(evidence) and ("/" in evidence or "." in evidence):
            claims.append(VerifiedClaim(claim, evidence))
    return tuple(claims)


def _finding_id(extra: Mapping[str, Any], index: int, number: int) -> str:
    ident = str(extra.get("id") or "").strip()
    return ident if _ID_TOKEN.fullmatch(ident) else f"R{index}-F{number}"


def _pair_findings(result: ReviewerResult, raw: Any) -> tuple[FindingRow, ...]:
    block = raw if isinstance(raw, list) and len(raw) == len(result.findings) else [{}] * len(result.findings)
    rows = []
    for number, (finding, extra) in enumerate(zip(result.findings, block, strict=True), start=1):
        extra = extra if isinstance(extra, dict) else {}
        rows.append(
            FindingRow(
                id=_finding_id(extra, result.index, number),
                severity=finding.severity,
                path=_inline(finding.path, MAX_PATH_CHARS),
                line=finding.line,
                reviewers=(result.index,),
                summary=_inline(finding.summary, MAX_SUMMARY_CHARS),
                recommendation=_inline(extra.get("recommendation"), MAX_SUMMARY_CHARS) or NOT_SUPPLIED,
            )
        )
    return tuple(rows)


def parse_reviewer_detail(result: ReviewerResult) -> ReviewerDetail:
    if result.status is not ReviewerStatus.COMPLETED:
        return ReviewerDetail(result.index)
    payload = _block_payload(result.report_text)
    return ReviewerDetail(
        index=result.index,
        roles=_parse_roles(payload.get("roles")),
        findings=_pair_findings(result, payload.get("findings")),
        verified=_parse_verified(payload.get("verified")),
    )


def _merge_roles(roles: Iterable[RoleReview]) -> tuple[RoleReview, ...]:
    merged: dict[str, RoleReview] = {}
    for role in roles:
        seen = merged.get(role.role.lower())
        if seen is None:
            merged[role.role.lower()] = role
            continue
        verdict = "CHANGES" if "CHANGES" in (seen.verdict, role.verdict) else "PASS"
        preferred, other = (seen, role) if seen.verdict == verdict else (role, seen)
        merged[role.role.lower()] = RoleReview(seen.role, verdict, preferred.review or other.review)
    return tuple(merged.values())


def _merge_findings(rows: Iterable[FindingRow]) -> tuple[FindingRow, ...]:
    merged: dict[tuple[str, str, int | None, str], FindingRow] = {}
    for row in rows:
        key = (row.severity, row.path, row.line, row.summary)
        seen = merged.get(key)
        if seen is None:
            merged[key] = row
            continue
        reviewers = seen.reviewers + tuple(i for i in row.reviewers if i not in seen.reviewers)
        recommendation = seen.recommendation if seen.recommendation != NOT_SUPPLIED else row.recommendation
        merged[key] = dataclasses.replace(seen, reviewers=reviewers, recommendation=recommendation)
    return _unique_ids(tuple(merged.values()))


def _unique_ids(rows: tuple[FindingRow, ...]) -> tuple[FindingRow, ...]:
    taken = {row.id for row in rows}
    assigned: set[str] = set()
    unique = []
    for number, row in enumerate(rows, start=1):
        ident = row.id
        while ident in assigned or (ident != row.id and ident in taken):
            ident = f"R{row.reviewers[0]}-F{number}"
            number += 1
        assigned.add(ident)
        unique.append(row if ident == row.id else dataclasses.replace(row, id=ident))
    return tuple(unique)


def collect_review_data(reviewers: Sequence[ReviewerResult]) -> ReviewData:
    details = [parse_reviewer_detail(result) for result in reviewers]
    return ReviewData(
        roles=_merge_roles(role for detail in details for role in detail.roles),
        findings=_merge_findings(row for detail in details for row in detail.findings),
        verified=tuple(dict.fromkeys(claim for detail in details for claim in detail.verified)),
    )


def reviewer_detail_payload(result: ReviewerResult) -> dict[str, Any]:
    detail = parse_reviewer_detail(result)
    return {
        "roles": [dataclasses.asdict(role) for role in detail.roles],
        "findings": [{"id": row.id, "recommendation": row.recommendation} for row in detail.findings],
        "verified": [dataclasses.asdict(claim) for claim in detail.verified],
    }


def with_reviewer_detail(result: ReviewerResult, payload: Any) -> ReviewerResult:
    if result.status is not ReviewerStatus.COMPLETED or not isinstance(payload, Mapping):
        return result
    try:
        block = json.dumps(dict(payload), ensure_ascii=False)
    except (TypeError, ValueError):
        return result
    return dataclasses.replace(result, report_text=f"{ROLES_OPEN}\n{block}\n{ROLES_CLOSE}")


def review_data_summary(
    data: ReviewData,
    dispositions: Sequence[FindingDisposition] = (),
) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "roles": [{"role": role.role, "verdict": role.verdict} for role in data.roles],
        "findings": [
            {"id": row.id, "severity": row.severity, "reviewers": list(row.reviewers)} for row in data.findings
        ],
    }
    resolved = dispositions or data.dispositions
    if resolved:
        summary["dispositions"] = [serialize_finding_disposition(item) for item in resolved]
    return summary
