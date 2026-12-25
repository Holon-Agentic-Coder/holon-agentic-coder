from __future__ import annotations

from typing import Any

from sandbox_executor.flow.child_progress import _PARENT_AMENDMENT_KEY, MERGED, PENDING, sub_intent_item

ITEMS = [
    {"slug": "merged-child", "goal": "Add the parser"},
    {"slug": "halted-child", "goal": "Add the lexer", "description": "Lexer work"},
    {"slug": "pending-child", "description": "Wire the CLI"},
]
FIRST = {"goal": "First amended goal", "constraints": ["First constraint"], "acceptance_criteria": ["First check"]}
SECOND = {"goal": "Second amended goal", "constraints": ["Second constraint"], "acceptance_criteria": ["Second check"]}


def _payload(amendment: dict[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"sub_intents": [dict(item) for item in ITEMS]}
    if amendment is not None:
        payload[_PARENT_AMENDMENT_KEY] = amendment
    return payload


def test_a_child_not_merged_receives_the_amended_parent_section_after_its_own_goal():
    item = sub_intent_item(_payload(FIRST), {"index": 3, "status": PENDING})

    assert item["goal"] == (
        "Wire the CLI\n\nAmended parent intent:\nGoal: First amended goal\nConstraints:\n- First constraint\n"
        "Acceptance criteria:\n- First check"
    )
    assert item["description"] == "Wire the CLI"


def test_a_merged_child_and_a_payload_without_amendment_keep_the_recorded_item():
    assert sub_intent_item(_payload(FIRST), {"index": 1, "status": MERGED}) == ITEMS[0]
    assert sub_intent_item(_payload(), {"index": 2, "status": PENDING}) == ITEMS[1]


def test_a_second_amendment_replaces_the_first_and_never_rewrites_the_recorded_items():
    payload = _payload(FIRST)
    sub_intent_item(payload, {"index": 2, "status": PENDING})
    payload[_PARENT_AMENDMENT_KEY] = SECOND

    goal = sub_intent_item(payload, {"index": 2, "status": PENDING})["goal"]

    assert goal.count("Amended parent intent:") == 1
    assert "Second amended goal" in goal
    assert "First" not in goal
    assert payload["sub_intents"] == ITEMS


def test_a_goal_that_merely_mentions_an_amendment_is_kept_whole():
    payload = {"sub_intents": [{"slug": "a", "goal": "Amended parent intent handling"}], _PARENT_AMENDMENT_KEY: FIRST}

    assert sub_intent_item(payload, {"index": 1, "status": PENDING})["goal"].startswith(
        "Amended parent intent handling\n\nAmended parent intent:\nGoal: First amended goal"
    )
