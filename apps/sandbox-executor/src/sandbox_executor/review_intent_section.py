from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.ref_names import from_branch_ref
from sandbox_executor.split_part import SplitPart, split_part_of

INTENT_SECTION_HEADING = "### Effective Intent (Review and Resolve Against This Text)"
INTENT_TEXT_REVISION_PREFIX = "text1:"
INTENT_UNAVAILABLE = (
    "The intent text of this flow could not be read from the intent ledger at the head, so it is unavailable in this "
    "prompt; never guess the goal, the acceptance criteria, the constraints or the out-of-scope list."
)
_SECTION_END = "<!-- effective intent ends -->"
_LEAD = (
    "The change is held to this text and to nothing older: an amendment of the intent replaces the earlier goal, "
    "acceptance criteria, constraints and out-of-scope list."
)
_PART_LEAD = (
    "This flow delivers one part of a split intent. The goal and the criteria above may describe the whole parent "
    "intent: they are judged on the pull request of the parent, after every part is merged."
)
_OWNED_CRITERIA_TITLE = "Criteria of your part alone"
_OWNING_PART_LEAD = (
    f"This flow delivers one part of a split intent. The plan gives the criteria under '{_OWNED_CRITERIA_TITLE}' to "
    "this part and to no other part: they are judged on this pull request, where the acceptance check with the present "
    "card of the linked issue decides. Every other criterion of the parent intent is judged on the pull request of the "
    "parent, after every part is merged."
)
_OTHER_PARTS_RULE = (
    "Work that belongs to another part is not a finding: never ask for it and never build it here. A defect in the "
    "change of this part stays a finding."
)
_FIELDS = (
    ("goal", "Goal"),
    ("acceptance_criteria", "Acceptance criteria"),
    ("constraints", "Constraints"),
    ("out_of_scope", "Out of scope"),
)
_SECTION = re.compile(rf"\n*{re.escape(INTENT_SECTION_HEADING)}.*?{re.escape(_SECTION_END)}\n*", re.DOTALL)
_INTENT_LEDGER = os.path.join("holon-knowledge", "ledger", "intents.jsonl")


# why: a field text that held a marker of the section would end it early or start a second one
def _field_text(value: Any) -> str:
    entries = [value] if isinstance(value, str) else list(value) if isinstance(value, Sequence) else []
    texts = [str(entry).replace(INTENT_SECTION_HEADING, "").replace(_SECTION_END, "").strip() for entry in entries]
    listed = [text for text in texts if text]
    if isinstance(value, str):
        return "".join(listed)
    return "\n".join(f"- {text}" for text in listed)


def _part_fields(part: SplitPart) -> list[tuple[str, str]]:
    others = [
        f"{slug} ({place}): {' '.join(description.split())}"
        for place, parts in (("earlier part", part.earlier), ("later part", part.later))
        for slug, description in parts
    ]
    lead = _OWNING_PART_LEAD if part.owned_criteria else _PART_LEAD
    return [
        ("Your part", f"{lead}\n\n{_field_text(f'{part.slug}: {part.description}')}"),
        (_OWNED_CRITERIA_TITLE, _field_text(part.owned_criteria)),
        ("Other parts", f"{_field_text(others)}\n\n{_OTHER_PARTS_RULE}"),
    ]


def render_intent_section(intent: Mapping[str, Any] | None, repo_dir: str = "") -> str:
    fields = [(title, _field_text((intent or {}).get(key))) for key, title in _FIELDS]
    if (part := split_part_of(repo_dir, intent)) is not None:
        fields.extend(_part_fields(part))
    shown = [f"**{title}**\n\n{text}" for title, text in fields if text]
    if not shown:
        return ""
    return "\n\n".join([INTENT_SECTION_HEADING, _LEAD, *shown, _SECTION_END])


def intent_section_of(text: str) -> str:
    found = _SECTION.search(text or "")
    return found.group(0).strip("\n") if found else ""


def intent_section_revision(section: str) -> str:
    normalized = intent_section_of(section) or (section or "").strip()
    digest = hashlib.sha256(normalized.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    return f"{INTENT_TEXT_REVISION_PREFIX}{digest}"


# why: a text that holds no section and gets none stays byte-identical, so a saved pass of such a flow is still reused
def place_intent_section(text: str, section: str) -> str:
    given = text or ""
    kept = _SECTION.sub("\n\n", given).strip("\n") if _SECTION.search(given) else given
    if not section:
        return kept
    return "\n\n".join(part for part in (kept.rstrip("\n"), section) if part)


# why: a sub-intent's branch lies under its parent's, so the row of the longest branch is the flow's own row
def _own_intent_row(repo_dir: str, head_branch: str) -> Mapping[str, Any] | None:
    head = from_branch_ref(head_branch)
    try:
        rows = read_merged_rows(os.path.join(repo_dir, _INTENT_LEDGER))
    except (OSError, ValueError):
        return None
    own: Mapping[str, Any] | None = None
    for row in rows:
        branch = from_branch_ref(str(row.get("branch") or ""))
        if not branch or not (head == branch or head.startswith(f"{branch}/")):
            continue
        if own is None or len(branch) >= len(from_branch_ref(str(own.get("branch")))):
            own = row
    return own


def intent_section_at_head(repo_dir: str, head_branch: str) -> str:
    if not repo_dir or not os.path.isdir(repo_dir):
        return ""
    row = _own_intent_row(repo_dir, head_branch)
    if row is None:
        return f"{INTENT_SECTION_HEADING}\n\n{INTENT_UNAVAILABLE}\n\n{_SECTION_END}"
    return render_intent_section(row, repo_dir)
