from __future__ import annotations

from typing import Any

import pytest
from sandbox_executor.flow.recut_guard import (
    has_parent_intent,
    newest_intent_row,
    origin_intent_refs,
    recut_refusal,
    unfinished_intent_ids,
    unsuperseded_intent_rows,
)

EARLIER = "I-1797553808-first-cut"
OTHER = "I-1797560000-other-cut"
SUCCESSOR = "I-1797580000-successor-cut"
OWN = "I-1797595029-second-cut"
SHARED_PATH = "src/app.py"


def _earlier_row(**overrides: Any) -> dict[str, Any]:
    return {"branch": EARLIER, "goal": "first", "work_item": 1514, "scope": [SHARED_PATH, "docs/guide.md"], **overrides}


def _payload(**overrides: Any) -> dict[str, Any]:
    return {"branch": OWN, "goal": "second", "work_item": 1514, "scope": [SHARED_PATH, "src/new.py"], **overrides}


def test_an_unfinished_intent_sharing_a_scope_path_refuses_and_advises_a_resume() -> None:
    refusal = recut_refusal(_payload(), {EARLIER: _earlier_row()})

    assert refusal is not None
    assert f"intent '{EARLIER}'" in refusal
    assert "unfinished for the same work item #1514" in refusal
    assert f"shares the scope path(s) {SHARED_PATH}" in refusal
    assert "Resume the unfinished intent from its checkpoint" in refusal
    assert "--checkpoint" in refusal
    assert f'"supersedes_intent": "{EARLIER}"' in refusal and '"reason"' in refusal
    assert "docs/guide.md" not in refusal and "src/new.py" not in refusal


@pytest.mark.parametrize("superseded", [EARLIER, f"{EARLIER}/_", f"  {EARLIER} "])
def test_a_recut_naming_the_unfinished_intent_with_a_reason_is_accepted(superseded: str) -> None:
    recut = {"supersedes_intent": superseded, "reason": "The earlier scope left out a needed file."}

    assert recut_refusal(_payload(recut=recut), {EARLIER: _earlier_row()}, maintainer_authorised=True) is None


def test_an_authorised_recut_is_accepted() -> None:
    recut = {"supersedes_intent": EARLIER, "reason": "The earlier scope left out a needed file."}

    assert recut_refusal(_payload(recut=recut), {EARLIER: _earlier_row()}, maintainer_authorised=True) is None


def test_an_unauthorised_recut_is_refused_naming_the_token() -> None:
    recut = {"supersedes_intent": EARLIER, "reason": "The earlier scope left out a needed file."}

    refusal = recut_refusal(_payload(recut=recut), {EARLIER: _earlier_row()})
    plain_refusal = recut_refusal(_payload(), {EARLIER: _earlier_row()})

    assert refusal is not None and "HOLON_MAINTAINER_AUTH" in refusal
    assert "names the unfinished intent" in refusal
    assert plain_refusal is not None and "HOLON_MAINTAINER_AUTH" not in plain_refusal


def test_the_refusal_leads_with_the_amend_and_resume_instruction() -> None:
    refusal = recut_refusal(_payload(), {EARLIER: _earlier_row()})

    assert refusal is not None
    assert refusal.startswith(
        "Amend the intent and resume the unfinished flow from its checkpoint: "
        "holon flow <intent file> --checkpoint <checkpoint> --amend-intent"
    )
    assert "A fresh intent for unfinished work is refused" in refusal


@pytest.mark.parametrize(
    "recut",
    [
        {"supersedes_intent": EARLIER, "reason": ""},
        {"supersedes_intent": EARLIER, "reason": "   "},
        {"supersedes_intent": EARLIER},
        {"supersedes_intent": EARLIER, "reason": 7},
        {"supersedes_intent": OTHER, "reason": "wrong intent named"},
        {"reason": "no intent named"},
        {"supersedes_intent": 1514, "reason": "an id of the wrong type"},
        f"supersedes {EARLIER}",
        [EARLIER, "a reason"],
        True,
        None,
    ],
)
def test_a_recut_without_a_reason_or_the_matching_intent_is_refused(recut: Any) -> None:
    refusal = recut_refusal(_payload(recut=recut), {EARLIER: _earlier_row()})

    assert refusal is not None and f"intent '{EARLIER}'" in refusal


