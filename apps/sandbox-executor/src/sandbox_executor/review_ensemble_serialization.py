from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from sandbox_executor.review_ensemble_types import (
    ConsensusVerdict,
    ParsedTrailer,
    ReviewCounts,
    ReviewerResult,
    ReviewerStatus,
    ReviewerVerdict,
    ReviewFinding,
)


def serialize_reviewer_result(result: ReviewerResult) -> dict[str, Any]:
    findings_list = [
        {"severity": f.severity, "file": f.path, "line": f.line, "summary": f.summary} for f in result.findings
    ]
    payload: dict[str, Any] = {
        "index": result.index,
        "agent": result.agent,
        "model": result.model,
        "status": str(result.status),
        "verdict": str(result.verdict) if result.verdict else None,
        "counts": {
            "critical": result.counts.critical,
            "important": result.counts.important,
            "nit": result.counts.nit,
        },
        "findings": findings_list,
        "report_path": result.report_path,
        "failure_reason": result.failure_reason,
    }
    if result.elapsed_seconds is not None:
        payload["elapsed_seconds"] = result.elapsed_seconds
    if result.guard_flags:
        payload["guard_flags"] = list(result.guard_flags)
    if result.copy_seconds is not None:
        payload["copy_seconds"] = result.copy_seconds
    if result.diff_paths is not None:
        payload["diff_paths"] = result.diff_paths
    return payload


def _deserialize_finding(item: Mapping[str, Any]) -> ReviewFinding:
    sev = str(item.get("severity", "")).lower()
    if sev not in ("critical", "important", "nit"):
        raise ValueError(f"Invalid finding severity: {sev}")
    file_path = str(item.get("file") or item.get("path") or "").strip()
    if not file_path:
        raise ValueError("Finding missing target file path")
    raw_line = item.get("line")
    line = int(raw_line) if raw_line is not None and not isinstance(raw_line, bool) else None
    summary = str(item.get("summary") or "").strip()
    return ReviewFinding(severity=sev, path=file_path, line=line, summary=summary)


def _deserialize_counts(data: Mapping[str, Any]) -> ReviewCounts:
    def _parse_cnt(val: Any) -> int:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return 0
        return max(0, int(val))

    return ReviewCounts(
        critical=_parse_cnt(data.get("critical")),
        important=_parse_cnt(data.get("important")),
        nit=_parse_cnt(data.get("nit")),
    )


def _deserialize_non_negative_seconds(value: Any, field_name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Invalid {field_name}: {value!r}")
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError(f"Invalid {field_name}: {value!r}")
    return seconds


def _deserialize_non_negative_int(value: Any, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"Invalid {field_name}: {value!r}")
    return value


def _deserialize_guard_flags(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(flag, str) for flag in value):
        raise ValueError(f"Invalid guard_flags: {value!r}")
    return tuple(value)


def deserialize_reviewer_result(data: Mapping[str, Any]) -> ReviewerResult:
    raw_status = str(data.get("status", "")).upper()
    try:
        status = ReviewerStatus(raw_status)
    except ValueError as exc:
        raise ValueError(f"Invalid reviewer status: {raw_status}") from exc

    raw_verdict = data.get("verdict")
    verdict: ReviewerVerdict | None = None
    if raw_verdict:
        try:
            verdict = ReviewerVerdict(str(raw_verdict).upper())
        except ValueError as exc:
            raise ValueError(f"Invalid reviewer verdict: {raw_verdict}") from exc

    findings = tuple(_deserialize_finding(f) for f in data.get("findings", []))
    counts = _deserialize_counts(data.get("counts") or {})

    index = int(data.get("index", 1))
    agent = str(data.get("agent") or "unknown")
    model = str(data.get("model") or "unknown")
    report_path = str(data.get("report_path") or "")
    failure_reason = str(data.get("failure_reason") or "") or None
    elapsed_seconds = _deserialize_non_negative_seconds(data.get("elapsed_seconds"), "elapsed_seconds")
    guard_flags = _deserialize_guard_flags(data.get("guard_flags"))
    copy_seconds = _deserialize_non_negative_seconds(data.get("copy_seconds"), "copy_seconds")
    diff_paths = _deserialize_non_negative_int(data.get("diff_paths"), "diff_paths")

    if status is ReviewerStatus.COMPLETED:
        if verdict is None:
            raise ValueError("Completed reviewer result missing verdict")
        parsed = ParsedTrailer(verdict=verdict, counts=counts, findings=findings)
        return replace(
            ReviewerResult.completed(index, agent, model, report_path, "", parsed),
            elapsed_seconds=elapsed_seconds,
            guard_flags=guard_flags,
            copy_seconds=copy_seconds,
            diff_paths=diff_paths,
        )

    return replace(
        ReviewerResult.failed(index, agent, model, report_path, failure_reason or "unknown failure"),
        elapsed_seconds=elapsed_seconds,
        guard_flags=guard_flags,
        copy_seconds=copy_seconds,
        diff_paths=diff_paths,
    )


def serialize_review_outcome(
    reviewers: Sequence[ReviewerResult],
    verdict: ConsensusVerdict | None,
    error: str | None = None,
) -> dict[str, Any]:
    return {
        "ensemble_verdict": str(verdict) if verdict else None,
        "reviewers": [serialize_reviewer_result(r) for r in reviewers],
        "error": error,
    }


def deserialize_review_outcome(
    data: Mapping[str, Any],
) -> tuple[list[ReviewerResult], ConsensusVerdict | None, str | None]:
    error = data.get("error")
    raw_verdict = data.get("ensemble_verdict")
    verdict: ConsensusVerdict | None = None
    if raw_verdict:
        try:
            verdict = ConsensusVerdict(str(raw_verdict).upper())
        except ValueError:
            verdict = ConsensusVerdict.FAILED

    reviewers: list[ReviewerResult] = []
    for item in data.get("reviewers", []):
        try:
            reviewers.append(deserialize_reviewer_result(item))
        except (ValueError, TypeError, KeyError) as exc:
            return [], ConsensusVerdict.FAILED, f"Malformed reviewer result in transport: {exc}"

    return reviewers, verdict, str(error) if error else None
