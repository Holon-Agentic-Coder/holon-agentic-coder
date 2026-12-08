from __future__ import annotations

import os
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, TypedDict, Unpack

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.git import EMPTY_DIFF_FAILURE_REASON
from sandbox_executor.ledger import ActionRecord, generate_action_id, try_append_action_record
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.review_ensemble import (
    ReviewCounts,
    ReviewerResult,
    ReviewerStatus,
    ReviewerVerdict,
    ReviewFinding,
)
from sandbox_executor.review_report import (
    finding_signature,
    parse_reviewer_detail,
    reviewer_detail_payload,
    with_reviewer_detail,
)

POSTING_ERROR_CONTEXT_MAX_CHARS = 2000


def _refused_review_result(review_target: str, last_iteration: int, label_budget: int, error: str) -> dict[str, Any]:
    # why: last_iteration is the latest pass label already run (0 on a fresh run), the units every result speaks.
    return {
        "target": review_target,
        "consensus": {
            "approved": False,
            "score": 0.0,
            "iterations": last_iteration,
            "passes": 0,
            "max_review_iterations": label_budget,
            "status": "rejected",
        },
        "halted_for_human": False,
        "human_merge_gate_enforced": False,
        "mergeability": {},
        "ci_checks": {},
        "trailers": "",
        "total_iterations": last_iteration,
        "max_iterations": label_budget,
        "findings": [],
        "severity": "critical",
        "posting": {},
        "pr": {"success": False, "skipped": True, "reason": EMPTY_DIFF_FAILURE_REASON},
        "error": error,
    }


def _bounded_error_context(detail: str) -> str:
    # why: redact before truncating, so a secret cut at the boundary cannot slip past the redaction patterns.
    detail = redact_agent_secrets(detail)
    if len(detail) > POSTING_ERROR_CONTEXT_MAX_CHARS:
        detail = detail[: POSTING_ERROR_CONTEXT_MAX_CHARS - 3] + "..."
    return detail


def _posting_failure_context(posting_res: dict[str, Any]) -> str:
    # why: post_pr_review_consensus() reports failures in its return value, never by raising.
    parts: list[str] = []
    for value in (posting_res.get("error"), posting_res.get("diagnostics")):
        if value:
            parts.append(str(value))
    for step in ("discussion_comment", "official_review"):
        step_res = posting_res.get(step)
        if isinstance(step_res, dict) and not step_res.get("success") and step_res.get("output"):
            parts.append(f"{step}: {step_res['output']}")
    unique_parts = list(dict.fromkeys(part.strip() for part in parts if part.strip()))
    detail = "; ".join(unique_parts) or "Consensus posting did not report success"
    return _bounded_error_context(detail)


def record_review_action(
    context: FlowContext,
    ledger_path: str,
    record: ActionRecord | dict[str, Any],
) -> dict[str, Any] | None:
    if isinstance(record, ActionRecord):
        label = f"Stage 4 review action {record.action_id}"
    else:
        label = f"Stage 4 review action {str(record.get('action_id') or '?').rsplit('-', 2)[0]}"
    # why: the canonical review provenance writer logs a failed append and never raises, so the review carries on.
    return try_append_action_record(ledger_path, record, label=label, preserve_shape=True, log_fn=context.log)


_SEVERITY_RANK = {"clean": 0, "nit": 1, "important": 2, "critical": 3}


def _worst_severity(*severities: str) -> str:
    return max(severities, key=lambda value: _SEVERITY_RANK.get(value, 0), default="clean")


def _reviewer_summary(result: ReviewerResult) -> dict[str, Any]:
    # why: the summary is logged and stored, so it never carries the reviewer's report text.
    findings_list = [
        {"severity": f.severity, "file": f.path, "line": f.line, "summary": f.summary} for f in result.findings
    ]
    return {
        "index": result.index,
        "agent": result.agent,
        "model": result.model,
        "status": str(result.status),
        "verdict": str(result.verdict) if result.verdict else None,
        "counts": {"critical": result.counts.critical, "important": result.counts.important, "nit": result.counts.nit},
        "findings": findings_list,
        "failure_reason": result.failure_reason,
        "review_data": reviewer_detail_payload(result),
    }


def _finding_from_summary(item: Any) -> ReviewFinding:
    if not isinstance(item, Mapping):
        raise TypeError("finding")
    sev, path, line, text = item["severity"], item["file"], item.get("line"), item["summary"]
    if not all(isinstance(v, str) for v in (sev, path, text)) or (line is not None and type(line) is not int):
        raise TypeError("finding")
    return ReviewFinding(sev, path, line, text)


