from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli.commands._flow_amend import apply_intent_amendment
from sandbox_executor.cli.commands._flow_resume_guard import judge_review_done_children
from sandbox_executor.entrypoint.review_loop_commit import _intent_row
from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.child_progress import (
    _PARENT_AMENDMENT_KEY,
    FAILED,
    MERGED,
    PENDING,
    PROGRESS_KEY,
    REVIEW_DONE,
    initial_progress,
    next_child_action,
    sub_intent_item,
)
from sandbox_executor.flow.github.ci_reverify import approved_head_of
from sandbox_executor.flow.github.merge import MergeResult
from sandbox_executor.flow.review.acceptance_gate import _acceptance_criteria_of
from sandbox_executor.flow.stages.children import resume_children
from sandbox_executor.flow.stages.children_lineage import _build_child_intent
from sandbox_executor.flow.stages.plan_amend import AMENDMENT_IN_PLACE_KEY
from sandbox_executor.flow.stages.split_amendment import _SPLIT_AMENDMENT_KEY
from sandbox_executor.flow.stages.split_resume_stage import _amended_split_resume_stage
from sandbox_executor.ledger.merged import read_merged_rows_at_ref

from tests.cli.test_flow_amend_in_place import (
    _AMENDED_CRITERIA,
    _AMENDED_GOAL,
    _EXECUTION_BRANCH,
    _INTENT_BRANCH,
    _PLAN_BRANCH,
    InPlaceRepos,
    _amended,
    repos,
)
from tests.flow.decomposition_fakes import AGENT, MODEL, UNSYNCED_GATE, child_branch, publish_child
from tests.flow.test_sub_intent_records import ITEMS
from tests.process_helpers import checked_git

__all__ = ["repos"]

AMENDED_CONSTRAINTS = ["Keep the greeting in one module"]
MERGED_CHILD = child_branch(_PLAN_BRANCH, 1797597001)
HALTED_CHILD = child_branch(_PLAN_BRANCH, 1797597002)
PENDING_CHILD = child_branch(_PLAN_BRANCH, 1797597003)
CHILDREN = "sandbox_executor.flow.stages.children"
KEPT_STAGE = "review"


def _progress() -> list[dict[str, Any]]:
    merged = {"index": 1, "slug": "merged-child", "intent_branch": MERGED_CHILD, "status": MERGED, "pr_number": 5}
    merged["merge_commit"] = "m0"
    halted = {"index": 2, "slug": "halted-child", "intent_branch": HALTED_CHILD, "status": FAILED}
    pending = {"index": 3, "slug": "pending-child", "intent_branch": PENDING_CHILD, "status": PENDING}
    return [merged, halted, pending]


@pytest.fixture
def split(repos: InPlaceRepos) -> InPlaceRepos:
    publish_child(repos.host, HALTED_CHILD, _PLAN_BRANCH, "halted-child", "Add the lexer")
    checked_git(repos.host, "checkout", "-q", _EXECUTION_BRANCH)
    context = repos.checkpoint_context()
    payload = {
        "decomposed": True,
        "plan_branch": _PLAN_BRANCH,
        "execution_branch": _EXECUTION_BRANCH,
        "sub_intents": [dict(item) for item in ITEMS],
        PROGRESS_KEY: _progress(),
        "children": [{"index": 1, "merged": True, "merge_commit": "m0"}],
    }
    context.stage_results[FlowStage.EXECUTE.value] = StageResult(FlowStage.EXECUTE, StageStatus.FAILED, payload=payload)
    context.review_iterations_done = 3
    repos.write_checkpoint(context)
    return repos


def approved_child_results() -> dict[str, StageResult]:
    review = {"consensus": {"approved": True}, "pr": {"attempted": True, "success": True, "pr_number": 7}}
    return {
        "review": StageResult(stage=FlowStage.REVIEW, status=StageStatus.APPROVED, payload=review),
        "calibrate": StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SKIPPED),
    }


def _amend(flow: InPlaceRepos, dry_run: bool = False, **changes: Any) -> tuple[FlowContext, argparse.Namespace]:
    fields = {"goal": _AMENDED_GOAL, "constraints": AMENDED_CONSTRAINTS, "acceptance_criteria": _AMENDED_CRITERIA}
    flow.intent_file.write_text(json.dumps(_amended(**{**fields, **changes})), encoding="utf-8")
    args = argparse.Namespace(intent_file=str(flow.intent_file), amend_intent=True, dry_run=dry_run)
    args.from_stage = KEPT_STAGE
    context = flow.checkpoint_context()
    args.decision = apply_intent_amendment(args, context, str(flow.checkpoint))
    return context, args


def _written(flow: InPlaceRepos) -> tuple[Any, ...]:
    ledger = flow.host / "holon-knowledge"
    files = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in ledger.rglob("*") if path.is_file()}
    return *flow.written_state(), files


