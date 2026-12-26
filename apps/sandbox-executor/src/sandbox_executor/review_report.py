from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.approval_stamp import approval_stamp
from sandbox_executor.git import run_git
from sandbox_executor.review_ensemble_types import (
    MAX_REASON_CHARS,
    SEVERITIES,
    ConsensusVerdict,
    ReviewerResult,
)
from sandbox_executor.review_ensemble_types import TRAILER_OPEN as TRAILER_OPEN
from sandbox_executor.review_ensemble_types import ReviewerStatus as ReviewerStatus
from sandbox_executor.review_ensemble_types import ReviewerVerdict as ReviewerVerdict
from sandbox_executor.review_report_data import ROLES_CLOSE as ROLES_CLOSE
from sandbox_executor.review_report_data import ROLES_OPEN as ROLES_OPEN
from sandbox_executor.review_report_data import ReviewData, collect_review_data
from sandbox_executor.review_report_data import ReviewerDetail as ReviewerDetail
from sandbox_executor.review_report_data import RoleReview as RoleReview
from sandbox_executor.review_report_data import VerifiedClaim as VerifiedClaim
from sandbox_executor.review_report_data import _entries as _entries
from sandbox_executor.review_report_data import ci_failure_finding as ci_failure_finding
from sandbox_executor.review_report_data import parse_reviewer_detail as parse_reviewer_detail
from sandbox_executor.review_report_data import review_data_summary as review_data_summary
from sandbox_executor.review_report_data import reviewer_detail_payload as reviewer_detail_payload
from sandbox_executor.review_report_data import with_reviewer_detail as with_reviewer_detail
from sandbox_executor.review_report_dispositions import (
    DISPOSITIONS,
    MAX_PATH_CHARS,
    MAX_SUMMARY_CHARS,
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
from sandbox_executor.review_report_dispositions import MAX_BLOCK_ENTRIES as MAX_BLOCK_ENTRIES
from sandbox_executor.review_report_dispositions import NOT_SUPPLIED as NOT_SUPPLIED
from sandbox_executor.review_report_dispositions import (
    _disposition_from_mapping as _disposition_from_mapping,
)
from sandbox_executor.review_report_dispositions import (
    _positive_line_number as _positive_line_number,
)
from sandbox_executor.review_report_sections import (
    _HEX_SHA,
    _SHORT_SHA_CHARS,
    _breakdown,
    _checks_line,
    _ci_state,
    _clean_approval,
    _evaluation_subject,
    _heading,
    _iteration_history_section,
    _mergeability_word,
    _report_body_sections,
    _role_section,
    _severity_counts,
    report_approves,
)
from sandbox_executor.review_report_sections import _ci_summary as _ci_summary
from sandbox_executor.review_report_sections import render_reviewer_line as render_reviewer_line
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

CLOSING_NOTICE = "Stage 5 calibration will be added to this PR before merge. Merging remains with the human maintainer."
_GITHUB_SLUG = re.compile(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$")
_PR_URL_NUMBER = re.compile(r"/pull/(\d+)")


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


def _approval_stamp(repo_dir: str, consensus_data: Mapping[str, Any]) -> str:
    carried_to = str(consensus_data.get("carried_to") or "").strip()
    return approval_stamp(
        carried_to or _target_commit(repo_dir, consensus_data),
        consensus_data.get("ci_checks") or {},
        fingerprint=consensus_data.get("approval_fingerprint"),
        carried_from=consensus_data.get("carried_from") if carried_to else None,
    )


def _flaky_tests_lines(consensus_data: Mapping[str, Any]) -> list[str]:
    flaky_ids = [test_id for test_id in consensus_data.get("flaky_test_ids") or () if isinstance(test_id, str)]
    if not flaky_ids:
        return []
    named = ", ".join(f"`{_inline(test_id, MAX_PATH_CHARS)}`" for test_id in flaky_ids[:MAX_BLOCK_ENTRIES])
    omitted = len(flaky_ids) - MAX_BLOCK_ENTRIES
    more = f" (+{omitted} more)" if omitted > 0 else ""
    return [
        "",
        f"**Flaky tests:** {named}{more} failed in the full suite and passed on every re-run of the failing ids; "
        "green CI checks of the head are still required.",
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
        *_flaky_tests_lines(consensus_data),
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
