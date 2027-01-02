from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint import execution_workspace, intent_creator
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus, run_plan_stage
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.child_progress import (
    _PARENT_AMENDMENT_KEY,
    IN_PROGRESS,
    MERGED,
    PENDING,
    PROGRESS_KEY,
    REVIEW_DONE,
    next_child_action,
    sub_intent_item,
)
from sandbox_executor.flow.stages.children_lineage import _build_child_intent
from sandbox_executor.flow.stages.split_amendment import _apply_split_amendment, _snapshot_split_amendment
from sandbox_executor.flow.sub_intent_records import (
    _fetch_child_branches,
    _list_sub_intent_records,
    _match_records_to_items,
    _recorded_sub_intent,
    _SubIntentRecord,
)
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.ledger import read_merged_rows_at_ref

from tests.cli.test_flow_amend_in_place import _AMENDED_GOAL, InPlaceRepos, _amended, repos
from tests.flow.decomposition_fakes import child_branch, publish_child, publish_intent_row
from tests.flow.helpers import _dispatch_context, _git
from tests.flow.stages.test_plan_child import CHILD as PLANNED_CHILD
from tests.flow.stages.test_plan_child import PARENT, SCOPED_INTENT, _ChildPlanner
from tests.flow.test_amended_resume_cases import AMENDED_GOAL
from tests.git_global_isolation import isolate_git_global_config

__all__ = ["repos"]

PLAN = "I-1-root/P-2-CLA-CO5.5/_"
CHILD = child_branch(PLAN, 3)
ITEMS = [
    {"slug": "merged-child", "goal": "Add the parser"},
    {"slug": "halted-child", "goal": "Add the lexer", "description": "Lexer work"},
    {"slug": "pending-child", "description": "Wire the CLI"},
]
FIRST = {"goal": "First amended goal", "constraints": ["First constraint"], "acceptance_criteria": ["First check"]}
SECOND = {"goal": "Second amended goal", "constraints": ["Second constraint"], "acceptance_criteria": ["Second check"]}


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


