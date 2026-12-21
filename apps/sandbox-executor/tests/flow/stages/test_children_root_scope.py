from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.checkpoint import save_checkpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.stages.child_resume_state import _load_child_checkpoint
from sandbox_executor.flow.stages.children import _build_child_intent, _child_context

CHILD_ENTRY = {"index": 1, "slug": "child", "intent_branch": "I-1-parent--1-child/_"}
CHILD_PAYLOAD = {"plan_branch": "I-1-parent/P-2-a-m/_", "sub_intents": [{"goal": "Do the child"}]}
ROOT_SCOPE = ["apps/a.py", "apps/b.py"]
ENGINE_EXPANSION = {"path": "tests/test_a.py", "reason": "execution changed the file", "stage": "execute"}


def _parent(intent_data: dict[str, Any]) -> FlowContext:
    return FlowContext(token_reduce=False, intent_data={"slug": "parent", **intent_data})


def _rebuild(intent_data: dict[str, Any]) -> dict[str, Any]:
    return _build_child_intent(_parent(intent_data), CHILD_PAYLOAD, CHILD_ENTRY)


def test_the_rebuilt_child_intent_carries_the_root_scope():
    child = _rebuild({"scope": ROOT_SCOPE})

    assert child["root_scope"] == ROOT_SCOPE


def test_the_root_scope_on_the_child_is_a_copy_not_an_alias():
    context = _parent({"scope": list(ROOT_SCOPE)})
    child = _build_child_intent(context, CHILD_PAYLOAD, CHILD_ENTRY)

    child["root_scope"].append("apps/c.py")

    assert context.intent_data["scope"] == ROOT_SCOPE


@pytest.mark.parametrize(
    ("scope", "carried"),
    [
        (None, False),
        ("apps/a.py", False),
        ([], False),
        (ROOT_SCOPE, True),
    ],
)
def test_root_scope_is_carried_only_for_a_non_empty_scope_list(scope: Any, carried: bool) -> None:
    child = _rebuild({} if scope is None else {"scope": scope})

    assert ("root_scope" in child) is carried


def test_an_amended_root_scope_reaches_a_child_rebuilt_after_the_amendment():
    context = _parent({"scope": ["apps/a.py"]})
    before = _build_child_intent(context, CHILD_PAYLOAD, CHILD_ENTRY)
    context.intent_data["scope"] = ["apps/a.py", "tests/test_a.py"]

    after = _build_child_intent(context, CHILD_PAYLOAD, CHILD_ENTRY)

    assert before["root_scope"] == ["apps/a.py"]
    assert after["root_scope"] == ["apps/a.py", "tests/test_a.py"]


def test_a_depth_two_grandchild_inherits_the_root_scope():
    child = _rebuild({"scope": ROOT_SCOPE})
    grandchild_payload = {"plan_branch": "I-1-parent--1-child/P-2-g/_", "sub_intents": [{"goal": "Go deeper"}]}
    grandchild_entry = {"index": 1, "slug": "grandchild", "intent_branch": "I-1-parent--1-child--1-grandchild/_"}

    grandchild = _build_child_intent(_parent(child), grandchild_payload, grandchild_entry)

    assert grandchild["root_scope"] == ROOT_SCOPE


def test_the_child_scope_field_stays_untouched_by_the_root_scope_key():
    child = _rebuild({"scope": ROOT_SCOPE})

    assert "scope" not in child


@pytest.mark.parametrize("amended", [True, False])
def test_the_child_context_copies_the_amendment_flag(amended: bool) -> None:
    context = _parent({"scope": ROOT_SCOPE})
    context.intent_amended = amended

    child = _child_context(context, _build_child_intent(context, CHILD_PAYLOAD, CHILD_ENTRY))

    assert child.intent_amended is amended


def test_the_amendment_flag_is_never_checkpointed(tmp_path: Path) -> None:
    context = _parent({"scope": ROOT_SCOPE})
    context.intent_amended = True

    restored = FlowContext.from_dict(context.to_dict())

    assert "intent_amended" not in context.to_dict()
    assert restored.intent_amended is False


def _saved_child_checkpoint(tmp_path: Path, *, replan_attempts: int, scope_expansion: list[Any] | None) -> Path:
    saved_intent: dict[str, Any] = {"slug": "child"}
    if scope_expansion is not None:
        saved_intent["scope_expansion"] = scope_expansion
    child_ctx = FlowContext(
        target_worktree=str(tmp_path),
        intent_data=saved_intent,
        intent_branch="I-1-parent--1-child/_",
        plan_branch="I-1-parent/P-2-a-m/_",
        replan_attempts=replan_attempts,
        token_reduce=False,
    )
    path = Path(get_default_checkpoint_path(child_ctx.target_worktree, "I-1-parent--1-child"))
    child_ctx.stage_results[FlowStage.PLAN.value] = StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS)
    save_checkpoint(child_ctx, str(path))
    return path


def _resumed_child(
    tmp_path: Path, *, replan_attempts: int, scope_expansion: list[Any] | None, amended: bool
) -> FlowContext:
    _saved_child_checkpoint(tmp_path, replan_attempts=replan_attempts, scope_expansion=scope_expansion)
    context = _parent({"scope": ROOT_SCOPE})
    context.target_worktree = str(tmp_path)
    context.intent_amended = amended
    child = _child_context(context, _build_child_intent(context, CHILD_PAYLOAD, CHILD_ENTRY))
    _stage, error = _load_child_checkpoint(context, child, CHILD_ENTRY)
    assert error is None
    return child


def test_an_amended_resume_resets_the_replan_budget(tmp_path: Path) -> None:
    child = _resumed_child(tmp_path, replan_attempts=2, scope_expansion=[ENGINE_EXPANSION], amended=True)

    assert child.replan_attempts == 0


def test_an_amended_resume_carries_the_recorded_scope_expansion(tmp_path: Path) -> None:
    child = _resumed_child(tmp_path, replan_attempts=2, scope_expansion=[ENGINE_EXPANSION], amended=True)

    assert child.intent_data["scope_expansion"] == [ENGINE_EXPANSION]


def test_an_unamended_resume_keeps_the_saved_replan_count(tmp_path: Path) -> None:
    child = _resumed_child(tmp_path, replan_attempts=2, scope_expansion=[ENGINE_EXPANSION], amended=False)

    assert child.replan_attempts == 2
    assert "scope_expansion" not in child.intent_data


def test_a_checkpoint_saved_before_the_amendment_keys_resumes_unchanged(tmp_path: Path) -> None:
    child = _resumed_child(tmp_path, replan_attempts=1, scope_expansion=None, amended=True)

    assert child.replan_attempts == 0
    assert "scope_expansion" not in child.intent_data