def reviewer_from_summary(summary: Mapping[str, Any]) -> ReviewerResult | None:
    try:
        idx, agent, model = summary["index"], summary["agent"], summary["model"]
        counts_map, raw_findings, reason = summary["counts"], summary["findings"], summary.get("failure_reason")
        counts = ReviewCounts(*(counts_map[k] for k in ("critical", "important", "nit")))
        ints_ok = all(type(v) is int for v in (idx, counts.critical, counts.important, counts.nit))
        strs_ok = isinstance(agent, str) and isinstance(model, str) and (reason is None or isinstance(reason, str))
        seq_ok = isinstance(raw_findings, Sequence) and not isinstance(raw_findings, (str, bytes))
        if not (isinstance(summary, Mapping) and isinstance(counts_map, Mapping) and ints_ok and strs_ok and seq_ok):
            return None
        verdict = None if summary.get("verdict") is None else ReviewerVerdict(summary["verdict"])
        findings, status = tuple(_finding_from_summary(f) for f in raw_findings), ReviewerStatus(summary["status"])
        res = ReviewerResult(idx, agent, model, status, verdict, counts, findings, "", failure_reason=reason)
    except (KeyError, TypeError, ValueError):
        return None
    return with_reviewer_detail(res, summary.get("review_data"))


def _attach_transported_detail(
    reviewers: list[ReviewerResult], transported: Sequence[Any] | None
) -> list[ReviewerResult]:
    payloads = {item.get("index"): item.get("review_data") for item in transported or [] if isinstance(item, Mapping)}
    return [with_reviewer_detail(result, payloads.get(result.index)) for result in reviewers]


def _reviewer_finding_ids(result: ReviewerResult, iteration: int) -> list[str]:
    return [f"FIND-R{result.index}-{iteration:03d}-{n:02d}" for n in range(1, len(result.findings) + 1)]


def _review_row(  # noqa: PLR0913
    prefix: str,
    review_target: str,
    iteration: int,
    action: str,
    outcome: str,
    *,
    severity: str | None,
    finding_ids: list[str] | None,
    labels: list[str],
    error_context: str | None,
    **extra: Any,
) -> dict[str, Any]:
    kind = "FIND" if prefix == "ACT-FIND" else "ITR"
    row: dict[str, Any] = {
        "action_id": generate_action_id(prefix),
        "execution_id": f"REV-{kind}-{iteration}-{int(time.time())}",
        "action": action,
        "category": "code",
        "target": review_target,
        "outcome": outcome,
        "entry_type": "action",
        "action_origin": "pr_review",
        "review_severity": severity,
        "review_iteration": iteration,
        "review_finding_ids": finding_ids or None,
        "labels": labels,
        "error_context": error_context,
        **extra,
    }
    # why: rows keep the historical key order, so extra keys go before created_at.
    row["created_at"] = datetime.now(UTC).isoformat()
    return row


class _ReviewerRowOptions(TypedDict, total=False):
    finding_action_ids: dict[str, str] | None
    exec_file: str | None


def _record_reviewer_rows(
    context: FlowContext,
    review_target: str,
    iteration: int,
    results: list[ReviewerResult],
    **options: Unpack[_ReviewerRowOptions],
) -> None:
    finding_action_ids = options.get("finding_action_ids")
    exec_file = options.get("exec_file") or os.path.join(
        context.target_worktree, "holon-knowledge", "ledger", "executions.jsonl"
    )
    for result in results:
        summary = _reviewer_summary(result)
        clean = summary["verdict"] == str(ReviewerVerdict.APPROVED) and not result.counts.total and not result.findings
        finding_ids = _reviewer_finding_ids(result, iteration)
        worst = _worst_severity(*(finding.severity for finding in result.findings))
        record_review_action(
            context,
            exec_file,
            _review_row(
                "ACT-REV",
                review_target,
                iteration,
                f"Review Loop iteration {iteration} reviewer {result.index} {summary['status'].lower()}",
                "success" if clean else "failure",
                severity=None if worst == "clean" else worst,
                finding_ids=finding_ids,
                labels=["review", "reviewer", f"iteration-{iteration}"],
                error_context=_bounded_error_context(result.failure_reason) if result.failure_reason else None,
                review_reviewer_index=result.index,
                review_agent=result.agent,
                review_model=result.model,
                review_status=summary["status"],
                review_verdict=summary["verdict"],
                review_counts=summary["counts"],
            ),
        )
        detail_rows = parse_reviewer_detail(result).findings
        for idx, (finding_id, finding) in enumerate(zip(finding_ids, result.findings, strict=True)):
            find_row = _review_row(
                "ACT-FIND",
                review_target,
                iteration,
                f"Review Loop iteration {iteration} finding detected: {finding_id}",
                "failure",
                severity=finding.severity,
                finding_ids=[finding_id],
                labels=["review", "finding", f"iteration-{iteration}"],
                error_context=_bounded_error_context(finding.summary),
                review_reviewer_index=result.index,
                review_file=finding.path,
                review_line=finding.line,
            )
            record_review_action(context, exec_file, find_row)
            if finding_action_ids is not None:
                act_id = str(find_row["action_id"])
                finding_action_ids.setdefault(finding_id, act_id)
                sig_key = str(finding_signature(finding.severity, finding.path, finding.line, finding.summary))
                finding_action_ids.setdefault(sig_key, act_id)
                if idx < len(detail_rows):
                    d = detail_rows[idx]
                    finding_action_ids.setdefault(d.id, act_id)
                    finding_action_ids.setdefault(str(finding_signature(d.severity, d.path, d.line, d.summary)), act_id)


