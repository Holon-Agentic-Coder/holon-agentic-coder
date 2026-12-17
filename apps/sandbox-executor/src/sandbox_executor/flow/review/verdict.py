from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from sandbox_executor.flow.review.adjudication import Adjudication
from sandbox_executor.flow.review.records import _reviewer_summary, render_reviewer_summary_line
from sandbox_executor.review_accounting import accounting_of, render_accounting_lines
from sandbox_executor.review_ensemble import (
    ConsensusVerdict,
    ReviewerResult,
    ReviewerStatus,
    ReviewerVerdict,
    decide_consensus,
)
from sandbox_executor.review_finding_outcomes import (
    REQUIRED_VERDICTS,
    undisposed_findings,
    verdict_count_ok,
)
from sandbox_executor.review_report import FindingDisposition, FindingRow, finding_signature, parse_reviewer_detail

logger = logging.getLogger(__name__)


def role_objections(reviewers: Sequence[ReviewerResult]) -> list[str]:
    objections: list[str] = []
    for result in reviewers:
        try:
            roles = parse_reviewer_detail(result).roles
        except Exception as exc:
            # why: fail closed: a role table that cannot be read counts as an objection.
            logger.warning("Reviewer %s role table parse failed (%s)", result.index, type(exc).__name__)
            objections.append(f"reviewer {result.index} role table unreadable")
            continue
        objections.extend(
            f"reviewer {result.index} {role.role} role CHANGES" for role in roles if role.verdict == "CHANGES"
        )
    return objections


def adjudication_mismatches(reviewers: Sequence[ReviewerResult], adjudication: Adjudication) -> list[str]:
    suppressed = {finding_signature(r.severity, r.path, r.line, r.summary): r.id for r in adjudication.suppressed}
    mismatches = []
    for result in reviewers:
        signatures = [finding_signature(f.severity, f.path, f.line, f.summary) for f in result.findings]
        if signatures and all(sig in suppressed for sig in signatures):
            ids = ", ".join(sorted({suppressed[sig] for sig in signatures}))
            mismatches.append(
                f"reviewer {result.index} returned {result.verdict} with {len(signatures)} finding(s) but would read "
                f"APPROVED after adjudication (suppressed: {ids})"
            )
    return mismatches


def consensus_blockers(
    reviewers: Sequence[ReviewerResult],
    container_verdict: ConsensusVerdict | None,
    adjudication: Adjudication,
    ci_blockers: Sequence[str] = (),
    acceptance_blockers: Sequence[str] = (),
) -> list[str]:
    objections = role_objections(reviewers) + adjudication_mismatches(reviewers, adjudication)
    return [
        *acceptance_blockers,
        *objections,
        *_container_verdict_blockers(reviewers, container_verdict, objections, ci_blockers),
    ]


def _container_verdict_blockers(
    reviewers: Sequence[ReviewerResult],
    container_verdict: ConsensusVerdict | None,
    objections: Sequence[str],
    ci_blockers: Sequence[str] = (),
) -> list[str]:
    if container_verdict is None or container_verdict is ConsensusVerdict.APPROVED:
        return []
    # why: a --skip-post container leaves pending CI to the host, so CHANGES_REQUESTED here is no objection
    clean_ensemble = bool(reviewers) and not objections and not not_approved_verdicts(reviewers)
    if container_verdict in (ConsensusVerdict.CHANGES_REQUESTED, ConsensusVerdict.PENDING_CI) and clean_ensemble:
        return [f"external CI blocker: {name}" for name in ci_blockers]
    return [f"reviewer container reported ensemble verdict {container_verdict}"]


def _verdict_count_blocker(reviewers: Sequence[ReviewerResult]) -> list[str]:
    count = sum(1 for result in reviewers if result.status is ReviewerStatus.COMPLETED)
    if verdict_count_ok(count):
        return []
    return [f"{count} reviewer verdict(s) returned; approval needs exactly {REQUIRED_VERDICTS}"]


def _finding_outcome_blockers(
    reviewers: Sequence[ReviewerResult],
    findings: Sequence[FindingRow],
    dispositions: Iterable[FindingDisposition],
) -> list[str]:
    blockers = _verdict_count_blocker(reviewers)
    ids = list(dict.fromkeys(row.id for row in undisposed_findings(findings, dispositions)))
    if ids:
        blockers.append(
            f"{len(ids)} finding(s) without a resolver outcome (applied with a commit or rejected with a reason): "
            f"{', '.join(ids)}"
        )
    return blockers


def decide_returned_consensus(
    reviewers: Sequence[ReviewerResult],
    ensemble_size: int,
    mergeable: bool | None,
    ci_green: bool | None,
    blockers: Sequence[str],
) -> ConsensusVerdict:
    verdict = decide_consensus(reviewers, ensemble_size, mergeable=mergeable, ci_green=ci_green)
    if verdict in (ConsensusVerdict.APPROVED, ConsensusVerdict.PENDING_CI) and blockers:
        return ConsensusVerdict.CHANGES_REQUESTED
    return verdict


