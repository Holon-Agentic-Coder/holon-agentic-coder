from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.checkpoint import save_checkpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.child_progress import (
    HELD,
    check_child_plan_base_ci,
    next_child_action,
)
from sandbox_executor.flow.github.merge import MergeResult
from sandbox_executor.flow.stages.children import _build_child_intent, resume_children

from tests.flow.decomposition_fakes import UNSYNCED_GATE, halted_review
from tests.test_base_ci_gate import FAILED_CHECKS, GREEN_CHECKS, PENDING_CHECKS, FakeBase

_READY: dict[str, StageResult] = {
    "intent": StageResult(stage=FlowStage.INTENT, status=StageStatus.SUCCESS),
    "review": halted_review(7, "https://github.com/o/r/pull/7"),
    "calibrate": StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SKIPPED, payload={"skipped_by_flag": True}),
}


@pytest.mark.parametrize(
    ("parent_intent", "item", "expected"),
    [
        ({"slug": "parent", "repairs_base": True}, {"goal": "g"}, True),
        ({"slug": "parent"}, {"goal": "g", "repairs_base": True}, True),
        ({"slug": "parent", "repairs_base": False}, {"goal": "g", "repairs_base": True}, True),
        ({"slug": "parent"}, {"goal": "g"}, None),
        ({"slug": "parent", "repairs_base": "true"}, {"goal": "g", "repairs_base": 1}, None),
        ({"slug": "parent", "repairs_base": "TRACK-1"}, {"goal": "g", "repairs_base": "true"}, None),
    ],
)
def test_build_child_intent_inherits_repairs_base_only_when_boolean_true(
    parent_intent: dict[str, Any], item: dict[str, Any], expected: bool | None
) -> None:
    context = FlowContext(token_reduce=False, intent_data=parent_intent)
    entry = {"index": 1, "slug": "child", "intent_branch": "I-1-parent/P-2-a-m/P-3-a-m/_"}
    payload = {"plan_branch": "I-1-parent/P-2-a-m/_", "sub_intents": [item]}

    child = _build_child_intent(context, payload, entry)

    if expected is True:
        assert child.get("repairs_base") is True
    else:
        assert "repairs_base" not in child


@pytest.mark.parametrize(
    ("entry", "has_checkpoint", "expected"),
    [
        ({"status": HELD}, True, "resume"),
        ({"status": HELD}, False, "dispatch"),
        ({"status": HELD, "execution_branch": "I-1/P-2/E-3/_"}, False, "resume"),
        ({"status": HELD, "pr_number": 7}, False, "resume"),
    ],
)
def test_next_child_action_handles_held_status(entry: dict[str, Any], has_checkpoint: bool, expected: str) -> None:
    assert next_child_action(entry, checkpoint_exists=has_checkpoint) == expected


def _write_child_checkpoint(tmp_path: Path, intent_branch: str, plan_branch: str) -> Path:
    child_ctx = FlowContext(
        target_worktree=str(tmp_path),
        intent_data={"slug": "second", "branch": intent_branch.removesuffix("/_")},
        intent_branch=intent_branch,
        plan_branch=plan_branch,
        token_reduce=False,
    )
    child_ctx.stage_results[FlowStage.INTENT.value] = StageResult(stage=FlowStage.INTENT, status=StageStatus.SUCCESS)
    child_ctx.stage_results[FlowStage.PLAN.value] = StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)
    path = Path(get_default_checkpoint_path(child_ctx.target_worktree, intent_branch.removesuffix("/_")))
    save_checkpoint(child_ctx, str(path))
    return path


NEW_FORM = ("I-1-parent/P-2-a-m/P-3-a-m/_", "I-1-parent/P-2-a-m/P-3-a-m-2/_")
OLD_FORM = ("I-1-parent/P-2-a-m--1-first/_", "I-1-parent/P-2-a-m--2-second/_")


def _two_child_resume_payload(
    plan_branch: str, second_item: dict[str, Any] | None = None, children: tuple[str, str] = NEW_FORM
) -> dict[str, Any]:
    return {
        "decomposed": True,
        "plan_branch": plan_branch,
        "sub_intents": [{"slug": "first", "goal": "One"}, second_item or {"slug": "second", "goal": "Two"}],
        "children_progress": [
            {
                "index": 1,
                "slug": "first",
                "intent_branch": children[0],
                "status": "merged",
                "merge_commit": "m1",
                "pr_number": 11,
            },
            {
                "index": 2,
                "slug": "second",
                "intent_branch": children[1],
                "status": "pending",
            },
        ],
    }


