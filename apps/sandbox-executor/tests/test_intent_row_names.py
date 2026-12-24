from __future__ import annotations

from typing import Any

import pytest
from sandbox_executor.flow.checkpoint_discovery import _checkpoint_names
from sandbox_executor.flow.recut_guard import has_parent_intent, newest_intent_row
from sandbox_executor.flow.sub_intent_records import _recorded_sub_intent
from sandbox_executor.intent_row_names import intent_row_names
from sandbox_executor.ledger.fragments import root_intent_id
from sandbox_executor.ledger.merged import row_identity

ROOT_ID = "I-1797000000-parent"
DECIDING_PLAN_ID = "P-1797000100-CLA-X"
CHILD_ID = f"{ROOT_ID}/{DECIDING_PLAN_ID}/P-1797000200-CLA-X"
SUB_INTENT = {"slug": "kid", "acceptance": "the kid is done", "index": 1}
INTENTS_LEDGER = "intents.jsonl"


@pytest.mark.parametrize(
    "bare_id",
    [ROOT_ID, CHILD_ID, f"{ROOT_ID}/{DECIDING_PLAN_ID}--1-kid", "I-1-p/P-2-a-m/P-3-a-m"],
)
@pytest.mark.parametrize("given_suffix", ["", "/_", "/_/"])
def test_an_id_and_its_ref_give_the_same_three_names(bare_id: str, given_suffix: str) -> None:
    names = intent_row_names(f"{bare_id}{given_suffix}")

    assert names == {"intent_id": bare_id, "intent_branch": f"{bare_id}/_", "branch": bare_id}
    assert not names["intent_id"].endswith("/_")
    assert names["intent_branch"].endswith("/_") and not names["intent_branch"].endswith("/_/_")
    assert names["branch"] == names["intent_id"]


@pytest.mark.parametrize("empty_id", ["", "  ", "/_"])
def test_an_empty_id_is_refused(empty_id: str) -> None:
    with pytest.raises(ValueError, match="non-empty"):
        intent_row_names(empty_id)


def _old_root_row() -> dict[str, Any]:
    return {"branch": ROOT_ID, "slug": "parent", "status": "proposed", "created_at": "2026-01-01T00:00:00.000Z"}


def _new_root_row() -> dict[str, Any]:
    return {**_old_root_row(), **intent_row_names(ROOT_ID)}


def _old_child_row() -> dict[str, Any]:
    return {
        "branch": CHILD_ID,
        "slug": "kid",
        "parent_intent_id": f"{ROOT_ID}/{DECIDING_PLAN_ID}/_",
        "target_branch": f"{ROOT_ID}/{DECIDING_PLAN_ID}/_",
        "sub_intent": dict(SUB_INTENT),
        "status": "proposed",
        "created_at": "2026-01-01T00:01:00.000Z",
    }


def _new_child_row() -> dict[str, Any]:
    return {
        **_old_child_row(),
        **intent_row_names(CHILD_ID),
        "parent_intent_id": ROOT_ID,
        "parent_intent_branch": f"{ROOT_ID}/_",
        "deciding_branch": f"{ROOT_ID}/{DECIDING_PLAN_ID}/_",
        "parent_plan_id": DECIDING_PLAN_ID,
    }


ROW_SHAPE_PAIRS = [(_old_root_row, _new_root_row), (_old_child_row, _new_child_row)]


@pytest.mark.parametrize(("old_row", "new_row"), ROW_SHAPE_PAIRS)
def test_the_ledger_merge_identity_is_the_same_for_the_old_and_the_new_row_shape(old_row: Any, new_row: Any) -> None:
    assert row_identity(INTENTS_LEDGER, old_row()) == row_identity(INTENTS_LEDGER, new_row())


@pytest.mark.parametrize(("old_row", "new_row"), ROW_SHAPE_PAIRS)
def test_both_row_shapes_route_to_the_fragment_of_the_same_root_intent(old_row: Any, new_row: Any) -> None:
    assert root_intent_id(old_row()) == root_intent_id(new_row()) == ROOT_ID


@pytest.mark.parametrize("child_row", [_old_child_row, _new_child_row])
def test_the_recut_guard_finds_a_row_of_either_shape_and_reports_its_parent(child_row: Any) -> None:
    rows = [_old_root_row(), _new_root_row(), child_row()]

    assert newest_intent_row(rows, ROOT_ID) == _new_root_row()
    found_child = newest_intent_row(rows, CHILD_ID)
    assert found_child == child_row() and has_parent_intent(found_child)
    assert not has_parent_intent(_old_root_row()) and not has_parent_intent(_new_root_row())


@pytest.mark.parametrize("child_row", [_old_child_row, _new_child_row])
@pytest.mark.parametrize("looked_up_as", [CHILD_ID, f"{CHILD_ID}/_"])
def test_the_recorded_sub_intent_is_read_from_either_row_shape(child_row: Any, looked_up_as: str) -> None:
    record = _recorded_sub_intent([_old_root_row(), _new_root_row(), child_row()], looked_up_as)

    assert record is not None
    assert (record.slug, record.acceptance) == (SUB_INTENT["slug"], SUB_INTENT["acceptance"])


@pytest.mark.parametrize("child_row", [_old_child_row, _new_child_row])
def test_a_sub_intent_checkpoint_is_keyed_on_the_same_bare_id_for_either_row_shape(child_row: Any) -> None:
    assert _checkpoint_names(child_row()) == ("kid", CHILD_ID)


def test_a_new_row_keeps_every_name_of_the_old_row_unchanged() -> None:
    old_row, new_row = _old_root_row(), _new_root_row()

    assert {name: new_row[name] for name in old_row} == old_row
    assert sorted(set(new_row) - set(old_row)) == ["intent_branch", "intent_id"]