def _child_goal(context: FlowContext, index: int) -> str:
    payload = context.stage_results[FlowStage.EXECUTE.value].payload
    return _build_child_intent(context, payload, payload[PROGRESS_KEY][index - 1])["goal"]


def _assert_amended(text: str) -> None:
    assert _AMENDED_GOAL in text
    assert all(entry in text for entry in [*AMENDED_CONSTRAINTS, *_AMENDED_CRITERIA])


def _stub_child_run(mp: pytest.MonkeyPatch) -> None:
    for name in ("at_turn_boundary", "check_child_plan_base_ci", "save_checkpoint", "_fetch_refspecs_error"):
        mp.setattr(f"{CHILDREN}.{name}", lambda *_args, **_kwargs: None)
    mp.setattr(f"{CHILDREN}.reconcile_with_origin", lambda *_args, **_kwargs: [])
    mp.setattr(f"{CHILDREN}._sync_and_retest_child", lambda *_args, **_kwargs: UNSYNCED_GATE)
    mp.setattr(f"{CHILDREN}.merge_child_pr", lambda *_args, **_kwargs: MergeResult(True, "m1"))
    mp.setattr(
        f"{CHILDREN}.integrate_children", lambda _c, _s, payload: StageResult(FlowStage.EXECUTE, payload=payload)
    )


def test_an_amended_split_flow_continues_on_its_existing_branches_with_no_fresh_flow(split: InPlaceRepos) -> None:
    branches_before = checked_git(split.origin, "for-each-ref", "--format=%(refname)")
    plan_rows_before = read_merged_rows_at_ref(str(split.origin), _PLAN_BRANCH, "intents.jsonl")

    context, args = _amend(split)

    assert checked_git(split.origin, "for-each-ref", "--format=%(refname)") == branches_before
    for branch in (_INTENT_BRANCH, _EXECUTION_BRANCH):
        newest = read_merged_rows_at_ref(str(split.origin), branch, "intents.jsonl")[-1]
        assert (newest["status"], newest["goal"]) == ("amended", _AMENDED_GOAL)
        assert newest[_SPLIT_AMENDMENT_KEY]["execution_branch"] == _EXECUTION_BRANCH
    assert read_merged_rows_at_ref(str(split.origin), _PLAN_BRANCH, "intents.jsonl") == plan_rows_before
    assert args.from_stage == KEPT_STAGE
    saved = load_checkpoint(str(split.checkpoint)).context
    assert AMENDMENT_IN_PLACE_KEY not in saved.intent_data
    saved_payload = saved.stage_results[FlowStage.EXECUTE.value].payload
    assert saved_payload[PROGRESS_KEY] == _progress()
    assert saved_payload[_PARENT_AMENDMENT_KEY]["goal"] == _AMENDED_GOAL
    assert context.amendment_superseded_execution is None


def test_the_halted_and_the_pending_child_run_with_the_amended_text_and_the_merged_child_is_skipped(
    split: InPlaceRepos,
) -> None:
    context, _args = _amend(split)
    ran_with: dict[str, str] = {}

    def run_child(child: FlowContext, _from_stage: FlowStage | None) -> dict[str, StageResult]:
        ran_with[child.intent_data["slug"]] = child.intent_data["goal"]
        return approved_child_results()

    with pytest.MonkeyPatch.context() as mp:
        _stub_child_run(mp)
        resume_children(context, context.stage_results[FlowStage.EXECUTE.value], run_child=run_child)

    assert sorted(ran_with) == ["halted-child", "pending-child"]
    for goal in ran_with.values():
        _assert_amended(goal)
    merged = _build_child_intent(context, {"sub_intents": ITEMS, "plan_branch": _PLAN_BRANCH}, _progress()[0])
    assert _AMENDED_GOAL not in merged["goal"]


