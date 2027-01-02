from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from typing import Any

from sandbox_executor.acceptance_contract import STRUCK_RE, normalised_criterion, split_slice_annotation
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.adapter import parse_gh_json
from sandbox_executor.flow.github.forge import GitForge

FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
CHECKBOX_RE = re.compile(r"^(\s*(?:[-*+]|\d+[.)])\s+\[)([ xX])(\]\s+)(.+)$")
RESOLUTION_MARKER_PREFIX = "<!-- holon-acceptance-sync:"
_PAIRED_MARKUP = ("**", "__", "*", "_")
_MIN_PARTIAL_MATCH_WORDS = 3
_SUPERSEDED_BY_REFERENCE_RE = re.compile(
    r"[(\[]?superseded by (?:(?:PR )?#[1-9]\d*|https?://[^\s)\]]+|maintainer decision \d{4}-\d{2}-\d{2})[)\].,;:!]*",
    re.IGNORECASE,
)
_ISSUE_COMMENT_URL_RE = re.compile(r"issuecomment-(\d+)")
_CLOSING_ISSUE_NUM_RE = re.compile(r"#?(\d+)\s*$")
_RESOLUTION_MARKER_RE = re.compile(rf"{re.escape(RESOLUTION_MARKER_PREFIX)}pr-([1-9]\d*) -->")
MET_ROW_RE = re.compile(r"^- met: (?P<criterion>.+?)(?: \(evidence: (?P<evidence>.+)\))?$", re.MULTILINE)
_PARAGRAPH_BREAK_RE = re.compile(r"\n[ \t]*\n")
_CLOSED_MET_LINE_RE = re.compile(
    r"\s*Met: (?P<criterion>.+?) \(PR (?:#?[1-9]\d*|https://\S+/pull/[1-9]\d*) at head (?=[a-f]*\d)[0-9a-f]{7,40}\)\s*"
)
_NO_INTENT_MATCH_REASON = "no criterion of the intent matches it"
_SLICE_CARD_REASON = "its slice card delivers it"
_ATTESTED_REASON = "a merged pull request or a comment already attests it"
_SUPERSEDED = "superseded"


def is_engine_comment(body: str) -> bool:
    return RESOLUTION_MARKER_PREFIX in body


def comment_numeric_id(comment: dict[str, Any]) -> str | None:
    for key in ("databaseId", "id"):
        value = comment.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return str(value)
        if isinstance(value, str) and value.isdecimal() and int(value) > 0:
            return value
    url = comment.get("url")
    match = _ISSUE_COMMENT_URL_RE.search(url) if isinstance(url, str) else None
    return match.group(1) if match else None


def resolve_issue_number(context: FlowContext) -> int | None:
    # why: a stage context that carries no closing issue is linked only through the work item of its intent
    for raw in (getattr(context, "closing_issue", None), context.intent_data.get("work_item")):
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            return raw
        if isinstance(raw, str) and (m := _CLOSING_ISSUE_NUM_RE.search(raw.strip())) and (val := int(m.group(1))) > 0:
            return val
    return None


def parse_checkboxes(markdown: str, source: str, comment_id: str | None) -> list[dict[str, Any]]:
    boxes: list[dict[str, Any]] = []
    in_fence = False
    for idx, line in enumerate(markdown.splitlines()):
        if FENCE_RE.match(line):
            in_fence = not in_fence
        elif not in_fence and (m := CHECKBOX_RE.match(line)):
            row = {"source": source, "comment_id": comment_id, "line_index": idx}
            boxes.append({**row, "checked": m.group(2).lower() == "x", "text": m.group(4).strip()})
    return boxes


def collect_issue_boxes(issue_data: dict[str, Any]) -> list[dict[str, Any]]:
    boxes = parse_checkboxes(str(issue_data.get("body") or ""), "body", None)
    for comment in issue_data.get("comments") or []:
        if isinstance(comment, dict) and not is_engine_comment(body := str(comment.get("body") or "")):
            boxes.extend(parse_checkboxes(body, "comment", comment_numeric_id(comment)))
    return boxes


