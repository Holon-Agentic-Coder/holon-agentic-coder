from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from sandbox_executor.cli.commands._flow_terminal_pr_section import ATTESTED_ROW_NOTE, acceptance_summary
from sandbox_executor.flow.criterion_evidence import (
    EVIDENCE_MARKER_PREFIX,
    EVIDENCE_SEPARATOR,
)
from sandbox_executor.flow.criterion_evidence import (
    UNTICKED_WITHOUT_NEW_EVIDENCE_REASON as UNTICKED_WITHOUT_NEW_EVIDENCE_REASON,
)
from sandbox_executor.flow.criterion_evidence import (
    earlier_met_rows as earlier_met_rows,
)
from sandbox_executor.flow.criterion_evidence import (
    earlier_resolution_body as earlier_resolution_body,
)
from sandbox_executor.flow.criterion_evidence import (
    repeats_earlier_met_report as repeats_earlier_met_report,
)
from sandbox_executor.flow.criterion_evidence import (
    resolution_marker as resolution_marker,
)
from sandbox_executor.flow.issue_criteria import attestations as attestations
from sandbox_executor.flow.issue_criteria import normalised_criterion
from sandbox_executor.flow.review.acceptance_gate_rules import ATTESTED_REASON, UNVERIFIED_REASONS


def resolution_row(box: dict[str, Any]) -> str:
    if box["reason"] == UNTICKED_WITHOUT_NEW_EVIDENCE_REASON and box.get("held_evidence"):
        held_evidence = EVIDENCE_SEPARATOR.join(
            item.replace("\r\n", " ").replace("\n", " ") for item in box["held_evidence"]
        )
        return f"- unmet: {box['text']} ({box['reason']}; evidence: {held_evidence})"
    if box["reason"] == ATTESTED_REASON:
        return f"- attested: {box['text']} ({ATTESTED_ROW_NOTE})"
    if box["met"] and box.get("evidence"):
        cited = EVIDENCE_SEPARATOR.join(item.replace("\r\n", " ").replace("\n", " ") for item in box["evidence"])
        return f"- met: {box['text']} (evidence: {cited})"
    if box["met"]:
        return f"- met: {box['text']}"
    status = "not checked" if box["reason"] in UNVERIFIED_REASONS else "unmet"
    return f"- {status}: {box['text']} ({box['reason']})"


def resolution_evidence_marker(
    evaluated: Iterable[Mapping[str, Any]], earlier_met: Mapping[str, Iterable[str]]
) -> str | None:
    met_map: dict[str, list[str]] = {}
    held_map: dict[str, list[str]] = {}
    for box in evaluated:
        key = normalised_criterion(str(box["text"]))
        if box["met"]:
            # why: evidence of every earlier met report stays known, so citing an older item again is never new evidence
            met_map[key] = list(dict.fromkeys((*earlier_met.get(key, ()), *(box.get("evidence") or ()))))
        elif "held_evidence" in box:
            held_map[key] = list(box["held_evidence"] or ())
    if not met_map and not held_map:
        return None
    encoded = json.dumps({"met": met_map, "held": held_map}, sort_keys=True).replace("-->", "--\\u003e")
    return f"{EVIDENCE_MARKER_PREFIX}{encoded} -->"


def resolution_heading(evaluated: list[dict[str, Any]]) -> str:
    if not evaluated:
        return acceptance_summary(evaluated)
    return "All acceptance criteria met" if all(b["met"] for b in evaluated) else "Acceptance criteria partially met"


def resolution_header(pr_number: str, head_sha: str, evaluated: list[dict[str, Any]]) -> str:
    verified_at_head = f"verified against PR #{pr_number} at head `{head_sha}`"
    attested_count = sum(1 for box in evaluated if box["reason"] == ATTESTED_REASON)
    if not attested_count:
        return f"**{resolution_heading(evaluated)}** — {verified_at_head}."
    diff_verified_count = len(evaluated) - attested_count
    return (
        f"**{resolution_heading(evaluated)}** — {diff_verified_count} {verified_at_head};"
        f" {attested_count} {ATTESTED_ROW_NOTE}."
    )
