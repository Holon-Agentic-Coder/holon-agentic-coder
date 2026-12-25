from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint import execution_workspace, intent_creator
from sandbox_executor.flow.sub_intent_records import (
    _fetch_child_branches,
    _list_sub_intent_records,
    _match_records_to_items,
    _recorded_sub_intent,
    _SubIntentRecord,
)
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.ledger import read_merged_rows_at_ref

from tests.flow.decomposition_fakes import child_branch, publish_child, publish_intent_row
from tests.flow.helpers import _git
from tests.git_global_isolation import isolate_git_global_config

PLAN = "I-1-root/P-2-CLA-CO5.5/_"
CHILD = child_branch(PLAN, 3)


def _row(branch: str, slug: str, acceptance: str = "done") -> dict[str, Any]:
    return {"branch": branch.removesuffix("/_"), "sub_intent": {"slug": slug, "acceptance": acceptance}}


def test_the_newest_row_of_the_branch_names_its_sub_intent():
    rows = [_row(CHILD, "first", "old"), _row(CHILD, "first", "amended"), {"branch": CHILD.removesuffix("/_")}]

    assert _recorded_sub_intent(rows, CHILD) == _SubIntentRecord(CHILD, "first", "amended")


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [_row(PLAN, "the-parent-serves-this")],
        [{"branch": CHILD.removesuffix("/_"), "slug": "only-the-intent-slug"}],
        [{"branch": CHILD.removesuffix("/_"), "sub_intent": "not-an-object"}],
        [{"branch": CHILD.removesuffix("/_"), "sub_intent": {"acceptance": "no slug"}}],
    ],
    ids=["no-row", "inherited-parent-row", "missing-field", "malformed-field", "missing-slug"],
)
def test_a_branch_without_its_own_sub_intent_has_no_record(rows):
    assert _recorded_sub_intent(rows, CHILD) is None


@pytest.mark.parametrize("field", ["slug", "acceptance"])
def test_a_sub_intent_with_one_field_missing_never_fails_the_lookup(field):
    row = _row(CHILD, "first")
    del row["sub_intent"][field]

    record = _recorded_sub_intent([row], CHILD)

    assert record == (None if field == "slug" else _SubIntentRecord(CHILD, "first", ""))


def test_the_listing_reads_each_branch_from_its_own_row_and_ignores_the_inherited_ones(flow_repos):
    host, _origin = flow_repos
    # why: a plan directly under the root can serve a sub-intent too, so its row is on every branch below it
    publish_child(host, PLAN, "main", "root-item", "the root plan serves this")
    publish_child(host, CHILD, PLAN, "child-item", "the child serves this")
    unlabelled = child_branch(PLAN, 4)
    publish_intent_row(host, unlabelled, PLAN, slug="no-sub-intent")
    _fetch_child_branches(str(host), PLAN)

    records = _list_sub_intent_records(str(host), [PLAN, CHILD, unlabelled])

    assert records == [
        _SubIntentRecord(CHILD, "child-item", "the child serves this"),
        _SubIntentRecord(PLAN, "root-item", "the root plan serves this"),
    ]


def test_items_that_share_a_slug_each_keep_the_branch_cut_for_their_own_goal():
    second_cut_first = [_SubIntentRecord("b/_", "same", "two"), _SubIntentRecord("a/_", "same", "one")]
    items = [{"slug": "same", "goal": "one"}, {"slug": "same", "goal": "two"}, {"slug": "same", "goal": "three"}]

    matched = _match_records_to_items(items, second_cut_first)

    assert {index: record.branch for index, record in matched.items()} == {1: "a/_", 2: "b/_"}


def test_an_item_whose_goal_was_reworded_still_matches_its_branch_by_slug():
    records = [_SubIntentRecord("a/_", "parser", "Add the parser")]

    assert _match_records_to_items([{"slug": "other"}, {"slug": "parser", "goal": "Reworded"}], records) == {
        2: records[0]
    }


def test_a_record_carrying_the_amended_parent_section_matches_its_own_item_ahead_of_a_same_slug_sibling():
    amended = "two\n\nAmended parent intent:\nGoal: Amended goal"
    records = [_SubIntentRecord("a/_", "same", "Amended one"), _SubIntentRecord("b/_", "same", amended)]
    items = [{"slug": "same", "goal": "Amended one"}, {"slug": "same", "goal": "two"}]

    matched = _match_records_to_items(items, records)

    assert {index: record.branch for index, record in matched.items()} == {1: "a/_", 2: "b/_"}


def _create_intent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, host: Path, **fields: Any) -> None:
    intent_file = tmp_path / "intent.json"
    intent_file.write_text(json.dumps({**default_assumptions_fields(), **fields}), encoding="utf-8")
    monkeypatch.setattr(intent_creator, "_INTENT_JSON_PATH", str(intent_file))
    monkeypatch.setattr(intent_creator, "get_workspace_dir", lambda: str(host))
    isolate_git_global_config(monkeypatch, tmp_path / "git-global")
    monkeypatch.setattr(execution_workspace, "SANDBOX_WORKSPACE_MOUNT", str(host))
    monkeypatch.setenv("HOLON_TARGET_WORKTREE", str(host))
    intent_creator.main()


def test_the_intent_creator_records_the_sub_intent_in_the_row_and_the_first_commit_message(
    flow_repos, tmp_path, monkeypatch
):
    host, _origin = flow_repos
    _git(host, "push", "-q", "origin", f"origin/main:refs/heads/{PLAN}")
    fields = {
        "branch": CHILD.removesuffix("/_"),
        "target_branch": PLAN,
        "slug": "add-parser",
        "description": "Add the parser",
        "goal": "The parser reads both forms",
        "sub_intent": {"slug": "add-parser", "acceptance": "The parser reads both forms"},
    }

    _create_intent(monkeypatch, tmp_path, host, **fields)

    assert _git(host, "rev-parse", "HEAD^") == _git(host, "rev-parse", f"origin/{PLAN}")
    rows = read_merged_rows_at_ref(str(host), CHILD, "intents.jsonl")
    assert _recorded_sub_intent(rows, CHILD) == _SubIntentRecord(CHILD, "add-parser", "The parser reads both forms")
    message = _git(host, "log", "-1", "--format=%B")
    assert message.startswith(f"intent: created {CHILD}\n")
    assert "\nSub-intent: add-parser\n\nAcceptance:\nThe parser reads both forms\n" in message


def test_an_intent_without_a_sub_intent_keeps_its_commit_message(flow_repos, tmp_path, monkeypatch):
    host, _origin = flow_repos

    _create_intent(monkeypatch, tmp_path, host, branch="I-9-plain", slug="plain", description="d", goal="g")

    message = _git(host, "log", "-1", "--format=%B")
    assert message.startswith("intent: created I-9-plain/_\n\nDescription:\nd\n\nGoal:\ng\n")
    assert "Sub-intent" not in message and "Acceptance" not in message