def test_a_recut_never_covers_a_second_unfinished_intent() -> None:
    recut = {"supersedes_intent": EARLIER, "reason": "The earlier scope was wrong."}
    earlier_rows = {EARLIER: _earlier_row(), OTHER: _earlier_row(branch=OTHER, scope=["src/"])}

    refusal = recut_refusal(_payload(recut=recut), earlier_rows, maintainer_authorised=True)

    assert refusal is not None
    assert f"intent '{EARLIER}'" in refusal and f"intent '{OTHER}'" in refusal
    assert "supersedes one intent" in refusal


def _successor_row(superseded: str = EARLIER, **overrides: Any) -> dict[str, Any]:
    recut = {"supersedes_intent": superseded, "reason": "The earlier scope was wrong."}
    return _earlier_row(branch=SUCCESSOR, recut=recut, **overrides)


def test_an_intent_superseded_by_a_merged_successor_no_longer_blocks() -> None:
    remaining = unsuperseded_intent_rows({EARLIER: _earlier_row()}, [{"branch": 7}, _successor_row()])

    assert remaining == {}
    assert recut_refusal(_payload(), remaining) is None


def test_an_intent_superseded_by_an_unfinished_successor_leaves_only_the_successor_blocking() -> None:
    earlier_rows = {EARLIER: _earlier_row(), SUCCESSOR: _successor_row(f"{EARLIER}/_")}

    remaining = unsuperseded_intent_rows(earlier_rows, [])

    assert remaining == {SUCCESSOR: earlier_rows[SUCCESSOR]}
    refusal = recut_refusal(_payload(), remaining)
    assert refusal is not None and f"intent '{SUCCESSOR}'" in refusal and f"intent '{EARLIER}'" not in refusal
    second_recut = {"supersedes_intent": SUCCESSOR, "reason": "The successor was wrong as well."}
    assert recut_refusal(_payload(recut=second_recut), remaining, maintainer_authorised=True) is None


@pytest.mark.parametrize(
    "successor",
    [
        _successor_row(OTHER),
        _successor_row(work_item=1515),
        _earlier_row(branch=SUCCESSOR, recut={"supersedes_intent": EARLIER, "reason": " "}),
        _earlier_row(branch=SUCCESSOR, recut=f"supersedes {EARLIER}"),
        _earlier_row(branch=SUCCESSOR),
    ],
)
def test_a_row_without_a_valid_recut_of_the_same_work_item_supersedes_nothing(successor: dict[str, Any]) -> None:
    earlier_rows = {EARLIER: _earlier_row(), SUCCESSOR: successor}

    assert unsuperseded_intent_rows(earlier_rows, []) == earlier_rows
    assert unsuperseded_intent_rows({EARLIER: _earlier_row()}, [successor]) == {EARLIER: _earlier_row()}


def test_a_disjoint_scope_is_a_separate_slice() -> None:
    assert recut_refusal(_payload(scope=["src/new.py", "tests/test_new.py"]), {EARLIER: _earlier_row()}) is None


def test_another_work_item_passes() -> None:
    assert recut_refusal(_payload(), {EARLIER: _earlier_row(work_item=1515)}) is None
    assert recut_refusal(_payload(), {EARLIER: _earlier_row(work_item=None)}) is None


@pytest.mark.parametrize("recorded", [1514, "1514", "#1514", " 1514 "])
def test_the_work_item_is_compared_as_the_issue_number(recorded: Any) -> None:
    assert recut_refusal(_payload(), {EARLIER: _earlier_row(work_item=recorded)}) is not None


@pytest.mark.parametrize("work_item", [None, True, 0, -4, "issue 1514", 15.14])
def test_a_payload_without_an_issue_number_is_never_refused(work_item: Any) -> None:
    assert recut_refusal(_payload(work_item=work_item), {EARLIER: _earlier_row(work_item=work_item)}) is None


def test_an_earlier_row_with_a_parent_intent_is_ignored() -> None:
    child_row = _earlier_row(parent_intent_id="I-1797500000-parent")

    assert recut_refusal(_payload(), {EARLIER: child_row}) is None