def _record_infrastructure_findings(  # noqa: PLR0913
    context: FlowContext,
    exec_file: str,
    review_target: str,
    iteration: int,
    finding_ids: list[str],
    note: str,
    finding_action_ids: dict[str, str] | None = None,
) -> None:
    for finding_id in finding_ids:
        row = _review_row(
            "ACT-FIND",
            review_target,
            iteration,
            f"Review Loop iteration {iteration} finding detected: {finding_id}",
            "failure",
            severity="critical" if finding_id.startswith("FIND-DIRTY") else "important",
            finding_ids=[finding_id],
            labels=["review", "finding", f"iteration-{iteration}"],
            error_context=note,
        )
        record_review_action(context, exec_file, row)
        if finding_action_ids is not None:
            act_id = str(row["action_id"])
            finding_action_ids.setdefault(finding_id, act_id)


def render_reviewer_summary_line(result: ReviewerResult | Mapping[str, Any]) -> str:
    data = _reviewer_summary(result) if isinstance(result, ReviewerResult) else result
    head = f"Reviewer {data.get('index')}: {data.get('agent')} / {data.get('model')}"
    if data.get("status") != str(ReviewerStatus.COMPLETED):
        return f"{head}: FAILED ({_bounded_error_context(str(data.get('failure_reason') or 'unknown failure'))})"
    counts = data.get("counts") or {}
    return (
        f"{head}: {data.get('verdict')} (critical {counts.get('critical', 0)}, "
        f"important {counts.get('important', 0)}, nit {counts.get('nit', 0)})"
    )


def _sequence_values(value: Any) -> Sequence[Any]:
    if isinstance(value, Sequence) and not isinstance(value, str):
        return value
    return ()


def _review_row_dedup_keys(row: Mapping[str, Any]) -> list[tuple[Any, str, Any, Any, Any]]:
    if row.get("entry_type") != "action" or row.get("action_origin") != "pr_review":
        return []
    labels = _sequence_values(row.get("labels"))
    reviewer_index = row.get("review_reviewer_index")
    action_id = str(row.get("action_id") or "")
    kinds: list[str] = []
    if "reviewer" in labels and reviewer_index is not None:
        kinds.append("reviewer")
    if "finding" in labels or action_id.startswith("ACT-FIND"):
        kinds.append("finding")
    if not kinds:
        return []
    finding_ids = _sequence_values(row.get("review_finding_ids")) or (None,)
    target = row.get("target")
    iteration = row.get("review_iteration")
    return [(target, kind, iteration, reviewer_index, finding_id) for kind in kinds for finding_id in finding_ids]


def find_duplicate_review_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    review_target: str | None = None,
) -> list[dict[str, Any]]:
    seen: dict[tuple[Any, str, Any, Any, Any], list[str]] = {}
    for row in rows:
        if review_target is not None and row.get("target") != review_target:
            continue
        action_id = str(row.get("action_id") or "")
        for key in _review_row_dedup_keys(row):
            seen.setdefault(key, []).append(action_id)
    return [
        {
            "kind": kind,
            "target": target,
            "review_iteration": iteration,
            "review_reviewer_index": reviewer_index,
            "finding_id": finding_id,
            "count": len(action_ids),
            "action_ids": action_ids,
        }
        for (target, kind, iteration, reviewer_index, finding_id), action_ids in seen.items()
        if len(action_ids) > 1
    ]
