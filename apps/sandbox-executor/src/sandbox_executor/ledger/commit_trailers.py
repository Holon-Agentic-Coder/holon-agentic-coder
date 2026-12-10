from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from sandbox_executor.ledger.row_schema import (
    _DEFAULT_ACTION_ORIGIN,
    VALID_DISPOSITIONS,
    VALID_ORIGINS,
    VALID_SEVERITIES,
)

_COMMIT_TRAILER_PATTERN = re.compile(
    r"^(action-origin|review-severity|review-iteration|review-finding-ids|review-disposition|rejection-reason|introduced-by-action-id|consulted-knowledge-ids):\s*(.+)$",
    re.MULTILINE | re.IGNORECASE,
)


def _handle_review_trailer(key: str, val: str, trailers: dict[str, Any]) -> None:
    if key == "review-severity":
        clean_val = val.lower()
        if clean_val in VALID_SEVERITIES:
            trailers["review_severity"] = clean_val
    if key == "review-iteration":
        try:
            parsed_iter = int(val)
            if parsed_iter >= 1:
                trailers["review_iteration"] = parsed_iter
        except ValueError:
            trailers["review_iteration"] = None
    if key == "review-finding-ids":
        parts = [p.strip() for p in re.split(r"[,;\s]+", val) if p.strip()]
        trailers["review_finding_ids"] = parts if parts else None
    if key == "review-disposition":
        clean_val = val.lower()
        if clean_val in VALID_DISPOSITIONS:
            trailers["review_disposition"] = clean_val


def _handle_trailer(key: str, val: str, trailers: dict[str, Any]) -> None:
    if key.startswith("review-"):
        _handle_review_trailer(key, val, trailers)
    elif key == "action-origin":
        clean_val = val.lower()
        trailers["action_origin"] = clean_val if clean_val in VALID_ORIGINS else _DEFAULT_ACTION_ORIGIN
    elif key == "consulted-knowledge-ids":
        parts = [p.strip() for p in re.split(r"[,;\s]+", val) if p.strip()]
        trailers["consulted_knowledge_ids"] = parts if parts else None
    elif key in ("rejection-reason", "introduced-by-action-id"):
        out_key = "rejection_reason" if key == "rejection-reason" else "introduced_by_action_id"
        trailers[out_key] = val if val else None


def parse_commit_trailers(commit_message: str) -> dict[str, Any]:
    trailers: dict[str, Any] = {
        "action_origin": _DEFAULT_ACTION_ORIGIN,
        "review_severity": None,
        "review_iteration": None,
        "review_finding_ids": None,
        "review_disposition": None,
        "rejection_reason": None,
        "introduced_by_action_id": None,
        "consulted_knowledge_ids": None,
    }
    if not commit_message:
        return trailers

    for match in _COMMIT_TRAILER_PATTERN.finditer(commit_message):
        _handle_trailer(match.group(1).lower(), match.group(2).strip(), trailers)

    return trailers


@dataclass(frozen=True, kw_only=True)
class CommitTrailers:
    review_severity: str | None = None
    review_iteration: int | None = None
    review_finding_ids: list[str] | None = None
    review_disposition: str | None = None
    rejection_reason: str | None = None
    introduced_by_action_id: str | None = None
    consulted_knowledge_ids: list[str] | None = None


def format_commit_trailers(action_origin: str = _DEFAULT_ACTION_ORIGIN, **trailers: Any) -> str:
    spec = CommitTrailers(**trailers)
    lines: list[str] = [f"Action-Origin: {action_origin}"]
    if spec.review_severity:
        lines.append(f"Review-Severity: {spec.review_severity}")
    if spec.review_iteration is not None:
        lines.append(f"Review-Iteration: {spec.review_iteration}")
    if spec.review_finding_ids:
        lines.append(f"Review-Finding-Ids: {', '.join(spec.review_finding_ids)}")
    if spec.review_disposition:
        lines.append(f"Review-Disposition: {spec.review_disposition}")
    if spec.rejection_reason:
        lines.append(f"Rejection-Reason: {spec.rejection_reason}")
    if spec.introduced_by_action_id:
        lines.append(f"Introduced-By-Action-Id: {spec.introduced_by_action_id}")
    if spec.consulted_knowledge_ids:
        lines.append(f"Consulted-Knowledge-IDs: {', '.join(spec.consulted_knowledge_ids)}")
    return "\n".join(lines)
