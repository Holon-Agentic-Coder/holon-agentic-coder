from __future__ import annotations

import json

import pytest

from tests.flow.test_ledger_every_merge_path import ROUTES, assert_refused_and_nothing_changed, run_route
from tests.flow.test_ledger_merge_paths import Case
from tests.ledger_conflict_repos import EXECUTIONS_FRAGMENT, LEDGER, PLANS_FRAGMENT

PLANS = "holon-knowledge/ledger/plans.jsonl"
INTENTS = "holon-knowledge/ledger/intents.jsonl"
HELD_AT = "2026-11-01T00:00:00Z"
OURS_AT = "2026-11-05T00:00:00Z"
OURS_AT_WITH_OFFSET = "2026-11-05T01:00:00+01:00"
OURS_LATER_AT = "2026-11-05T12:00:00Z"
THEIRS_AT = "2026-11-06T00:00:00Z"


def ledger_row(created_at: str, **fields: object) -> bytes:
    return json.dumps({**fields, "created_at": created_at}, separators=(",", ":")).encode() + b"\n"


EXECUTION = {"plan_branch": "I-1-x/P-2-y/_", "execution_id": "E-1", "entry_type": "summary", "ledger_revision": 1}
PLAN = {"intent_branch": "I-1-x/_", "plan_id": "P-1", "ledger_revision": 1}
OTHER_PLAN = PLAN | {"plan_id": "P-2"}
CORRECTED_PLAN = PLAN | {"ledger_revision": 2}
INTENT = {"branch": "I-1-x/_", "intent_id": "I-1", "entry_type": "amendment", "ledger_revision": 2}
HELD_ROWS = {
    LEDGER: ledger_row(HELD_AT, **EXECUTION | {"execution_id": "E-0"}),
    EXECUTIONS_FRAGMENT: ledger_row(HELD_AT, **EXECUTION | {"execution_id": "E-0"}),
    PLANS: ledger_row(HELD_AT, **PLAN | {"plan_id": "P-0"}),
    PLANS_FRAGMENT: ledger_row(HELD_AT, **PLAN | {"plan_id": "P-0"}),
    INTENTS: ledger_row(HELD_AT, **INTENT | {"ledger_revision": 1, "entry_type": "intent"}),
}


def added(path: str, ours: bytes, theirs: bytes, already_held: bytes = b"") -> Case:
    base = HELD_ROWS[path] + already_held
    return Case(base, base + ours, base + theirs, path)


CLASHES: dict[str, Case] = {
    "one-action-id-with-different-outcomes": added(
        LEDGER,
        ledger_row(OURS_AT, execution_id="E-1", action_id="A-0")
        + ledger_row(OURS_LATER_AT, execution_id="E-1", action_id="A-1", outcome="success"),
        ledger_row(THEIRS_AT, execution_id="E-1", action_id="A-1", outcome="failure"),
    ),
    "one-plan-revision-1-with-different-ev": added(
        PLANS_FRAGMENT,
        ledger_row(OURS_AT, **PLAN, ev=10.0),
        ledger_row(THEIRS_AT, **PLAN, ev=12.0),
    ),
    "one-intent-revision-with-different-goals": added(
        INTENTS,
        ledger_row(OURS_AT, **INTENT, goal="first"),
        ledger_row(THEIRS_AT, **INTENT, goal="second"),
    ),
    "one-instant-in-two-written-forms": added(
        EXECUTIONS_FRAGMENT,
        ledger_row(OURS_AT, **EXECUTION, status="success"),
        ledger_row(OURS_AT_WITH_OFFSET, **EXECUTION, status="failed"),
    ),
}


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("name", CLASHES)
def test_every_route_stops_on_two_contents_of_one_identity(ledger_stage_repos, tmp_path, name, route):
    case = CLASHES[name]

    run = run_route(ledger_stage_repos, tmp_path, route, case)

    assert_refused_and_nothing_changed(run, route, case)


FURTHER_REVISIONS: dict[str, Case] = {
    "later-execution-summary-with-its-own-created-at": added(
        EXECUTIONS_FRAGMENT,
        ledger_row(OURS_AT, **EXECUTION, status="partial"),
        ledger_row(THEIRS_AT, **EXECUTION, status="success"),
    ),
    "new-intent-revision-number": added(
        INTENTS,
        ledger_row(OURS_AT, **INTENT, goal="first"),
        ledger_row(THEIRS_AT, **INTENT | {"ledger_revision": 3}, goal="second"),
    ),
    "plan-correction-of-revision-2-with-its-own-created-at": added(
        PLANS_FRAGMENT,
        ledger_row(OURS_AT, **CORRECTED_PLAN, ev=10.0),
        ledger_row(THEIRS_AT, **CORRECTED_PLAN, ev=12.0),
    ),
    "action-rows-with-their-own-action-ids": added(
        LEDGER,
        ledger_row(OURS_AT, execution_id="E-1", action_id="A-1", outcome="success"),
        ledger_row(THEIRS_AT, execution_id="E-1", action_id="A-2", outcome="failure"),
    ),
    "one-plan-revision-1-differing-only-in-created-at": added(
        PLANS,
        ledger_row(OURS_AT, **PLAN, ev=10.0),
        ledger_row(THEIRS_AT, **PLAN, ev=10.0),
    ),
    "rows-without-an-identifying-key": added(
        EXECUTIONS_FRAGMENT,
        ledger_row(OURS_AT, note="first"),
        ledger_row(THEIRS_AT, note="second"),
    ),
    "base-already-holds-two-contents-of-one-identity": added(
        PLANS,
        ledger_row(OURS_AT, **PLAN, ev=10.0),
        ledger_row(THEIRS_AT, **OTHER_PLAN, ev=12.0),
        already_held=ledger_row(HELD_AT, **PLAN | {"plan_id": "P-9"}, ev=1.0)
        + ledger_row(HELD_AT, **PLAN | {"plan_id": "P-9"}, ev=2.0),
    ),
    "one-side-adds-two-contents-of-one-identity": added(
        PLANS_FRAGMENT,
        ledger_row(OURS_AT, **PLAN, ev=10.0) + ledger_row(OURS_LATER_AT, **PLAN, ev=12.0),
        ledger_row(THEIRS_AT, **OTHER_PLAN, ev=12.0),
    ),
}


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("name", FURTHER_REVISIONS)
def test_every_route_keeps_the_rows_the_engine_appends_by_design(ledger_stage_repos, tmp_path, name, route):
    case = FURTHER_REVISIONS[name]
    held = len(case.base)

    run = run_route(ledger_stage_repos, tmp_path, route, case)

    assert run.merged.data == case.base + case.ours[held:] + case.theirs[held:], run.merged.refusal
