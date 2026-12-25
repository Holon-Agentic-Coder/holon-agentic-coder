from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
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
_EVIDENCE_MARKER_PREFIX = "<!-- holon-acceptance-evidence:"
_EVIDENCE_MARKER_RE = re.compile(rf"{re.escape(_EVIDENCE_MARKER_PREFIX)}(?P<payload>.+?) -->")
_PYTEST_NODE_RE = re.compile(r"^[A-Za-z0-9_./-]+\.py(?:::[A-Za-z_][A-Za-z0-9_]*(?:\[[^\n]*\])?)+$")
_BARE_TEST_NAME_RE = re.compile(r"^(?:Test[A-Za-z0-9_]*::)?test_[A-Za-z0-9_]+(?:\[[^\n]*\])?$")


def resolution_marker(pr_number: str) -> str:
    return f"{RESOLUTION_MARKER_PREFIX}pr-{pr_number} -->"


def resolution_row(box: dict[str, Any]) -> str:
    if box["reason"] == UNTICKED_WITHOUT_NEW_EVIDENCE_REASON and box.get("held_evidence"):
        held_evidence = _EVIDENCE_SEPARATOR.join(
            item.replace("\r\n", " ").replace("\n", " ") for item in box["held_evidence"]
        )
        return f"- unmet: {box['text']} ({box['reason']}; evidence: {held_evidence})"
    if box["reason"] == ATTESTED_REASON:
        return f"- attested: {box['text']} ({ATTESTED_ROW_NOTE})"
    if box["met"] and box.get("evidence"):
        cited = _EVIDENCE_SEPARATOR.join(item.replace("\r\n", " ").replace("\n", " ") for item in box["evidence"])
        return f"- met: {box['text']} (evidence: {cited})"
    if box["met"]:
        return f"- met: {box['text']}"
    status = "not checked" if box["reason"] in UNVERIFIED_REASONS else "unmet"
    return f"- {status}: {box['text']} ({box['reason']})"


def resolution_evidence_marker(evaluated: Iterable[Mapping[str, Any]]) -> str | None:
    met_map: dict[str, list[str]] = {}
    held_map: dict[str, list[str]] = {}
    for box in evaluated:
        key = normalised_criterion(str(box["text"]))
        if box["met"]:
            met_map[key] = list(box.get("evidence") or ())
        elif box["reason"] == UNTICKED_WITHOUT_NEW_EVIDENCE_REASON and box.get("held_evidence"):
            held_map[key] = list(box["held_evidence"])
    if not met_map and not held_map:
        return None
    encoded = json.dumps({"met": met_map, "held": held_map}, sort_keys=True).replace("-->", "--\\u003e")
    return f"{_EVIDENCE_MARKER_PREFIX}{encoded} -->"


def _structured_evidence_rows(body: str, *, with_held: bool) -> dict[str, list[str]] | None:
    match = _EVIDENCE_MARKER_RE.search(body)
    if match is None:
        return None
    try:
        payload = json.loads(match.group("payload"))
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    sections = ("met", "held") if with_held else ("met",)
    rows: dict[str, list[str]] = {}
    for section in sections:
        entries = payload.get(section)
        if not isinstance(entries, dict):
            continue
        for key, items in entries.items():
            if isinstance(key, str) and isinstance(items, list) and all(isinstance(item, str) for item in items):
                rows[key] = list(items)
    return rows


def earlier_met_rows(body: str, *, with_held: bool = False) -> dict[str, list[str]]:
    structured = _structured_evidence_rows(body, with_held=with_held)
    if structured is not None:
        return structured
    rows: dict[str, list[str]] = {}
    # why: legacy resolution comments predate the structured evidence marker and remain readable
    for row_re in (MET_ROW_RE, _HELD_ROW_RE) if with_held else (MET_ROW_RE,):
        for row in row_re.finditer(body):
            cited = row.group("evidence").split(_EVIDENCE_SEPARATOR) if row.group("evidence") else []
            rows[normalised_criterion(row.group("criterion"))] = cited
    return rows


def _is_head_file_or_test(item: str, path_exists_at_head: Callable[[str], bool] | None) -> bool:
    plain = item.strip().removeprefix("./")
    if not plain:
        return False
    if path_exists_at_head is not None and path_exists_at_head(plain):
        return True
    if "\n" in plain or "\r" in plain:
        return False
    return _PYTEST_NODE_RE.fullmatch(plain) is not None or _BARE_TEST_NAME_RE.fullmatch(plain) is not None


def repeats_earlier_met_report(
    text: str,
    cited: Iterable[str],
    earlier_met: Mapping[str, Iterable[str]],
    *,
    path_exists_at_head: Callable[[str], bool] | None = None,
) -> bool:
    earlier_items = earlier_met.get(normalised_criterion(text))
    if earlier_items is None:
        return False
    earlier_list = list(earlier_items)
    new_items = [item for item in cited if item not in earlier_list]
    return not any(_is_head_file_or_test(item, path_exists_at_head) for item in new_items)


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