def _resume_with_fake_base(
    tmp_path: Path,
    intent_data: dict[str, Any],
    payload: dict[str, Any],
    base: FakeBase,
    run_child: Callable[[FlowContext, FlowStage | None], dict[str, StageResult]],
) -> StageResult:
    ctx = FlowContext(target_worktree=str(tmp_path), intent_data=intent_data, token_reduce=False)
    stages = "sandbox_executor.flow.stages.children"

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f"{stages}.reconcile_with_origin", lambda *_a, **_k: [])
        mp.setattr(f"{stages}._sync_sub_intent_plan_branch", lambda *_a, **_k: None)
        mp.setattr(f"{stages}._fetch_refspecs_error", lambda *_a, **_k: None)
        mp.setattr(f"{stages}.save_checkpoint", lambda *_a, **_k: None)
        mp.setattr(f"{stages}._sync_and_retest_child", lambda *_a, **_k: UNSYNCED_GATE)
        mp.setattr(f"{stages}.merge_child_pr", lambda *_a, **_k: MergeResult(True, "m2"))
        mp.setattr(
            f"{stages}.integrate_children",
            lambda _context, _start_time, payload: StageResult(
                stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload=payload
            ),
        )
        mp.setattr(
            f"{stages}.check_child_plan_base_ci",
            lambda c, p, e: check_child_plan_base_ci(c, p, e, seams=base.seams()),
        )
        return resume_children(
            ctx,
            StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED, payload=payload),
            run_child=run_child,
        )


@pytest.mark.parametrize(
    ("checks", "expected_verdict", "children"),
    [
        (FAILED_CHECKS, "failed", NEW_FORM),
        (PENDING_CHECKS, "pending", NEW_FORM),
        (None, "unreadable", NEW_FORM),
        (FAILED_CHECKS, "failed", OLD_FORM),
    ],
    ids=["failed", "pending", "unreadable", "failed-old-form"],
)
def test_non_repair_sibling_is_held_on_blocked_plan_branch_preserving_checkpoint_and_resumes_when_green(
    tmp_path: Path, checks: list[dict[str, Any]] | None, expected_verdict: str, children: tuple[str, str]
) -> None:
    plan_branch = "I-1-parent/P-2-a-m/_"
    payload = _two_child_resume_payload(plan_branch, children=children)
    checkpoint_path = _write_child_checkpoint(tmp_path, payload["children_progress"][1]["intent_branch"], plan_branch)
    checkpoint_bytes = checkpoint_path.read_bytes()

    dispatched: list[tuple[FlowContext, FlowStage | None]] = []

    def stub_child(child_ctx: FlowContext, from_stage: FlowStage | None) -> dict[str, StageResult]:
        dispatched.append((child_ctx, from_stage))
        return _READY

    held_res = _resume_with_fake_base(tmp_path, {"slug": "parent"}, payload, FakeBase([checks]), stub_child)

    assert held_res.status == StageStatus.FAILED
    assert dispatched == []
    assert checkpoint_path.read_bytes() == checkpoint_bytes
    second = held_res.payload["children_progress"][1]
    assert second["status"] == HELD
    assert second["base_ci"]["verdict"] == expected_verdict
    assert second["base_ci"]["branch"] == plan_branch
    assert second["hold_reason"]

    resumed_res = _resume_with_fake_base(
        tmp_path, {"slug": "parent"}, held_res.payload, FakeBase([GREEN_CHECKS]), stub_child
    )

    assert resumed_res.status == StageStatus.SUCCESS
    assert len(dispatched) == 1
    assert dispatched[0][1] == FlowStage.EXECUTE
    resumed_second = resumed_res.payload["children_progress"][1]
    assert resumed_second["status"] == "merged"
    assert "base_ci" not in resumed_second
    assert "hold_reason" not in resumed_second


