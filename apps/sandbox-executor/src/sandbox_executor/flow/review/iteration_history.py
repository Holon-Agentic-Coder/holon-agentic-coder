from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.resolver_evidence import OPEN
from sandbox_executor.review_report_dispositions import (
    DISPOSITIONS,
    MAX_PATH_CHARS,
    MAX_SUMMARY_CHARS,
    FindingDisposition,
    _inline,
    _positive_line_number,
    finding_signature,
)

_FindingSig = tuple[str, str, int | None, str]
_MAX_ID_CHARS = 40
_MAX_COMMIT_SHA_CHARS = 40
_MAX_REASON_CHARS = 500


@dataclass(frozen=True)
class _DispositionIndex:
    by_action_id: dict[str, FindingDisposition]
    by_finding_id: dict[str, FindingDisposition]
    by_signature: dict[_FindingSig, FindingDisposition]


@dataclass(frozen=True)
class _ResolverRowIndex:
    by_action_id: dict[str, Mapping[str, Any]]
    by_finding_id: dict[str, Mapping[str, Any]]
    by_signature: dict[_FindingSig, Mapping[str, Any]]


def _prior_review_iteration(row: Mapping[str, Any], review_target: str, current_iteration: int) -> int | None:
    if row.get("entry_type") != "action" or row.get("action_origin") != "pr_review":
        return None
    if row.get("target") != review_target:
        return None
    raw_iter = row.get("review_iteration")
    if isinstance(raw_iter, int) and not isinstance(raw_iter, bool) and 1 <= raw_iter < current_iteration:
        return raw_iter
    return None


def _row_labels(row: Mapping[str, Any]) -> set[str]:
    raw = row.get("labels")
    if not isinstance(raw, list):
        return set()
    return {str(item).strip().lower() for item in raw if isinstance(item, str)}


def _is_finding_row(row: Mapping[str, Any]) -> bool:
    action_id = str(row.get("action_id") or "")
    return action_id.startswith("ACT-FIND") or "finding" in _row_labels(row)


def _is_resolver_row(row: Mapping[str, Any]) -> bool:
    action_id = str(row.get("action_id") or "")
    return action_id.startswith("ACT-RES") or "resolver" in _row_labels(row)


def _read_prior_review_rows(
    exec_file: str | Path,
    review_target: str,
    current_iteration: int,
) -> tuple[dict[int, list[dict[str, Any]]], dict[int, list[dict[str, Any]]]]:
    findings_by_iter: dict[int, list[dict[str, Any]]] = {}
    resolver_by_iter: dict[int, list[dict[str, Any]]] = {}
    try:
        rows = read_merged_rows(str(exec_file))
    except OSError:
        return findings_by_iter, resolver_by_iter
    for parsed in rows:
        iteration = _prior_review_iteration(parsed, review_target, current_iteration)
        if iteration is None:
            continue
        if _is_finding_row(parsed):
            findings_by_iter.setdefault(iteration, []).append(parsed)
        elif _is_resolver_row(parsed):
            resolver_by_iter.setdefault(iteration, []).append(parsed)
    return findings_by_iter, resolver_by_iter


def _finding_ids(row: Mapping[str, Any]) -> list[str]:
    raw = row.get("review_finding_ids")
    if not isinstance(raw, list):
        return []
    return [clean for item in raw if (clean := _inline(item, _MAX_ID_CHARS))]


def _index_dispositions(dispositions: Sequence[FindingDisposition]) -> _DispositionIndex:
    by_action_id: dict[str, FindingDisposition] = {}
    by_finding_id: dict[str, FindingDisposition] = {}
    by_signature: dict[_FindingSig, FindingDisposition] = {}
    for item in dispositions:
        if item.introduced_by_action_id:
            by_action_id.setdefault(item.introduced_by_action_id, item)
        if item.id:
            by_finding_id.setdefault(item.id, item)
        sig = finding_signature(item.severity, item.path, item.line, item.summary)
        by_signature.setdefault(sig, item)
    return _DispositionIndex(by_action_id, by_finding_id, by_signature)


def _index_resolver_rows(rows: Sequence[Mapping[str, Any]]) -> _ResolverRowIndex:
    by_action_id: dict[str, Mapping[str, Any]] = {}
    by_finding_id: dict[str, Mapping[str, Any]] = {}
    by_signature: dict[_FindingSig, Mapping[str, Any]] = {}
    for row in rows:
        intro_id = str(row.get("introduced_by_action_id") or "").strip()
        if intro_id:
            by_action_id.setdefault(intro_id, row)
        for ident in _finding_ids(row):
            by_finding_id.setdefault(ident, row)
        if row.get("review_file") or row.get("error_context"):
            sig = finding_signature(
                row.get("review_severity"),
                row.get("review_file"),
                row.get("review_line"),
                row.get("error_context"),
            )
            by_signature.setdefault(sig, row)
    return _ResolverRowIndex(by_action_id, by_finding_id, by_signature)


def _lookup_disposition(
    index: _DispositionIndex,
    action_id: str,
    finding_id: str,
    sig: _FindingSig,
) -> FindingDisposition | None:
    if action_id and action_id in index.by_action_id:
        return index.by_action_id[action_id]
    if finding_id and finding_id in index.by_finding_id:
        return index.by_finding_id[finding_id]
    return index.by_signature.get(sig)


def _lookup_resolver_row(
    index: _ResolverRowIndex,
    action_id: str,
    finding_id: str,
    sig: _FindingSig,
) -> Mapping[str, Any] | None:
    if action_id and action_id in index.by_action_id:
        return index.by_action_id[action_id]
    if finding_id and finding_id in index.by_finding_id:
        return index.by_finding_id[finding_id]
    return index.by_signature.get(sig)