def test_a_halted_child_with_a_post_plan_checkpoint_keeps_its_plan_and_reads_the_amended_row(
    split: InPlaceRepos,
) -> None:
    saved = FlowContext(target_worktree=str(split.host), intent_data={"slug": "halted-child", "goal": "Add the lexer"})
    saved.intent_branch = HALTED_CHILD
    saved.stage_results[FlowStage.PLAN.value] = StageResult(FlowStage.PLAN, StageStatus.SUCCESS)
    path = Path(get_default_checkpoint_path(str(split.host), HALTED_CHILD.removesuffix("/_")))
    path.parent.mkdir(parents=True, exist_ok=True)
    checkpoint = {"context": saved.to_dict(), "current_stage": FlowStage.EXECUTE.value}
    path.write_text(json.dumps(checkpoint), encoding="utf-8")
    context, _args = _amend(split)
    resumed: dict[str, tuple[FlowStage | None, list[str], str]] = {}

    def run_child(child: FlowContext, from_stage: FlowStage | None) -> dict[str, StageResult]:
        resumed[child.intent_data["slug"]] = (from_stage, list(child.stage_results), child.intent_data["goal"])
        return approved_child_results()

    with pytest.MonkeyPatch.context() as mp:
        _stub_child_run(mp)
        resume_children(context, context.stage_results[FlowStage.EXECUTE.value], run_child=run_child)

    assert resumed["halted-child"][:2] == (FlowStage.EXECUTE, [FlowStage.PLAN.value])
    _assert_amended(resumed["halted-child"][2])
    assert resumed["pending-child"][0] is None
    assert any(
        "'halted-child' resume from their saved checkpoint, so a plan they wrote before the amendment is kept" in line
        and "read the amended intent row recorded on their branches" in line
        for line in context.logs
    )
    checked_git(split.host, "checkout", "-q", "-B", HALTED_CHILD, f"origin/{HALTED_CHILD}")
    row = _intent_row(str(split.host), HALTED_CHILD.removesuffix("/_"))
    assert row["status"] == "amended"
    _assert_amended(row["goal"])
    assert row["sub_intent"]["slug"] == "halted-child"


def test_a_second_amendment_replaces_the_first_in_the_child_goal(split: InPlaceRepos) -> None:
    _amend(split, goal="An earlier amended goal")

    context, _args = _amend(split)

    goal = _child_goal(context, 3)
    assert goal.count(_AMENDED_GOAL) == 1
    assert "An earlier amended goal" not in goal


def test_children_cut_before_and_after_the_amendment_keep_their_branches(split: InPlaceRepos) -> None:
    context, _args = _amend(split)
    payload = context.stage_results[FlowStage.EXECUTE.value].payload
    amended_acceptance = sub_intent_item(payload, payload[PROGRESS_KEY][2])["goal"]
    publish_child(split.host, PENDING_CHILD, _PLAN_BRANCH, "pending-child", amended_acceptance)
    context.agent, context.model = AGENT, MODEL

    progress = initial_progress(payload["sub_intents"], _PLAN_BRANCH, context, 1797597100)

    assert [entry["intent_branch"] for entry in progress[1:]] == [HALTED_CHILD, PENDING_CHILD]


def test_the_combined_pull_request_review_reads_the_amended_intent(split: InPlaceRepos) -> None:
    context, _args = _amend(split)
    checked_git(split.host, "checkout", "-q", "-B", _EXECUTION_BRANCH, f"origin/{_EXECUTION_BRANCH}")

    row = _intent_row(str(split.host), _EXECUTION_BRANCH.removesuffix("/_"))

    amended = (_AMENDED_GOAL, AMENDED_CONSTRAINTS, _AMENDED_CRITERIA)
    assert (row["goal"], row["constraints"], row["acceptance_criteria"]) == amended
    assert _acceptance_criteria_of(context) == _AMENDED_CRITERIA
    assert context.review_iterations_done == 0


def test_merged_children_are_left_to_the_final_review_and_the_log_says_so(split: InPlaceRepos) -> None:
    context, _args = _amend(split)

    assert context.stage_results[FlowStage.EXECUTE.value].payload[PROGRESS_KEY][0] == _progress()[0]
    assert _child_goal(context, 1) == ITEMS[0]["goal"]
    left = [
        line for line in context.logs if "'merged-child' already merged are neither run again nor rewritten" in line
    ]
    assert left and "review and resolve of the combined pull request" in left[0]


def test_a_dry_run_decides_and_reports_alike_and_writes_nothing(split: InPlaceRepos) -> None:
    written_before = _written(split)

    dry, dry_args = _amend(split, dry_run=True)

    assert (_written(split), dry.to_dict()) == (written_before, split.checkpoint_context().to_dict())
    real, real_args = _amend(split)
    stage = _amended_split_resume_stage(real, KEPT_STAGE, real_args.from_stage)
    assert real_args.decision is None and f"would start at stage '{stage}'" in dry_args.decision
    assert all(name in dry_args.decision for name in real.intent_data[_SPLIT_AMENDMENT_KEY]["amended_fields"])


def test_replanning_amendment_of_a_decomposed_plan_is_recorded_as_a_split_amendment(repos: InPlaceRepos) -> None:
    context = repos.checkpoint_context()
    progress = [{"index": 1, "slug": "child", "intent_branch": child_branch(_PLAN_BRANCH, 1797596000)}]
    payload = {"decomposed": True, "children_progress": progress, "plan_branch": _PLAN_BRANCH}
    context.stage_results[FlowStage.EXECUTE.value] = StageResult(FlowStage.EXECUTE, StageStatus.FAILED, payload=payload)
    repos.write_checkpoint(context)

    amended = repos.amend(_amended(acceptance_criteria=_AMENDED_CRITERIA))

    assert amended.intent_data[_SPLIT_AMENDMENT_KEY]["amended_fields"] == ["acceptance_criteria"]
    assert AMENDMENT_IN_PLACE_KEY not in amended.intent_data
    assert _SPLIT_AMENDMENT_KEY in repos.newest_intent_row(_EXECUTION_BRANCH)
    assert AMENDMENT_IN_PLACE_KEY not in repos.newest_intent_row(_EXECUTION_BRANCH)


