#!/usr/bin/env python3
# why: standard library only and Python 3.9 syntax, so the gate runs on the runner's own python3.
from __future__ import annotations

import contextlib
import json
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from scripts.ci_bookkeeping_api import Opener, load_event
from scripts.ci_bookkeeping_chain import Decision
from scripts.ci_bookkeeping_gate import write_output
from scripts.ci_timing_gate import build_request, default_opener

__all__ = [
    "BUILDING_STATES",
    "RUN_RULES",
    "SKIP_RULES",
    "QueueEntry",
    "QueueFacts",
    "decide",
    "entry_from_node",
    "facts_from",
    "fetch_entries",
    "judge",
    "main",
    "parse_entries",
    "verdict_line",
]

RULE_NOT_MERGE_GROUP = "not-merge-group"
RULE_HEAD_OF_WINDOW = "head-of-window"
RULE_ENTRY_NOT_FOUND = "entry-not-found"
RULE_LOOKUP_FAILED = "lookup-failed"
RULE_LATER_ENTRY_BUILDING = "later-entry-building"
RUN_RULES = (RULE_NOT_MERGE_GROUP, RULE_HEAD_OF_WINDOW, RULE_ENTRY_NOT_FOUND, RULE_LOOKUP_FAILED)
SKIP_RULES = (RULE_LATER_ENTRY_BUILDING,)
BUILDING_STATES = frozenset({"AWAITING_CHECKS", "MERGEABLE"})
BRANCH_REF_PREFIX = "refs/heads/"
GRAPHQL_URL = "https://api.github.com/graphql"
ENTRIES_QUERY = (
    "query($owner: String!, $name: String!, $branch: String!) {"
    " repository(owner: $owner, name: $name) {"
    " mergeQueue(branch: $branch) {"
    " entries(first: 100) { nodes { position state headCommit { oid } } }"
    " } } }"
)
SKIP_SENTENCE = (
    "A later entry, built on a tree that holds this one, runs the macOS legs; this entry's macOS legs run on"
    " ubuntu-latest with their expensive steps skipped."
)


@dataclass(frozen=True)
class QueueFacts:
    event_name: str
    repository: str
    head_sha: str
    branch: str
    token: str = field(repr=False)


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


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _child(mapping: Mapping[str, object], key: str) -> Mapping[str, object]:
    value = mapping.get(key)
    return value if isinstance(value, dict) else {}


def facts_from(environ: Mapping[str, str], payload: Mapping[str, object]) -> QueueFacts:
    merge_group = _child(payload, "merge_group")
    base_ref = _text(merge_group.get("base_ref"))
    if base_ref.startswith(BRANCH_REF_PREFIX):
        base_ref = base_ref[len(BRANCH_REF_PREFIX) :]
    return QueueFacts(
        event_name=_text(environ.get("GITHUB_EVENT_NAME")),
        repository=_text(environ.get("GITHUB_REPOSITORY")),
        head_sha=_text(merge_group.get("head_sha")) or _text(environ.get("GITHUB_SHA")),
        branch=base_ref,
        token=_text(environ.get("GITHUB_TOKEN")),
    )


def fetch_entries(facts: QueueFacts, opener: Opener = default_opener) -> tuple[QueueEntry, ...]:
    if not facts.token:
        raise ValueError("the merge queue lookup has no token")
    owner, _, name = facts.repository.partition("/")
    if not owner or not name:
        raise ValueError("the repository is not owner/name")
    request = build_request(GRAPHQL_URL, facts.token)
    variables = {"owner": owner, "name": name, "branch": facts.branch}
    request.data = json.dumps({"query": ENTRIES_QUERY, "variables": variables}).encode("utf-8")
    request.add_header("Content-Type", "application/json")
    request.method = "POST"
    return parse_entries(json.loads(opener(request)))


def judge(facts: QueueFacts, opener: Opener = default_opener) -> Decision:
    if facts.event_name != "merge_group":
        return Decision(False, RULE_NOT_MERGE_GROUP, facts.event_name)
    try:
        entries = fetch_entries(facts, opener)
    except Exception as error:
        return Decision(False, RULE_LOOKUP_FAILED, type(error).__name__)
    return decide(facts.head_sha, entries)


def verdict_line(decision: Decision) -> str:
    return f"merge-queue-head: {'skip' if decision.skip else 'run'} ({decision.rule}): {decision.detail}"


def main(environ: Mapping[str, str] | None = None, opener: Opener = default_opener) -> int:
    env = os.environ if environ is None else environ
    try:
        decision = judge(facts_from(env, load_event(env.get("GITHUB_EVENT_PATH", ""))), opener)
        print(verdict_line(decision))
        if decision.skip:
            print(SKIP_SENTENCE)
        write_output(env, decision.skip)
    except (Exception, SystemExit) as error:
        # why: the queue step must never fail its job; whatever goes wrong ends in skip=false.
        print(verdict_line(Decision(False, RULE_LOOKUP_FAILED, type(error).__name__)))
        with contextlib.suppress(OSError):
            write_output(env, False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