@pytest.mark.parametrize(
    ("intent", "expected"),
    [
        ({}, False),
        ({"parent_intent_id": None}, False),
        ({"parent_intent_id": ""}, False),
        ({"parent_intent_id": "NONE"}, False),
        ({"parent_intent_id": "I-1797500000-parent"}, True),
    ],
)
def test_has_parent_intent_reads_the_parent_id(intent: dict[str, Any], expected: bool) -> None:
    assert has_parent_intent(intent) is expected


@pytest.mark.parametrize(
    ("new_scope", "earlier_scope", "shared"),
    [
        (["src/app.py"], ["src/"], "src/app.py"),
        (["src/"], ["src/app.py"], "src/"),
        (["src/*.py"], ["src/app.py"], "src/*.py"),
        (["./src/app.py (new)"], ["`src/app.py`"], "src/app.py"),
    ],
)
def test_a_directory_or_pattern_entry_shares_with_a_file_below_it(
    new_scope: list[str], earlier_scope: list[str], shared: str
) -> None:
    refusal = recut_refusal(_payload(scope=new_scope), {EARLIER: _earlier_row(scope=earlier_scope)})

    assert refusal is not None and f"shares the scope path(s) {shared}" in refusal


@pytest.mark.parametrize("scope", [None, "src/app.py", [], [7, None]])
def test_a_missing_or_malformed_scope_shares_nothing(scope: Any) -> None:
    assert recut_refusal(_payload(scope=scope), {EARLIER: _earlier_row()}) is None
    assert recut_refusal(_payload(), {EARLIER: _earlier_row(scope=scope)}) is None


def test_branch_name_parsing_keeps_root_intent_branches_and_calibrated_ids() -> None:
    refs = origin_intent_refs(
        [
            "main",
            "feature/I-1-not-an-intent/_",
            f"{EARLIER}/_",
            f"{EARLIER}/P-1797554255-PIA-Q3AOM/_",
            f"{EARLIER}/P-1797554255-PIA-Q3AOM/E-1797554964-PIA-Q3AOM/_",
            f"{OTHER}/_",
            f"{OTHER}/P-1797560100-CLA-CF5.2/E-1797560200-CLA-CF5.2/calibrated",
            "I-1797500000-parent--1-child/_",
            "I-1797400000-only-calibrated/P-1-CLA-X/E-2-CLA-X/calibrated",
            "I-1797300000-calibrated/_",
            f"  {OWN}/_  ",
            f"{OWN}/_",
        ]
    )

    assert refs.root_intent_ids == (
        EARLIER,
        OTHER,
        "I-1797500000-parent--1-child",
        "I-1797300000-calibrated",
        OWN,
    )
    assert refs.calibrated_intent_ids == {OTHER, "I-1797400000-only-calibrated"}


def test_an_intent_on_the_target_ledger_or_with_a_calibrated_ref_is_finished() -> None:
    merged, calibrated = "I-1797100000-merged", "I-1797200000-calibrated-run"
    refs = origin_intent_refs(
        [
            f"{EARLIER}/_",
            f"{merged}/_",
            f"{calibrated}/_",
            f"{calibrated}/P-1-CLA-X/E-2-CLA-X/calibrated",
            f"{OWN}/_",
        ]
    )
    target_rows = [{"branch": merged, "goal": "merged"}, {"branch": 7}, {"goal": "no branch"}]

    assert unfinished_intent_ids(refs, OWN, target_rows) == [EARLIER]
    assert unfinished_intent_ids(refs, OWN, []) == [EARLIER, merged]
    assert unfinished_intent_ids(refs, OWN, [{"branch": f"{EARLIER}/_"}]) == [merged]


def test_the_newest_row_of_an_intent_is_its_last_row() -> None:
    rows = [
        _earlier_row(),
        {"branch": OTHER, "scope": ["docs/"]},
        _earlier_row(status="amended", scope=["src/widened.py"], ledger_revision=2),
    ]

    newest = newest_intent_row(rows, EARLIER)

    assert newest is not None and newest["scope"] == ["src/widened.py"]
    assert newest_intent_row(rows, OWN) is None
    assert newest_intent_row([], EARLIER) is None