def intent_criteria(context: FlowContext) -> tuple[str, ...]:
    listed = context.intent_data.get("acceptance_criteria")
    if not isinstance(listed, list) or not all(isinstance(criterion, str) for criterion in listed):
        return ()
    return tuple(listed)


def _outer_brackets_pair(token: str) -> bool:
    if len(token) < 2 or not (token.startswith("[") and token.endswith("]")):
        return False
    depth = 0
    for char in token[:-1]:
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth <= 0:
                return False
    return depth == 1


def _strip_unpaired_brackets(token: str) -> str:
    if " " in token:
        return token
    while token.startswith("[") and token.count("[") > token.count("]"):
        token = token[1:]
    while token.endswith("]") and token.count("]") > token.count("["):
        token = token[:-1]
    return token


def without_paired_markup(token: str) -> str:
    for _layer in range(2):
        marker = next(
            (m for m in _PAIRED_MARKUP if len(token) > 2 * len(m) and token.startswith(m) and token.endswith(m)), None
        )
        if marker is not None:
            token = token[len(marker) : -len(marker)]
        elif _outer_brackets_pair(token):
            token = token[1:-1]
        token = _strip_unpaired_brackets(token)
    return token


def is_superseded(text: str) -> bool:
    if STRUCK_RE.match(text.lstrip()) is None:
        return False
    remainder, _slice_target = split_slice_annotation(STRUCK_RE.sub("", text).strip())
    live_remainder = without_paired_markup(remainder)
    return _SUPERSEDED_BY_REFERENCE_RE.fullmatch(live_remainder) is not None


def is_among_intent_criteria(text: str, intent_criteria: tuple[str, ...]) -> bool:
    if not intent_criteria:
        return True
    criterion = normalised_criterion(text)
    if not criterion:
        return False
    listed_criteria = [normalised_criterion(listed) for listed in intent_criteria]
    if criterion in listed_criteria:
        return True
    if len(criterion.split()) < _MIN_PARTIAL_MATCH_WORDS:
        return False
    whole_words = re.compile(rf"(?<!\w){re.escape(criterion)}(?!\w)")
    return any(whole_words.search(listed) for listed in listed_criteria)


def _reason_not_asked(box: dict[str, Any], intent_criteria: tuple[str, ...], attested: frozenset[str]) -> str | None:
    text = str(box["text"])
    if is_superseded(text):
        return _SUPERSEDED
    if box["checked"] and normalised_criterion(text) in attested:
        return _ATTESTED_REASON
    _criterion, slice_target = split_slice_annotation(text)
    if slice_target is not None:
        return _SLICE_CARD_REASON
    if not is_among_intent_criteria(text, intent_criteria):
        return _NO_INTENT_MATCH_REASON
    return None


def asked_criteria(
    boxes: Iterable[dict[str, Any]], intent_criteria: tuple[str, ...], attested_texts: Iterable[str]
) -> list[dict[str, Any]]:
    attested = frozenset(attested_texts)
    return [box for box in boxes if _reason_not_asked(box, intent_criteria, attested) is None]


def _counted_wording(box: dict[str, Any]) -> str:
    text = str(box["text"])
    return normalised_criterion(text) or text.strip()


def _held_at_the_gate_first(reasoned_box: tuple[dict[str, Any], str | None]) -> tuple[bool, bool]:
    box, reason = reasoned_box
    return bool(box["checked"]), reason != _NO_INTENT_MATCH_REASON


