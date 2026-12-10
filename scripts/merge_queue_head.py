#!/usr/bin/env python3
# why: standard library only and Python 3.9 syntax, so the gate runs on the runner's own python3.
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from scripts.ci_bookkeeping_chain import Decision

__all__ = [
    "BUILDING_STATES",
    "RUN_RULES",
    "SKIP_RULES",
    "QueueEntry",
    "decide",
    "entry_from_node",
    "parse_entries",
]

RULE_NOT_MERGE_GROUP = "not-merge-group"
RULE_HEAD_OF_WINDOW = "head-of-window"
RULE_ENTRY_NOT_FOUND = "entry-not-found"
RULE_LOOKUP_FAILED = "lookup-failed"
RULE_LATER_ENTRY_BUILDING = "later-entry-building"
RUN_RULES = (RULE_NOT_MERGE_GROUP, RULE_HEAD_OF_WINDOW, RULE_ENTRY_NOT_FOUND, RULE_LOOKUP_FAILED)
SKIP_RULES = (RULE_LATER_ENTRY_BUILDING,)
BUILDING_STATES = frozenset({"AWAITING_CHECKS", "MERGEABLE"})


@dataclass(frozen=True)
class QueueEntry:
    position: int
    state: str
    head_oid: str | None


def decide(head_sha: str, entries: Sequence[QueueEntry]) -> Decision:
    own = next((entry for entry in entries if entry.head_oid is not None and entry.head_oid == head_sha), None)
    if own is None:
        return Decision(False, RULE_ENTRY_NOT_FOUND, head_sha)
    later = [entry for entry in entries if entry.position > own.position and entry.state in BUILDING_STATES]
    if later:
        last = max(later, key=lambda entry: entry.position)
        detail = f"entry {own.position} is in the tree of entry {last.position} ({last.state})"
        return Decision(True, RULE_LATER_ENTRY_BUILDING, detail)
    return Decision(False, RULE_HEAD_OF_WINDOW, f"entry {own.position}")


def _mapping(value: object, what: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"the merge queue answer has no {what} object")
    return value


def entry_from_node(node: object) -> QueueEntry:
    fields = _mapping(node, "entry")
    position = fields.get("position")
    state = fields.get("state")
    head_commit = fields.get("headCommit")
    if not isinstance(position, int) or isinstance(position, bool) or not isinstance(state, str):
        raise ValueError("a merge queue entry has no position or state")
    if head_commit is None:
        return QueueEntry(position, state, None)
    oid = _mapping(head_commit, "headCommit").get("oid")
    if not isinstance(oid, str):
        raise ValueError("a merge queue entry has no head commit oid")
    return QueueEntry(position, state, oid)


def parse_entries(answer: object) -> tuple[QueueEntry, ...]:
    if not isinstance(answer, dict) or "errors" in answer:
        raise ValueError("the merge queue lookup was refused")
    level: object = answer
    for key in ("data", "repository", "mergeQueue", "entries"):
        level = _mapping(level, key).get(key)
    nodes = _mapping(level, "entries").get("nodes")
    if not isinstance(nodes, list):
        raise ValueError("the merge queue answer has no entry list")
    return tuple(entry_from_node(node) for node in nodes)