def _outcome_from_disposition(
    disp: FindingDisposition,
    res_row: Mapping[str, Any] | None,
) -> tuple[str, str | None, str | None, str | None]:
    outcome = disp.disposition if disp.disposition in DISPOSITIONS else OPEN
    commit_sha = _inline(disp.commit_sha, _MAX_COMMIT_SHA_CHARS) or None if outcome == "applied" else None
    raw_reason = disp.rejection_reason or (res_row.get("rejection_reason") if res_row else None)
    rejection_reason = _inline(raw_reason, _MAX_REASON_CHARS) or None if outcome == "rejected" else None
    raw_evidence = disp.evidence or (res_row.get("error_context") if res_row and outcome == OPEN else None)
    evidence = _inline(raw_evidence, _MAX_REASON_CHARS) or None
    return outcome, commit_sha, rejection_reason, evidence


def _outcome_from_resolver_row(res_row: Mapping[str, Any]) -> tuple[str, str | None, str | None, str | None]:
    raw_disp = str(res_row.get("review_disposition") or "").strip().lower()
    outcome = raw_disp if raw_disp in DISPOSITIONS else OPEN
    commit_sha = _inline(res_row.get("commit_sha"), _MAX_COMMIT_SHA_CHARS) or None if outcome == "applied" else None
    raw_reason = res_row.get("rejection_reason") or res_row.get("error_context")
    rejection_reason = _inline(raw_reason, _MAX_REASON_CHARS) or None if outcome == "rejected" else None
    raw_evidence = res_row.get("evidence") or (res_row.get("error_context") if outcome == OPEN else None)
    evidence = _inline(raw_evidence, _MAX_REASON_CHARS) or None
    return outcome, commit_sha, rejection_reason, evidence


def _apply_disposition_fallbacks(
    sig: _FindingSig,
    disp: FindingDisposition | None,
) -> tuple[str, str, int | None, str]:
    severity, path, line, summary = sig
    if disp is None:
        return severity, path, line, summary
    if not path and disp.path:
        path = _inline(disp.path, MAX_PATH_CHARS)
    if line is None and disp.line is not None:
        line = _positive_line_number(disp.line)
    if not summary and disp.summary:
        summary = _inline(disp.summary, MAX_SUMMARY_CHARS)
    return severity, path, line, summary


def _resolve_outcome(
    disp: FindingDisposition | None,
    res_row: Mapping[str, Any] | None,
) -> tuple[str, str | None, str | None, str | None]:
    if disp is not None:
        return _outcome_from_disposition(disp, res_row)
    if res_row is not None:
        return _outcome_from_resolver_row(res_row)
    return OPEN, None, None, None


def _build_history_finding(
    row: Mapping[str, Any],
    disp_index: _DispositionIndex,
    iter_res_index: _ResolverRowIndex,
    fallback_res_index: _ResolverRowIndex,
) -> tuple[_FindingSig, dict[str, Any]]:
    action_id = str(row.get("action_id") or "").strip()
    ids = _finding_ids(row)
    finding_id = ids[0] if ids else ""
    raw_summary = row.get("error_context") or row.get("action") or ""
    sig = finding_signature(row.get("review_severity"), row.get("review_file"), row.get("review_line"), raw_summary)
    disp = _lookup_disposition(disp_index, action_id, finding_id, sig)
    res_row = _lookup_resolver_row(iter_res_index, action_id, finding_id, sig) or _lookup_resolver_row(
        fallback_res_index, action_id, finding_id, sig
    )
    severity, path, line, summary = _apply_disposition_fallbacks(sig, disp)
    outcome, commit_sha, rejection_reason, evidence = _resolve_outcome(disp, res_row)
    ident = finding_id or (disp.id if disp is not None else "") or action_id or "FIND-1"
    entry: dict[str, Any] = {
        "id": _inline(ident, _MAX_ID_CHARS) or "FIND-1",
        "severity": severity,
        "path": path,
        "line": line,
        "summary": summary,
        "disposition": outcome,
    }
    if commit_sha:
        entry["commit_sha"] = commit_sha
    if rejection_reason:
        entry["rejection_reason"] = rejection_reason
    if evidence:
        entry["evidence"] = evidence
    return finding_signature(severity, path, line, summary), entry


def _collect_iteration_history(
    exec_file: str | Path,
    review_target: str,
    current_iteration: int,
    dispositions: Sequence[FindingDisposition] = (),
) -> list[dict[str, Any]]:
    if current_iteration <= 1 or not review_target or not exec_file:
        return []
    findings_by_iter, resolver_by_iter = _read_prior_review_rows(exec_file, review_target, current_iteration)
    if not findings_by_iter:
        return []
    disp_index = _index_dispositions(dispositions)
    all_resolver_rows = [row for it in sorted(resolver_by_iter) for row in resolver_by_iter[it]]
    fallback_res_index = _index_resolver_rows(all_resolver_rows)
    history: list[dict[str, Any]] = []
    for iteration in sorted(findings_by_iter):
        iter_res_index = _index_resolver_rows(resolver_by_iter.get(iteration, ()))
        seen: set[_FindingSig] = set()
        entries: list[dict[str, Any]] = []
        for row in findings_by_iter[iteration]:
            sig, entry = _build_history_finding(row, disp_index, iter_res_index, fallback_res_index)
            if sig in seen:
                continue
            seen.add(sig)
            entries.append(entry)
        if entries:
            history.append({"iteration": iteration, "findings": entries})
    return history


collect_iteration_history = _collect_iteration_history
