from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from sandbox_executor.cli.commands._flow_terminal_evidence import ATTESTED_REASON, UNVERIFIED_REASONS
from sandbox_executor.cli.commands._flow_terminal_pr_section import ATTESTED_ROW_NOTE, acceptance_summary
from sandbox_executor.flow.issue_criteria import MET_ROW_RE, RESOLUTION_MARKER_PREFIX, normalised_criterion
from sandbox_executor.flow.issue_criteria import attestations as attestations

_EVIDENCE_SEPARATOR = ", "
UNTICKED_WITHOUT_NEW_EVIDENCE_REASON = "unticked after an earlier met report and no new evidence was cited"
_HELD_ROW_RE = re.compile(
    rf"^- unmet: (?P<criterion>.+?) \({re.escape(UNTICKED_WITHOUT_NEW_EVIDENCE_REASON)}"
    r"(?:; evidence: (?P<evidence>.+))?\)$",
    re.MULTILINE,
)


def resolution_marker(pr_number: str) -> str:
    return f"{RESOLUTION_MARKER_PREFIX}pr-{pr_number} -->"


def resolution_row(box: dict[str, Any]) -> str:
    if box["reason"] == UNTICKED_WITHOUT_NEW_EVIDENCE_REASON and box.get("held_evidence"):
        held_evidence = _EVIDENCE_SEPARATOR.join(box["held_evidence"])
        return f"- unmet: {box['text']} ({box['reason']}; evidence: {held_evidence})"
    if box["reason"] == ATTESTED_REASON:
        return f"- attested: {box['text']} ({ATTESTED_ROW_NOTE})"
    if box["met"] and box.get("evidence"):
        return f"- met: {box['text']} (evidence: {_EVIDENCE_SEPARATOR.join(box['evidence'])})"
    if box["met"]:
        return f"- met: {box['text']}"
    status = "not checked" if box["reason"] in UNVERIFIED_REASONS else "unmet"
    return f"- {status}: {box['text']} ({box['reason']})"


def earlier_met_rows(body: str, *, with_held: bool = False) -> dict[str, frozenset[str]]:
    rows: dict[str, frozenset[str]] = {}
    # why: a held row keeps the earlier met evidence, so a rerun still holds the unticked criterion
    for row_re in (MET_ROW_RE, _HELD_ROW_RE) if with_held else (MET_ROW_RE,):
        for row in row_re.finditer(body):
            cited = row.group("evidence").split(_EVIDENCE_SEPARATOR) if row.group("evidence") else ()
            rows[normalised_criterion(row.group("criterion"))] = frozenset(cited)
    return rows


def repeats_earlier_met_report(text: str, cited: Iterable[str], earlier_met: dict[str, frozenset[str]]) -> bool:
    earlier_evidence = earlier_met.get(normalised_criterion(text))
    return earlier_evidence is not None and set(cited) <= earlier_evidence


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
