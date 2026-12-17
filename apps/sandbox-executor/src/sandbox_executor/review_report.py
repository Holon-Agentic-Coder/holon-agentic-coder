from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.approval_stamp import approval_stamp
from sandbox_executor.git import run_git
from sandbox_executor.markdown_table import markdown_row
from sandbox_executor.review_ensemble import (
    MAX_REASON_CHARS,
    SEVERITIES,
    TRAILER_OPEN,
    ConsensusVerdict,
    ReviewerResult,
    ReviewerStatus,
    ReviewerVerdict,
)
from sandbox_executor.review_report_dispositions import (
    DISPOSITIONS,
    MAX_BLOCK_ENTRIES,
    MAX_PATH_CHARS,
    MAX_SUMMARY_CHARS,
    NOT_SUPPLIED,
    VALID_REJECTION_REASONS,
    FindingDisposition,
    FindingRow,
    _inline,
    deserialize_finding_dispositions,
    finding_signature,
    render_dispositions_section,
    serialize_finding_disposition,
    serialize_finding_for_resolver,
)
from sandbox_executor.review_report_dispositions import (
    _disposition_from_mapping as _disposition_from_mapping,
)
from sandbox_executor.review_report_dispositions import (
    _positive_line_number as _positive_line_number,
)
from sandbox_executor.review_target import ReviewTarget

__all__ = [
    "CLOSING_NOTICE",
    "DISPOSITIONS",
    "ROLES_CLOSE",
    "ROLES_OPEN",
    "VALID_REJECTION_REASONS",
    "FindingDisposition",
    "FindingRow",
    "ReviewData",
    "ReviewerDetail",
    "RoleReview",
    "VerifiedClaim",
    "build_on_disk_review_report",
    "build_pr_review_consensus_report",
    "build_review_consensus_report",
    "ci_failure_finding",
    "collect_review_data",
    "deserialize_finding_dispositions",
    "finding_signature",
    "parse_reviewer_detail",
    "render_dispositions_section",
    "render_on_disk_trailer",
    "render_reviewer_line",
    "report_approves",
    "resolve_report_title",
    "review_data_summary",
    "reviewer_detail_payload",
    "serialize_finding_disposition",
    "serialize_finding_for_resolver",
    "with_reviewer_detail",
]

logger = logging.getLogger(__name__)