def _payload(amendment: dict[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"sub_intents": [dict(item) for item in ITEMS]}
    if amendment is not None:
        payload[_PARENT_AMENDMENT_KEY] = amendment
    return payload


def test_a_child_not_merged_receives_the_amended_parent_section_after_its_own_goal():
    item = sub_intent_item(_payload(FIRST), {"index": 3, "status": PENDING})

    assert item["goal"] == (
        "Wire the CLI\n\nAmended parent intent:\nGoal: First amended goal\nAcceptance criteria:\n- First check"
    )
    assert "Constraints:" not in item["goal"]
    assert item["description"] == "Wire the CLI"


def test_a_constraints_only_amendment_adds_no_empty_amended_parent_heading():
    item = sub_intent_item(_payload({"constraints": ["Only a constraint"]}), {"index": 3, "status": PENDING})

    assert item["goal"] == "Wire the CLI"
    assert "Amended parent intent:" not in item["goal"]


def test_pre_change_sub_intent_branch_with_constraints_under_goal_still_matches():
    pre_change = (
        "two\n\nAmended parent intent:\nGoal: First amended goal\n"
        "Constraints:\n- First constraint\nAcceptance criteria:\n- First check"
    )
    current = "two\n\nAmended parent intent:\nGoal: First amended goal\nAcceptance criteria:\n- First check"
    records = [_SubIntentRecord("a/_", "same", "one"), _SubIntentRecord("b/_", "same", pre_change)]
    items = [{"slug": "same", "goal": "one"}, {"slug": "same", "goal": current}]

    matched = _match_records_to_items(items, records)

    assert {index: record.branch for index, record in matched.items()} == {1: "a/_", 2: "b/_"}


def test_second_amendment_replaces_inherited_constraints_on_child_and_grandchild():
    root = FlowContext(intent_data={"slug": "root", "constraints": ["Second constraint"]})
    child_entry = {"index": 2, "slug": "halted-child", "intent_branch": CHILD, "status": PENDING}
    child = _build_child_intent(root, {**_payload(SECOND), "plan_branch": PLAN}, child_entry)
    grand_entry = {"index": 3, "slug": "pending-child", "intent_branch": child_branch(CHILD, 1), "status": PENDING}
    grandchild = _build_child_intent(FlowContext(intent_data=child), {**_payload(), "plan_branch": CHILD}, grand_entry)

    for built in (child, grandchild):
        assert built["constraints"] == ["Second constraint"]
        assert "First constraint" not in built["goal"]
        assert "Second constraint" not in built["goal"]
        assert "Constraints:" not in built["goal"]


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


def test_an_inherited_record_reaches_a_grandchild_and_a_payload_record_wins_over_it():
    assert sub_intent_item(_payload(), {"index": 3, "status": PENDING}, SECOND)["goal"].endswith("- Second check")
    assert "Second" not in sub_intent_item(_payload(FIRST), {"index": 3, "status": PENDING}, SECOND)["goal"]
    split_child = FlowContext(intent_data={"slug": "split-child", _PARENT_AMENDMENT_KEY: FIRST})
    entry = {"index": 2, "slug": "halted-child", "intent_branch": CHILD, "status": PENDING}

    grandchild = _build_child_intent(split_child, {**_payload(), "plan_branch": PLAN}, entry)

    assert grandchild["goal"].startswith("Add the lexer\n\nAmended parent intent:\nGoal: First amended goal")
    assert grandchild[_PARENT_AMENDMENT_KEY] == FIRST
    record = _SubIntentRecord(CHILD, "halted-child", grandchild["goal"])
    assert _match_records_to_items([{"slug": "halted-child", "goal": "Other"}, ITEMS[1]], [record]) == {2: record}


def _review_done_child(tmp_path: Path) -> tuple[FlowContext, dict[str, Any]]:
    context = FlowContext(target_worktree=str(tmp_path), intent_data={"slug": "root"})
    context.plan_branch = PLAN
    entry = {"index": 2, "slug": "halted-child", "intent_branch": CHILD, "status": REVIEW_DONE, "pr_number": 9}
    payload = {**_payload(), "decomposed": True, "plan_branch": PLAN, PROGRESS_KEY: [entry]}
    context.stage_results[FlowStage.EXECUTE.value] = StageResult(FlowStage.EXECUTE, StageStatus.FAILED, payload=payload)
    return context, entry


def test_a_child_that_finished_its_review_before_the_amendment_is_reviewed_again(tmp_path: Path) -> None:
    context, entry = _review_done_child(tmp_path)
    checkpoint = Path(get_default_checkpoint_path(str(tmp_path), CHILD.removesuffix("/_")))
    checkpoint.parent.mkdir(parents=True)
    checkpoint.write_text("{}", encoding="utf-8")

    amendment = _snapshot_split_amendment(context, ["goal"])
    assert amendment is not None
    _apply_split_amendment(context, FIRST, amendment)

    assert (entry["status"], next_child_action(entry, True)) == (IN_PROGRESS, "resume")
    assert any("is reviewed again with the amended text before its merge" in line for line in context.logs)
    recorded = amendment.as_metadata()
    assert (recorded["rereviewed_children"], recorded["covered_by_final_correction"]) == (["halted-child"], [])


def test_a_reviewed_child_with_no_checkpoint_is_refused_and_never_merged_as_reviewed(tmp_path: Path) -> None:
    context, entry = _review_done_child(tmp_path)

    with pytest.raises(CliRefusal, match="sub-intent 'halted-child' finished its review before the amendment") as no:
        _snapshot_split_amendment(context, ["goal"])

    assert "its approval no longer counts. Nothing was written" in str(no.value)
    assert (entry["status"], context.logs, list(tmp_path.iterdir())) == (REVIEW_DONE, [], [])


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


@dataclass
class _ChildFlow:
    agents: _ChildPlanner
    context: FlowContext
    origin: Path
    host: Path

    def plan(self) -> StageResult:
        result = run_plan_stage(self.context)
        self.context.stage_results[FlowStage.PLAN.value] = result
        return result


@pytest.fixture
def child_flow(flow_repos: tuple[Path, Path], tmp_path: Path) -> _ChildFlow:
    host, origin = flow_repos
    _git(host, "push", "-q", "origin", f"origin/main:refs/heads/{PARENT}")
    fields = {**SCOPED_INTENT, "sub_intent": {"slug": "parser", "acceptance": SCOPED_INTENT["goal"]}}
    publish_intent_row(host, PLANNED_CHILD, PARENT, **fields)
    agents = _ChildPlanner(tmp_path, origin, plans=[(2.0, "")])
    context = _dispatch_context(host, agents, intent_branch=PLANNED_CHILD)
    context.intent_data = {**context.intent_data, **fields}
    context.checkpoint_path = get_default_checkpoint_path(str(host), PLANNED_CHILD.removesuffix("/_"))
    return _ChildFlow(agents, context, origin, host)


def test_case_c_child_flow_never_adopts_pre_amendment_plan(child_flow: _ChildFlow) -> None:
    assert child_flow.plan().status == StageStatus.SUCCESS
    assert child_flow.agents.planner_calls == 1
    amended = {**SCOPED_INTENT, "goal": AMENDED_GOAL, "status": "amended", "amended_at": "2026-12-24T00:00:00Z"}
    publish_intent_row(child_flow.host, PLANNED_CHILD, PLANNED_CHILD, **amended)
    child_flow.context.intent_data["goal"] = AMENDED_GOAL

    result = child_flow.plan()

    assert result.status == StageStatus.SUCCESS, result.error
    assert child_flow.agents.planner_calls == 2
    assert any(
        f"plan branch '{PLANNED_CHILD}' predates the amendment of goal" in line for line in child_flow.context.logs
    )


def test_an_amended_child_missing_from_the_recorded_items_is_named_after_its_progress_slug() -> None:
    payload = {"sub_intents": [], "parent_amendment": {"goal": "Amended parent goal"}}

    item = sub_intent_item(payload, {"index": 2, "slug": "lexer", "status": PENDING})

    assert item["goal"].startswith("lexer")
    assert "sub-intent-2" not in item["goal"]


def test_sub_intent_goal_amendment_is_refused_before_any_write(repos: InPlaceRepos) -> None:
    context = repos.checkpoint_context()
    context.intent_data["parent_intent_id"] = "I-1797595000-parent"
    repos.write_checkpoint(context)

    message = repos.refusal(_amended(goal=_AMENDED_GOAL, scope=["src/app.py"]))

    assert "field(s) goal of the sub-intent flow" in message
    assert "Nothing was written" in message


def test_changed_immutable_lineage_field_is_refused_with_nothing_written(repos: InPlaceRepos) -> None:
    message = repos.refusal(_amended(goal=_AMENDED_GOAL, target_branch="release"))

    assert "immutable lineage field(s): target_branch" in message