def test_mid_child_non_repair_base_ci_refusal_marks_entry_held(tmp_path: Path) -> None:
    plan_branch = "I-1-parent/P-2-a-m/_"
    payload = _two_child_resume_payload(plan_branch)
    refusal = StageResult(
        stage=FlowStage.EXECUTE,
        status=StageStatus.FAILED,
        error="Execute stage refused: base I-1-parent/P-2-a-m/_ a1b2c3d is failed: unit",
        payload={"base_ci": {"branch": plan_branch, "verdict": "failed", "repairs_base": False}},
    )

    res = _resume_with_fake_base(
        tmp_path,
        {"slug": "parent"},
        payload,
        FakeBase([GREEN_CHECKS]),
        lambda _child, _from: {"execute": refusal},
    )

    assert res.status == StageStatus.FAILED
    second = res.payload["children_progress"][1]
    assert second["status"] == HELD
    assert second["base_ci"]["verdict"] == "failed"
    assert "Execute stage refused" in second["hold_reason"]


@pytest.mark.parametrize(
    ("parent_intent", "second_item"),
    [
        ({"slug": "parent", "repairs_base": True}, {"slug": "second", "goal": "Two"}),
        ({"slug": "parent"}, {"slug": "second", "goal": "Two", "repairs_base": True}),
    ],
    ids=["inherited-from-parent", "set-on-sub-intent"],
)
@pytest.mark.parametrize("checks", [FAILED_CHECKS, PENDING_CHECKS], ids=["red", "pending"])
def test_repair_child_proceeds_and_merges_on_red_or_pending_plan_branch(
    tmp_path: Path, parent_intent: dict[str, Any], second_item: dict[str, Any], checks: list[dict[str, Any]]
) -> None:
    plan_branch = "I-1-parent/P-2-a-m/_"
    payload = _two_child_resume_payload(plan_branch, second_item=second_item)
    seen_intents: list[dict[str, Any]] = []

    def stub_child(child_ctx: FlowContext, _from_stage: FlowStage | None) -> dict[str, StageResult]:
        seen_intents.append(child_ctx.intent_data)
        return _READY

    res = _resume_with_fake_base(tmp_path, parent_intent, payload, FakeBase([checks]), stub_child)

    assert res.status == StageStatus.SUCCESS
    assert len(seen_intents) == 1
    assert seen_intents[0].get("repairs_base") is True
    assert res.payload["children_progress"][1]["status"] == "merged"


def test_repair_child_fails_closed_on_unreadable_plan_branch_ci(tmp_path: Path) -> None:
    plan_branch = "I-1-parent/P-2-a-m/_"
    payload = _two_child_resume_payload(plan_branch)
    dispatched: list[FlowContext] = []

    def stub_child(child_ctx: FlowContext, _from_stage: FlowStage | None) -> dict[str, StageResult]:
        dispatched.append(child_ctx)
        return _READY

    res = _resume_with_fake_base(
        tmp_path, {"slug": "parent", "repairs_base": True}, payload, FakeBase([None]), stub_child
    )

    assert res.status == StageStatus.FAILED
    assert dispatched == []
    second = res.payload["children_progress"][1]
    assert second["status"] == "failed"
    assert second["base_ci"]["verdict"] == "unreadable"
    assert "hold_reason" not in second


def test_resumed_held_repair_child_transitions_from_held_to_failed_on_unreadable_ci(tmp_path: Path) -> None:
    plan_branch = "I-1-parent/P-2-a-m/_"
    payload = _two_child_resume_payload(plan_branch)
    payload["children_progress"][1]["status"] = HELD
    payload["children_progress"][1]["hold_reason"] = "base CI failed"
    dispatched: list[FlowContext] = []

    def stub_child(child_ctx: FlowContext, _from_stage: FlowStage | None) -> dict[str, StageResult]:
        dispatched.append(child_ctx)
        return _READY

    res = _resume_with_fake_base(
        tmp_path, {"slug": "parent", "repairs_base": True}, payload, FakeBase([None]), stub_child
    )

    assert res.status == StageStatus.FAILED
    assert dispatched == []
    second = res.payload["children_progress"][1]
    assert second["status"] == "failed"
    assert second["base_ci"]["verdict"] == "unreadable"
    assert "hold_reason" not in second