def _approved_then(flow: InPlaceRepos, row: dict[str, Any]) -> tuple[FlowContext, str, str]:
    approved = checked_git(flow.host, "rev-parse", "HEAD")
    context = flow.checkpoint_context()
    consensus = {"consensus": {"approved": True, "target_commit": approved}}
    context.stage_results["review"] = StageResult(FlowStage.REVIEW, StageStatus.APPROVED, payload=consensus)
    ledger = flow.host / "holon-knowledge" / "ledger" / "intents.jsonl"
    ledger.write_text(ledger.read_text(encoding="utf-8") + json.dumps(row) + "\n", encoding="utf-8")
    checked_git(flow.host, "commit", "-qam", f"record a {row['status']} row")
    return context, approved, checked_git(flow.host, "rev-parse", "HEAD")


APPROVED_CHILDREN = [
    ("review", True, REVIEW_DONE, "merge"),
    ("amended", True, REVIEW_DONE, "resume"),
    ("review", False, REVIEW_DONE, "merge"),
    ("amended", False, REVIEW_DONE, None),
    ("review", True, FAILED, "resume"),
    ("amended", True, FAILED, "resume"),
]


@pytest.mark.parametrize(("row", "saved", "status", "action"), APPROVED_CHILDREN)
def test_an_approved_child_of_a_loaded_split_merges_only_on_an_approval_that_still_counts(
    split: InPlaceRepos, row: str, saved: bool, status: str, action: str | None
) -> None:
    child, _approved, head = _approved_then(split, {"status": row})
    child.intent_branch = child.execution_branch = HALTED_CHILD
    del child.stage_results[FlowStage.EXECUTE.value]
    checked_git(split.host, "update-ref", f"refs/remotes/origin/{HALTED_CHILD}", head)
    path = Path(get_default_checkpoint_path(str(split.host), HALTED_CHILD.removesuffix("/_")))
    if saved:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"context": child.to_dict(), "current_stage": "completed"}), encoding="utf-8")
    context = split.checkpoint_context()
    entry = context.stage_results[FlowStage.EXECUTE.value].payload[PROGRESS_KEY][1]
    entry.update(status=status, pr_number=9, execution_branch=HALTED_CHILD)
    written_before = _written(split)
    if action is None:
        with pytest.raises(CliRefusal, match="'halted-child' finished its review, but its intent was amended"):
            judge_review_done_children(argparse.Namespace(dry_run=False), context)
        assert (_written(split), path.exists(), entry["status"]) == (written_before, False, REVIEW_DONE)
        return
    judge_review_done_children(argparse.Namespace(dry_run=False), context)
    assert next_child_action(entry, checkpoint_exists=saved) == action
    if saved:
        resumed, counts = load_checkpoint(str(path)), row == "review"
        assert bool(approved_head_of(resumed.context)) is counts
        assert resumed.current_stage == (FlowStage.COMPLETED if counts else FlowStage.REVIEW)
        judge_review_done_children(argparse.Namespace(dry_run=False), context)
        assert load_checkpoint(str(path)).context.logs == resumed.context.logs


@pytest.mark.parametrize(("row", "stage"), [({"status": "review"}, "calibrate"), ({"status": "amended"}, "review")])
def test_a_completed_amended_split_parent_reviews_again_only_for_an_unreviewed_amendment(
    split: InPlaceRepos, row: dict[str, Any], stage: str
) -> None:
    _amend(split)
    context, _approved, head = _approved_then(split, row)
    payload = context.stage_results[FlowStage.EXECUTE.value].payload
    for entry in payload[PROGRESS_KEY]:
        entry["status"] = MERGED
    integrated = StageResult(FlowStage.EXECUTE, StageStatus.SUCCESS, payload=payload)
    context.stage_results[FlowStage.EXECUTE.value] = integrated
    checked_git(split.host, "update-ref", f"refs/remotes/origin/{_EXECUTION_BRANCH}", head)

    assert _amended_split_resume_stage(context, FlowStage.COMPLETED.value, None) == stage


def test_later_resume_with_the_unchanged_intent_file_reports_no_difference(repos: InPlaceRepos) -> None:
    repos.amend(_amended(goal=_AMENDED_GOAL))
    written_before = repos.written_state()

    context = repos.amend(_amended(goal=_AMENDED_GOAL), amend_intent=False)

    assert context.intent_amended is False
    assert repos.written_state() == written_before