MAX_ROLE_CHARS = 60
MAX_REVIEW_WORDS = 25
MAX_BLOCK_CHARS = 20_000
ROLES_OPEN = "<!-- holon-review-roles -->"
ROLES_CLOSE = "<!-- /holon-review-roles -->"
ROLE_VERDICTS = ("PASS", "CHANGES")
CLOSING_NOTICE = "Stage 5 calibration will be added to this PR before merge. Merging remains with the human maintainer."
_ID_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,23}")
_EVIDENCE = re.compile(r"[\w./-]+(?:::[\w.\[\]-]+)?")
_GITHUB_SLUG = re.compile(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$")
_PR_URL_NUMBER = re.compile(r"/pull/(\d+)")
_HEX_SHA = re.compile(r"[0-9a-fA-F]+")
_MARKDOWN_LINK = re.compile(r"\[(?P<text>[^\]]*)\]\((?P<url>[^)]*)\)")
_SHORT_SHA_CHARS = 8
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


def _is_approved(consensus_data: Mapping[str, Any]) -> bool:
    return str(consensus_data.get("ensemble_verdict") or "") == str(ConsensusVerdict.APPROVED)


def _is_pending_ci(consensus_data: Mapping[str, Any]) -> bool:
    return str(consensus_data.get("ensemble_verdict") or "") == str(ConsensusVerdict.PENDING_CI)


def _mergeability_word(consensus_data: Mapping[str, Any]) -> str:
    probe = consensus_data.get("mergeability") or {}
    state = str(probe.get("merge_state_status") or "").upper()
    if consensus_data.get("mergeability_note") or state == "MISSING_REF":
        return "MISSING_REF"
    if str(probe.get("mergeable") or "").upper() == "CONFLICTING":
        return "CONFLICTING"
    if probe.get("is_dirty") or state == "DIRTY":
        return "DIRTY"
    return "CLEAN" if state == "CLEAN" else "UNMEASURED"


def _ci_measured(ci_status: Mapping[str, Any]) -> bool:
    return ci_status.get("measured") is not False and int(ci_status.get("total") or 0) > 0


def _ci_state(ci_status: Mapping[str, Any]) -> str:
    if not _ci_measured(ci_status):
        return "unmeasured"
    if int(ci_status.get("failed") or 0):
        return "failing"
    return "pending" if int(ci_status.get("pending") or 0) else "passing"


def _ci_summary(ci_status: Mapping[str, Any]) -> str:
    source = (
        f" (source: {_inline(str(ci_status['test_source']), _MAX_SOURCE_CHARS)})"
        if ci_status.get("test_source")
        else ""
    )
    if not _ci_measured(ci_status):
        return f"CI unmeasured{source}"
    return (
        f"CI {int(ci_status.get('passed') or 0)}/{int(ci_status.get('total') or 0)} passed, "
        f"{int(ci_status.get('failed') or 0)} failing, {int(ci_status.get('pending') or 0)} pending{source}"
    )


def resolve_report_title(intent_data: Mapping[str, Any] | None, target: ReviewTarget | None, raw_target: str) -> str:
    intent = intent_data or {}
    for candidate in (intent.get("title"), intent.get("slug"), target.title if target else None):
        if str(candidate or "").strip():
            return _inline(candidate, MAX_SUMMARY_CHARS)
    if target and target.pr_number is not None:
        return f"PR #{target.pr_number}"
    branch = (target.head_branch if target else "") or str(raw_target or "").strip()
    return _inline(branch, MAX_PATH_CHARS) or "unknown target"


def _git_output(repo_dir: str, args: list[str]) -> str:
    if not os.path.isdir(os.path.join(repo_dir, ".git")):
        return ""
    try:
        proc = run_git(args, cwd=repo_dir, check=False)
    except Exception as exc:
        logger.warning("Git output for %s in %s failed (%s)", args, repo_dir, type(exc).__name__)
        return ""
    return proc.stdout.strip() if proc.returncode == 0 and isinstance(proc.stdout, str) else ""


def _target_commit(repo_dir: str, consensus_data: Mapping[str, Any]) -> str:
    commit = str(consensus_data.get("target_commit") or "").strip()
    if commit and commit != "HEAD":
        return commit[:_SHORT_SHA_CHARS] if _HEX_SHA.fullmatch(commit) else commit
    return _git_output(repo_dir, ["rev-parse", f"--short={_SHORT_SHA_CHARS}", "HEAD"]) or "HEAD"


def _repo_name(repo_dir: str, consensus_data: Mapping[str, Any]) -> str:
    name = str(consensus_data.get("repo_name") or "").strip()
    if name:
        return name
    match = _GITHUB_SLUG.search(_git_output(repo_dir, ["remote", "get-url", "origin"]))
    return match.group(1) if match else ""


def _pr_link(repo_dir: str, target: str, consensus_data: Mapping[str, Any]) -> str:
    repo_name = _repo_name(repo_dir, consensus_data)
    pr_number = consensus_data.get("pr_number")
    pr_url = consensus_data.get("pr_url")
    if not pr_url and target.startswith(("http://", "https://")):
        pr_url = target
        match = _PR_URL_NUMBER.search(target)
        pr_number = match.group(1) if match else pr_number
    elif not pr_url and target.isdigit():
        pr_number = target
        pr_url = f"https://github.com/{repo_name}/pull/{target}" if repo_name else ""
    elif not pr_url and target:
        pr_url = f"https://github.com/{repo_name}/tree/{target}" if repo_name else ""
    if pr_url and pr_number and repo_name:
        return f"[{repo_name}#{pr_number}]({pr_url})"
    if pr_url:
        return f"[{target}]({pr_url})"
    return f"`{target or 'unknown'}`"


def _clean_approval(result: ReviewerResult) -> bool:
    return (
        result.status is ReviewerStatus.COMPLETED
        and result.verdict is ReviewerVerdict.APPROVED
        and not result.counts.total
        and not result.findings
    )


def report_approves(consensus_data: Mapping[str, Any], reviewers: Sequence[ReviewerResult]) -> bool:
    roles = collect_review_data(reviewers).roles
    return (
        _is_approved(consensus_data)
        and bool(reviewers)
        and all(_clean_approval(r) for r in reviewers)
        and not any(role.verdict == "CHANGES" for role in roles)
    )


def _heading(consensus_data: Mapping[str, Any], approved: bool, approvals: int, configured: int) -> str:
    if approved:
        return f"## ✅ Ensemble Consensus Review — APPROVED ({approvals}/{configured})"
    iteration = consensus_data.get("iterations", 1)
    fraction = f"{approvals}/{configured} approved"
    if _is_pending_ci(consensus_data):
        return f"## ⏳ Ensemble Consensus Review — PENDING CI (Iteration {iteration}) — {fraction}"
    return f"## ❌ Ensemble Consensus Review — CHANGES REQUESTED (Iteration {iteration}) — {fraction}"


def _severity_counts(findings: Sequence[FindingRow]) -> str:
    counts = [sum(1 for row in findings if row.severity == name) for name in SEVERITIES]
    return f"{counts[0]} critical, {counts[1]} important and {counts[2]} nit findings"


def _evaluation_subject(link: str, target: str, title: str) -> str:
    match = _MARKDOWN_LINK.fullmatch(link)
    if not match:
        return f"`{title or target or 'unknown'}`"
    if title and title not in (target, match["text"]):
        return f"[{title.replace('[', '(').replace(']', ')')}]({match['url']})"
    if target and target in match["url"] and match["text"] == target:
        return f"`{target}`"
    return link


def _evaluation(repo_dir: str, target: str, consensus_data: Mapping[str, Any], data: ReviewData, title: str) -> str:
    mergeability = _mergeability_word(consensus_data)
    ci = _ci_state(consensus_data.get("ci_checks") or {})
    wait = consensus_data.get("ci_wait") or {}
    if ci == "pending" and wait.get("state") == "pending":
        ci += f" after a {float(wait.get('budget_seconds') or 0):g} s wait"
    note = _inline(consensus_data.get("mergeability_note"), MAX_REASON_CHARS)
    base = _inline(consensus_data.get("base_branch") or "main", MAX_PATH_CHARS)
    subject = _evaluation_subject(_pr_link(repo_dir, target, consensus_data), target, title)
    return (
        f"Reviewed {subject} at "
        f"`{_target_commit(repo_dir, consensus_data)}` against `{base}`: {_severity_counts(data.findings)}; "
        f"CI {ci}; mergeability {mergeability}" + (f" ({note})." if note else ".")
    )


def _role_section(roles: Sequence[RoleReview]) -> list[str]:
    if not roles:
        return ["**Role reviews:** No reviewer reported an activated role."]
    lines = ["**Role reviews:**", "", "| Role (activated) | Verdict | Review |", "| --- | --- | --- |"]
    lines.extend(markdown_row((role.role, role.verdict, role.review)) for role in roles)
    return lines


def _verified_section(verified: Sequence[VerifiedClaim]) -> list[str]:
    if not verified:
        return ["**Verified:** No reviewer supplied an evidenced claim."]
    return ["**Verified:**", "", *(f"- {claim.claim} — `{claim.evidence}`" for claim in verified)]


def _flagged_by(reviewers: Sequence[int]) -> str:
    if len(reviewers) < 2:
        return ""
    names = [str(index) for index in reviewers]
    return f"[Flagged by Reviewer {', '.join(names[:-1])} & {names[-1]}] "


def _findings_section(findings: Sequence[FindingRow]) -> list[str]:
    if not findings:
        return ["No reviewer reported a finding; the verdict follows from the reviewers and checks below."]
    lines = [
        "| ID | Severity | File:Line | Reviewer | Finding | Recommendation |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for row in findings:
        location = row.path if row.line is None else f"{row.path}:{row.line}"
        reviewers = ", ".join(map(str, row.reviewers))
        finding = f"{_flagged_by(row.reviewers)}{row.summary}"
        lines.append(markdown_row((row.id, row.severity, location, reviewers, finding, row.recommendation)))
    return lines


def _report_body_sections(data: ReviewData, approved: bool) -> list[str]:
    if not approved:
        return _findings_section(data.findings)
    verified_section = _verified_section(data.verified)
    if data.findings:
        return [*verified_section, "", *_findings_section(data.findings)]
    return verified_section


def _approval_stamp(repo_dir: str, consensus_data: Mapping[str, Any]) -> str:
    carried_to = str(consensus_data.get("carried_to") or "").strip()
    return approval_stamp(
        carried_to or _target_commit(repo_dir, consensus_data),
        consensus_data.get("ci_checks") or {},
        fingerprint=consensus_data.get("approval_fingerprint"),
        carried_from=consensus_data.get("carried_from") if carried_to else None,
    )


def _checks_line(consensus_data: Mapping[str, Any]) -> str:
    ci_summary = _ci_summary(consensus_data.get("ci_checks") or {})
    return f"**Checks:** Mergeability {_mergeability_word(consensus_data)} · {ci_summary}"


def _format_short_sha(raw_sha: Any) -> str:
    sha = _inline(raw_sha, 40)
    if not sha:
        return ""
    return sha[:_SHORT_SHA_CHARS] if _HEX_SHA.fullmatch(sha) else sha


def _history_outcome(finding: Mapping[str, Any]) -> str:
    disposition = str(finding.get("disposition") or "open").strip().lower()
    if disposition == "applied":
        sha = _format_short_sha(finding.get("commit_sha"))
        return f"applied (`{sha}`)" if sha else "applied"
    if disposition == "rejected":
        reason = _inline(finding.get("rejection_reason") or finding.get("evidence"), MAX_REASON_CHARS)
        return f"rejected ({reason})" if reason else "rejected"
    evidence = _inline(finding.get("evidence"), MAX_REASON_CHARS)
    return f"open ({evidence})" if evidence else "open"


def _history_finding_row(finding: Mapping[str, Any]) -> str:
    ident = _inline(finding.get("id"), 40) or "FIND-1"
    severity = _inline(finding.get("severity") or "nit", 20)
    path = _inline(finding.get("path"), MAX_PATH_CHARS)
    line = _positive_line_number(finding.get("line"))
    location = path if line is None else f"{path}:{line}"
    summary = _inline(finding.get("summary"), MAX_SUMMARY_CHARS)
    outcome = _history_outcome(finding)
    return markdown_row((ident, severity, location, summary, outcome))


def _history_iteration_block(item: Any) -> list[str]:
    if not isinstance(item, Mapping):
        return []
    iteration = item.get("iteration")
    raw_findings = item.get("findings")
    if not isinstance(iteration, int) or isinstance(iteration, bool) or iteration < 1:
        return []
    if not isinstance(raw_findings, Sequence) or isinstance(raw_findings, (str, bytes)):
        return []
    rows = [_history_finding_row(entry) for entry in raw_findings if isinstance(entry, Mapping)]
    if not rows:
        return []
    return [
        f"#### Iteration {iteration}",
        "",
        "| ID | Severity | File:Line | Summary | Resolver Outcome |",
        "| --- | --- | --- | --- | --- |",
        *rows,
    ]


def _iteration_history_section(raw_history: Any) -> list[str]:
    if not isinstance(raw_history, Sequence) or isinstance(raw_history, (str, bytes)):
        return []
    blocks = [block for item in raw_history if (block := _history_iteration_block(item))]
    if not blocks:
        return []
    return ["### Prior Iteration History", *[line for block in blocks for line in ("", *block)]]


def render_reviewer_line(result: ReviewerResult) -> str:
    agent = _inline(result.agent, _MAX_AGENT_MODEL_CHARS)
    model = _inline(result.model, _MAX_AGENT_MODEL_CHARS)
    head = f"- **Reviewer {result.index}** (`{agent} / {model}`)"
    if result.status is not ReviewerStatus.COMPLETED:
        return f"{head}: `FAILED` ({_inline(result.failure_reason or 'unknown failure', MAX_REASON_CHARS)})"
    counts = result.counts
    return f"{head}: `{result.verdict}` (critical: {counts.critical}, important: {counts.important}, nit: {counts.nit})"


def _breakdown(reviewers: Sequence[ReviewerResult], consensus_data: Mapping[str, Any], configured: int) -> list[str]:
    verdict = _inline(consensus_data.get("ensemble_verdict") or "NONE", _MAX_VERDICT_CHARS)
    agent = _inline(consensus_data.get("agent") or "unknown", _MAX_AGENT_MODEL_CHARS)
    model = _inline(consensus_data.get("model") or "unknown", _MAX_AGENT_MODEL_CHARS)
    return [
        "### 🗳️ Ensemble Review Breakdown",
        "",
        *(render_reviewer_line(result) for result in reviewers),
        f"- **Ensemble Consensus Verdict**: `{verdict}`",
        "",
        f"Reviewed by `{agent}` ({configured}-Agent Ensemble) · Model `{model}`",
    ]


def build_review_consensus_report(
    repo_dir: str,
    target: str,
    consensus_data: Mapping[str, Any],
    reviewers: Sequence[ReviewerResult] = (),
    title: str | None = None,
) -> str:
    clean_target = str(target or "").strip()
    data = collect_review_data(reviewers)
    configured = int(consensus_data.get("ensemble_size") or len(reviewers))
    report_title = title or resolve_report_title(consensus_data.get("intent_data"), None, clean_target)
    approved = report_approves(consensus_data, reviewers)
    body = _report_body_sections(data, approved)
    history = _iteration_history_section(consensus_data.get("iteration_history"))
    lines = [
        _heading(consensus_data, approved, sum(1 for r in reviewers if _clean_approval(r)), configured),
        "",
        _evaluation(repo_dir, clean_target, consensus_data, data, report_title),
        "",
        *_role_section(data.roles),
        "",
        *body,
        "",
        _checks_line(consensus_data),
        *(["", _approval_stamp(repo_dir, consensus_data)] if approved else []),
        *(["", *history] if history else []),
        "",
        *_breakdown(reviewers, consensus_data, configured),
        "",
        CLOSING_NOTICE,
    ]
    return "\n".join(lines)


build_pr_review_consensus_report = build_review_consensus_report


def render_on_disk_trailer(consensus_data: Mapping[str, Any], review_data: ReviewData, report_path: str) -> str:
    verdict = str(consensus_data.get("ensemble_verdict") or "")
    known = (
        str(ConsensusVerdict.APPROVED),
        str(ConsensusVerdict.CHANGES_REQUESTED),
        str(ConsensusVerdict.PENDING_CI),
    )
    counts = {name: sum(1 for row in review_data.findings if row.severity == name) for name in SEVERITIES}
    ci_state = _ci_state(consensus_data.get("ci_checks") or {})
    ci_word = {"passing": "PASS", "failing": "FAIL", "pending": "PENDING"}.get(ci_state, "SKIPPED")
    return "\n".join(
        [
            f"VERDICT: {verdict if verdict in known else str(ConsensusVerdict.CHANGES_REQUESTED)}",
            f"CI: {ci_word}",
            f"REPORT: {_inline(report_path, MAX_PATH_CHARS)}",
            *(f"{name.upper()}: {count}" for name, count in counts.items()),
            f"FINDINGS: {len(review_data.findings)}",
        ]
    )


def build_on_disk_review_report(
    posted_body: str, consensus_data: Mapping[str, Any], reviewers: Sequence[ReviewerResult], report_path: str
) -> str:
    trailer = render_on_disk_trailer(consensus_data, collect_review_data(reviewers), report_path)
    return f"{posted_body.rstrip()}\n\n{trailer}\n"
