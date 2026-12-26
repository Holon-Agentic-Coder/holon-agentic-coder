from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from sandbox_executor.acceptance_contract import EVIDENCE_MARKER_PREFIX, REPORT_ORDER_KEY
from sandbox_executor.cli.commands._flow_terminal_pr_section import ATTESTED_ROW_NOTE, acceptance_summary
from sandbox_executor.cli.commands._flow_terminal_untick import is_stale_engine_tick
from sandbox_executor.flow.criterion_evidence import EVIDENCE_SEPARATOR, EarlierReports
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


def _evidence_section(box: Mapping[str, Any], key: str, earlier: EarlierReports) -> str | None:
    if box["met"]:
        return "met"
    if is_stale_engine_tick(box, earlier.engine_ticks):
        return "cleared"
    if box["was_checked"] and key in earlier.engine_ticks:
        return "met"
    # why: a tick the engine did not write is a person's, so removing it later asks for new evidence
    if key in earlier.met or (box["was_checked"] and key in earlier.cleared):
        return "held"
    return "cleared" if key in earlier.cleared else None


def resolution_evidence_marker(evaluated: Iterable[Mapping[str, Any]], earlier: EarlierReports) -> str | None:
    sections: dict[str, dict[str, list[str]]] = {"met": {}, "held": {}}
    for box in evaluated:
        key = normalised_criterion(str(box["text"]))
        section = _evidence_section(box, key, earlier)
        if section is None:
            continue
        named_now = (box.get("evidence") or ()) if box["met"] else earlier.engine_ticks.get(key, ())
        # why: evidence of every earlier met report stays known, so citing an older item again is never new evidence
        named = (*earlier.met.get(key, ()), *earlier.cleared.get(key, ()), *named_now)
        sections.setdefault(section, {})[key] = list(dict.fromkeys(named))
    if not any(sections.values()):
        return None
    encoded = json.dumps({**sections, REPORT_ORDER_KEY: earlier.next_order}, sort_keys=True).replace("-->", "--\\u003e")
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