def _unasked_criteria(
    boxes: Iterable[dict[str, Any]], intent_criteria: tuple[str, ...], attested_texts: Iterable[str]
) -> tuple[dict[str, Any], ...]:
    attested = frozenset(attested_texts)
    reasoned = [(box, _reason_not_asked(box, intent_criteria, attested)) for box in boxes]
    counted = {_counted_wording(box) for box, reason in reasoned if reason is None}
    unasked: list[dict[str, Any]] = []
    # why: the terminal gate holds the pull request for an unticked box the intent does not match, so it stands first
    for box, reason in sorted(reasoned, key=_held_at_the_gate_first):
        wording = _counted_wording(box)
        if reason not in (None, _SUPERSEDED) and wording not in counted:
            counted.add(wording)
            unasked.append({**box, "reason": reason})
    return tuple(unasked)


def _closed_form_attestations(comment: str) -> set[str]:
    attested: set[str] = set()
    for paragraph in _PARAGRAPH_BREAK_RE.split(comment):
        matches = [_CLOSED_MET_LINE_RE.fullmatch(line) for line in paragraph.split("\n") if line.strip()]
        if matches and all(matches):
            attested |= {normalised_criterion(match.group("criterion")) for match in matches if match}
    return attested


def _met_rows_of_merged_pull_requests(
    engine_comments: Iterable[str],
    current_pr_number: str,
    ticked_criteria: set[str],
    pull_request_is_merged: Callable[[str], bool | None],
) -> tuple[set[str], set[str]]:
    merged_by_number: dict[str, bool | None] = {}
    attested: set[str] = set()
    unconfirmed: set[str] = set()
    for body in engine_comments:
        marker = _RESOLUTION_MARKER_RE.search(body)
        if marker is None or marker.group(1) == str(current_pr_number):
            continue
        met_rows = {normalised_criterion(row.group("criterion")) for row in MET_ROW_RE.finditer(body)}
        met_rows &= ticked_criteria
        number = marker.group(1)
        if met_rows and number not in merged_by_number:
            merged_by_number[number] = pull_request_is_merged(number)
        if met_rows and merged_by_number[number]:
            attested |= met_rows
        elif met_rows and merged_by_number[number] is None:
            unconfirmed |= met_rows
    return attested, unconfirmed - attested


def attestations(
    ticked_texts: Iterable[str],
    comment_bodies: Iterable[str],
    current_pr_number: str,
    pull_request_is_merged: Callable[[str], bool | None],
) -> tuple[frozenset[str], frozenset[str]]:
    ticked_criteria = {criterion for text in ticked_texts if (criterion := normalised_criterion(text))}
    bodies = list(comment_bodies)
    engine_comments = [body for body in bodies if is_engine_comment(body)]
    attested = {
        criterion for body in bodies if not is_engine_comment(body) for criterion in _closed_form_attestations(body)
    } & ticked_criteria
    pending = ticked_criteria - attested
    if not (pending and engine_comments):
        return frozenset(attested), frozenset()
    merged_rows, unconfirmed = _met_rows_of_merged_pull_requests(
        engine_comments, current_pr_number, pending, pull_request_is_merged
    )
    return frozenset(attested | merged_rows), frozenset(unconfirmed)


def pull_request_is_merged(github: GitForge, pr_number: str) -> bool | None:
    proc = github.gh(["pr", "view", str(pr_number), "--json", "state"])
    data = parse_gh_json(proc.stdout) if proc.returncode == 0 else None
    state = data.get("state") if isinstance(data, dict) else None
    return state == "MERGED" if isinstance(state, str) and state else None


def issue_attestations(
    issue_data: dict[str, Any], current_pr_number: str, is_merged: Callable[[str], bool | None]
) -> tuple[frozenset[str], frozenset[str]]:
    boxes = (box for box in collect_issue_boxes(issue_data) if not is_superseded(str(box["text"])))
    ticked_texts = [str(box["text"]) for box in boxes if box["checked"]]
    bodies = [str(c.get("body") or "") for c in issue_data.get("comments") or [] if isinstance(c, dict)]
    return attestations(ticked_texts, bodies, current_pr_number, is_merged)