def _summaries(reviewers: Sequence[ReviewerResult | Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [_reviewer_summary(r) if isinstance(r, ReviewerResult) else r for r in reviewers]


def _final_verdict(data: Mapping[str, Any]) -> str:
    return str(data.get("verdict")) if data.get("status") == str(ReviewerStatus.COMPLETED) else "FAILED"


def _roles_at_changes(data: Mapping[str, Any]) -> list[str]:
    roles = (data.get("review_data") or {}).get("roles") or []
    return [str(r.get("role")) for r in roles if isinstance(r, Mapping) and r.get("verdict") == "CHANGES"]


def render_final_verdicts(reviewers: Sequence[ReviewerResult | Mapping[str, Any]]) -> str:
    parts: list[str] = []
    for data in _summaries(reviewers):
        counts = data.get("counts") or {}
        tally = "/".join(str(counts.get(name, 0)) for name in ("critical", "important", "nit"))
        parts.append(f"Reviewer {data.get('index')} {_final_verdict(data)} ({tally})")
        parts.extend(f"Reviewer {data.get('index')} {role} role CHANGES" for role in _roles_at_changes(data))
    return "; ".join(parts) or "no reviewer returned a verdict"


def render_all_reviewer_verdicts(reviewers: Sequence[ReviewerResult | Mapping[str, Any]]) -> list[str]:
    lines: list[str] = []
    for data in _summaries(reviewers):
        counts = data.get("counts") or {}
        tally = (
            f"critical {counts.get('critical', 0)}, important {counts.get('important', 0)}, nit {counts.get('nit', 0)}"
        )
        lines.append(f"Reviewer {data.get('index')}: {_final_verdict(data)} ({tally})")
    return lines


def not_approved_verdicts(reviewers: Sequence[ReviewerResult | Mapping[str, Any]]) -> list[str]:
    not_approved: list[str] = []
    for data in _summaries(reviewers):
        if _final_verdict(data) != str(ReviewerVerdict.APPROVED) or any((data.get("counts") or {}).values()):
            not_approved.append(f"reviewer {data.get('index')} final verdict {_final_verdict(data)}")
        not_approved.extend(f"reviewer {data.get('index')} {role} role CHANGES" for role in _roles_at_changes(data))
    return not_approved


def review_loop_approved(loop_res: dict[str, Any]) -> bool:
    return (
        loop_res.get("ensemble_verdict") == str(ConsensusVerdict.APPROVED)
        and bool((loop_res.get("consensus") or {}).get("approved"))
        and not not_approved_verdicts(loop_res.get("reviewers") or [])
    )


def review_summary_lines(loop_res: dict[str, Any]) -> list[str]:
    reviewers = loop_res.get("reviewers") or []
    lines = [f"  Ensemble       : {loop_res.get('ensemble_verdict') or 'NOT RUN'}"]
    lines.extend(f"    {render_reviewer_summary_line(r)}" for r in reviewers)
    not_approved = not_approved_verdicts(reviewers)
    if not_approved:
        lines.append(f"  Not approved   : {'; '.join(not_approved)}")
    # why: legacy results and the sandboxed review loop carry no accounting, which renders as not recorded.
    lines.extend(render_accounting_lines(accounting_of(loop_res)))
    review_data = loop_res.get("review_data") or {}
    roles = (
        ", ".join(f"{r.get('role')} ({r.get('verdict')})" for r in review_data.get("roles") or []) or "none reported"
    )
    lines.append(f"  Roles          : {roles}; open findings: {len(review_data.get('findings') or [])}")
    return lines


def _ci_at_verdict_line(loop_res: Mapping[str, Any]) -> str:
    ci_checks = loop_res.get("ci_checks") or {}
    if ci_checks.get("measured") is False:
        return f"  CI at verdict  : not measured ({ci_checks.get('reason') or 'no reason recorded'})"
    return (
        f"  CI at verdict  : {ci_checks.get('total', 0)} total, {ci_checks.get('passed', 0)} passed, "
        f"{ci_checks.get('failed', 0)} failed, {ci_checks.get('pending', 0)} pending "
        f"({ci_checks.get('source', 'unknown')})"
    )


def _loop_status(
    consensus_reached: bool,
    verdict: ConsensusVerdict | None,
    failed: bool,
    is_dirty: bool,
    tests_not_measured: bool,
) -> str:
    if consensus_reached:
        return "approved"
    if failed or verdict is ConsensusVerdict.FAILED:
        return "failed"
    if is_dirty:
        return "conflicted_dirty"
    if tests_not_measured:
        return "not_measured"
    verdict_status = {
        ConsensusVerdict.CHANGES_REQUESTED: "changes_requested",
        ConsensusVerdict.PENDING_CI: "pending_ci",
    }
    return verdict_status.get(verdict, "rejected") if verdict is not None else "rejected"
