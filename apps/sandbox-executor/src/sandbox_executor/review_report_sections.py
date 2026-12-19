from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.markdown_table import markdown_row
from sandbox_executor.review_ensemble_types import (
    MAX_REASON_CHARS,
    SEVERITIES,
    ConsensusVerdict,
    ReviewerResult,
    ReviewerStatus,
    ReviewerVerdict,
)
from sandbox_executor.review_report_data import (
    _MAX_AGENT_MODEL_CHARS,
    _MAX_SOURCE_CHARS,
    _MAX_VERDICT_CHARS,
    ReviewData,
    RoleReview,
    VerifiedClaim,
    collect_review_data,
)
from sandbox_executor.review_report_dispositions import (
    MAX_PATH_CHARS,
    MAX_SUMMARY_CHARS,
    FindingRow,
    _inline,
    _positive_line_number,
)

_HEX_SHA = re.compile(r"[0-9a-fA-F]+")
_MARKDOWN_LINK = re.compile(r"\[(?P<text>[^\]]*)\]\((?P<url>[^)]*)\)")
_SHORT_SHA_CHARS = 8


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
