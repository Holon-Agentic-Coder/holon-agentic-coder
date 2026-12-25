from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from sandbox_executor.flow.context import FlowContext

FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
CHECKBOX_RE = re.compile(r"^(\s*(?:[-*+]|\d+[.)])\s+\[)([ xX])(\]\s+)(.+)$")
RESOLUTION_MARKER_PREFIX = "<!-- holon-acceptance-sync:"
STRUCK_RE = re.compile(r"~~.*?~~")
_SLICE_SUFFIX = re.compile(r"\(slice: [^)]*\)$")
_PAIRED_MARKUP = ("**", "__", "*", "_")
_MIN_PARTIAL_MATCH_WORDS = 3
_SUPERSEDED_BY_REFERENCE_RE = re.compile(
    r"[(\[]?superseded by (?:(?:PR )?#[1-9]\d*|https?://[^\s)\]]+|maintainer decision \d{4}-\d{2}-\d{2})[)\].,;:!]*",
    re.IGNORECASE,
)
_ISSUE_COMMENT_URL_RE = re.compile(r"issuecomment-(\d+)")
_CLOSING_ISSUE_NUM_RE = re.compile(r"#?(\d+)\s*$")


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
    for raw in (context.closing_issue, context.intent_data.get("work_item")):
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


def without_paired_markup(token: str) -> str:
    for _layer in range(2):
        marker = next(
            (m for m in _PAIRED_MARKUP if len(token) > 2 * len(m) and token.startswith(m) and token.endswith(m)), None
        )
        if marker is not None:
            token = token[len(marker) : -len(marker)]
        elif token.startswith("[") and token.endswith("]"):
            token = token[1:-1]
    return token


def split_slice_annotation(text: str) -> tuple[str, str | None]:
    stripped = text.strip()
    annotation = _SLICE_SUFFIX.search(stripped)
    if annotation is None:
        return stripped, None
    target = annotation.group(0).removeprefix("(slice:").removesuffix(")").strip()
    return stripped[: annotation.start()].rstrip(), target or None


def normalised_criterion(text: str) -> str:
    live_wording = STRUCK_RE.sub("", text).replace("`", "")
    single_spaced = " ".join(live_wording.split()).removesuffix(".")
    without_annotation, _slice_target = split_slice_annotation(single_spaced)
    return without_annotation.removesuffix(".")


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


def _is_judged_by_another_record(
    box: dict[str, Any], intent_criteria: tuple[str, ...], attested: frozenset[str]
) -> bool:
    text = str(box["text"])
    _criterion, slice_target = split_slice_annotation(text)
    if slice_target is not None or is_superseded(text):
        return True
    if not is_among_intent_criteria(text, intent_criteria):
        return True
    return bool(box["checked"]) and normalised_criterion(text) in attested


def asked_criteria(
    boxes: Iterable[dict[str, Any]], intent_criteria: tuple[str, ...], attested_texts: Iterable[str]
) -> list[dict[str, Any]]:
    attested = frozenset(attested_texts)
    return [box for box in boxes if not _is_judged_by_another_record(box, intent_criteria, attested)]
