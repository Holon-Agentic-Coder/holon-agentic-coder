from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from sandbox_executor.intent_refresh import SELF_EXPLAINING_SENTENCE, goal_states_self_explaining_code

_HEADING = re.compile(r"^ *#{1,6}\s+(.*)$")
_ACCEPTANCE_HEADING_TEXT = re.compile(r"^acceptance", re.IGNORECASE)
_UNTICKED_ITEM = re.compile(r"^ *(?:[-*+]|\d+[.)]) \[ \] (.*)$")
_FENCE = re.compile(r"^ *```")
_NO_TITLE = "the issue has no title"
_NO_UNTICKED_ACCEPTANCE = (
    "the issue has no unticked acceptance checkbox under its Acceptance heading, "
    "so there is nothing to derive an intent from"
)


class IssueIntentError(ValueError):
    pass


def _heading_text(line: str) -> str | None:
    heading = _HEADING.match(line)
    return heading.group(1) if heading else None


def _unticked_item_text(line: str) -> str:
    item = _UNTICKED_ITEM.match(line)
    return item.group(1).strip() if item else ""


def acceptance_items(body: str) -> list[str]:
    items: list[str] = []
    in_fence = False
    in_section = False
    for line in body.splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        heading = _heading_text(line)
        if heading is not None:
            if in_section:
                break
            in_section = bool(_ACCEPTANCE_HEADING_TEXT.match(heading))
        elif in_section and (text := _unticked_item_text(line)):
            items.append(text)
    return items


def intent_from_issue(issue: Mapping[str, Any]) -> dict[str, Any]:
    goal = str(issue.get("title") or "").strip()
    if not goal:
        raise IssueIntentError(_NO_TITLE)
    criteria = acceptance_items(str(issue.get("body") or ""))
    if not criteria:
        raise IssueIntentError(_NO_UNTICKED_ACCEPTANCE)
    # why: intent_refresh refuses a resume whose goal lacks the sentence, so the seeded goal must state it.
    if not goal_states_self_explaining_code(goal):
        goal = f"{goal} {SELF_EXPLAINING_SENTENCE}"
    return {"work_item": issue["number"], "goal": goal, "acceptance_criteria": criteria}
