from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.acceptance_contract import normalised_criterion

DELIVERS_KEY = "delivers"

_CRITERIA_KEY = "acceptance_criteria"
_SECTION_HEADING = "## Acceptance criteria of the intent, numbered"
_DELIVERS_REQUEST = (
    "Only if this plan splits the work with a sub-intent list: give every item of that list one indented nested "
    "bullet `Delivers:` with the comma-separated numbers of the criteria above that this part completes alone, for "
    "example `  - Delivers: 1, 3`. A criterion that needs several parts, or that names a file another part changes, "
    "is named by no item; it is judged on the combined pull request."
)
_NESTED_BULLET_RE = re.compile(r"^[-*+]\s+(?P<text>.*)$", re.DOTALL)
_DELIVERS_LABEL_RE = re.compile(
    r"^(?:Delivers:|(?P<bold>\*\*|__)Delivers(?::(?P=bold)|(?P=bold):))\s*(?P<entries>.*)$",
    re.IGNORECASE | re.DOTALL,
)
_ENTRY_SEPARATOR = ","
_OWNED_TEXT_SEPARATOR = "; "


def intent_acceptance_criteria(intent_data: Mapping[str, Any]) -> tuple[str, ...]:
    listed = intent_data.get(_CRITERIA_KEY)
    if not isinstance(listed, list) or not listed or not all(isinstance(criterion, str) for criterion in listed):
        return ()
    return tuple(listed)


def numbered_criteria_section(intent_data: Mapping[str, Any]) -> str:
    criteria = intent_acceptance_criteria(intent_data)
    if not criteria:
        return ""
    numbered = "\n".join(f"{number}. {' '.join(text.split())}" for number, text in enumerate(criteria, start=1))
    return f"\n\n{_SECTION_HEADING}\n\n{numbered}\n\n{_DELIVERS_REQUEST}\n"


# why: the formatter wraps a long bullet, so the lines up to the next bullet are one bullet
def _detail_blocks(detail_lines: Sequence[str]) -> list[list[str]]:
    blocks: list[list[str]] = []
    for line in detail_lines:
        if _NESTED_BULLET_RE.match(line.strip()) or not blocks:
            blocks.append([line])
        else:
            blocks[-1].append(line)
    return blocks


def _entries_of_delivers_bullet(block: Sequence[str]) -> list[str] | None:
    bullet = _NESTED_BULLET_RE.match(" ".join(block).strip())
    label = _DELIVERS_LABEL_RE.match(bullet.group("text")) if bullet else None
    if label is None:
        return None
    return [entry.strip() for entry in label.group("entries").strip().removesuffix(".").split(_ENTRY_SEPARATOR)]


def _description_showing_texts(first_line: str, blocks: Sequence[Sequence[str]], owned: Sequence[str]) -> str:
    lines = [first_line]
    texts_shown = False
    for block in blocks:
        if _entries_of_delivers_bullet(block) is None:
            lines.extend(block)
        elif not texts_shown:
            lines.append(f"- Delivers: {_OWNED_TEXT_SEPARATOR.join(' '.join(text.split()) for text in owned)}")
            texts_shown = True
    return "\n".join(lines)


def _resolved_item(item: Mapping[str, Any], criterion_by_number: Mapping[str, str]) -> tuple[dict[str, Any], list[str]]:
    first_line, *detail_lines = str(item.get("description") or "").split("\n")
    blocks = _detail_blocks(detail_lines)
    entries = [entry for block in blocks for entry in _entries_of_delivers_bullet(block) or ()]
    # why: an entry counts only when it is one of the listed numbers, so a range, a word or a note owns nothing
    numbers = [(entry, entry.lstrip("0")) for entry in entries]
    owned = list(
        dict.fromkeys(criterion_by_number[number] for _entry, number in numbers if number in criterion_by_number)
    )
    name = str(item.get("slug") or item.get("goal") or "")
    warnings = [
        f"sub-intent '{name}': the Delivers entry {entry!r} is not one number from 1 to {len(criterion_by_number)} "
        "and owns no criterion"
        for entry, number in numbers
        if number not in criterion_by_number
    ]
    unowned = {key: value for key, value in item.items() if key != DELIVERS_KEY}
    if not owned:
        warnings.append(
            f"sub-intent '{name}': no nested Delivers bullet names a criterion this part completes alone, so no "
            "criterion is asked of this part"
        )
        return unowned, warnings
    description = _description_showing_texts(first_line, blocks, owned)
    return {**unowned, "description": description, DELIVERS_KEY: owned}, warnings


def resolve_sub_intent_delivers(
    sub_intents: Sequence[Mapping[str, Any]], criteria: Sequence[str]
) -> tuple[list[dict[str, Any]], list[str]]:
    criterion_by_number = {str(number): text for number, text in enumerate(criteria, start=1)}
    resolved_items: list[dict[str, Any]] = []
    warnings: list[str] = []
    for item in sub_intents:
        resolved, item_warnings = _resolved_item(item, criterion_by_number)
        resolved_items.append(resolved)
        warnings.extend(item_warnings)
    return resolved_items, warnings


# why: the line may name a text that a second part names too, so a text about the part shows the owners another way
def description_without_recorded_owners(part: Mapping[str, Any]) -> str:
    description = str(part.get("description") or "")
    if not isinstance(part.get(DELIVERS_KEY), list):
        return description
    first_line, *detail_lines = description.split("\n")
    kept = [
        line for block in _detail_blocks(detail_lines) if _entries_of_delivers_bullet(block) is None for line in block
    ]
    return "\n".join([first_line, *kept])


def _is_damaged(part: Mapping[str, Any]) -> bool:
    if DELIVERS_KEY not in part:
        return False
    delivers = part[DELIVERS_KEY]
    return not isinstance(delivers, list) or not all(isinstance(text, str) for text in delivers)


def _named_criteria(part: Mapping[str, Any]) -> set[str]:
    return {normalised_criterion(text) for text in part.get(DELIVERS_KEY, ())}


def exclusive_owned_criteria(parts: Sequence[Mapping[str, Any]], position: int) -> tuple[str, ...]:
    # why: one damaged owner list may hide a second owner, so no part of that row is trusted to own alone
    if any(_is_damaged(part) for part in parts):
        return ()
    naming_parts = Counter(criterion for part in parts for criterion in _named_criteria(part))
    owned: dict[str, str] = {}
    for text in parts[position].get(DELIVERS_KEY, ()):
        criterion = normalised_criterion(text)
        if criterion and naming_parts[criterion] == 1:
            owned.setdefault(criterion, text)
    return tuple(owned.values())


def criteria_named_by_other_parts(parts: Sequence[Mapping[str, Any]], position: int) -> tuple[str, ...]:
    if any(_is_damaged(part) for part in parts):
        return ()
    other_parts = [part for place, part in enumerate(parts) if place != position]
    return tuple(text for part in other_parts for text in part.get(DELIVERS_KEY, ()) if normalised_criterion(text))
