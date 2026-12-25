from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint import intent_creator, planner_helpers
from sandbox_executor.entrypoint.executor.prompt import ExecutionPromptInputs, build_execution_prompt
from sandbox_executor.flow import FlowContext, StageStatus
from sandbox_executor.flow.stages import plan_scope_guard, touch_set_guard
from sandbox_executor.flow.stages.children import _build_child_intent
from sandbox_executor.flow.stages.plan import PlanStage
from sandbox_executor.flow.stages.plan_scope_exclusion import _excluded_path_refusals
from sandbox_executor.flow.stages.touch_set_guard import (
    _TOUCH_SET_WIDENING_EXCLUDED,
    _excluded_change_replan_feedback,
    touch_set_violation_result,
)
from sandbox_executor.touch_set import TouchSet

CHILD = "I-1-parent/P-2-a-m/P-3-a-m"
CHILD_ENTRY = {"index": 1, "slug": "child", "intent_branch": f"{CHILD}/_"}
CHILD_PAYLOAD = {"plan_branch": "I-1-parent/P-2-a-m/_", "sub_intents": [{"goal": "Do the child"}]}
GRANDCHILD_ENTRY = {"index": 1, "slug": "grandchild", "intent_branch": f"{CHILD}/P-4-a-m/_"}
GRANDCHILD_PAYLOAD = {"plan_branch": f"{CHILD}/_", "sub_intents": [{"goal": "Go deeper"}]}
EXCLUDED_FILE = "lib/extra.py"
SCOPE_FILE = "src/app.py"
SAFETY_LISTS = {
    "constraints": ["Never edit any module budget file."],
    "out_of_scope": ["holon-config/hygiene/module_budgets.json"],
    "reserved": ["lib/"],
}
PLAN_BRANCH = "I-1-parent/P-2-a-m/P-3-a-m/P-5-a-m/_"
EXEC_BRANCH = "I-1-parent/P-2-a-m/P-3-a-m/P-5-a-m/E-6-a-m/_"
ENGINE_EXPANSION = {"path": "tests/test_app.py", "reason": "execution changed the file", "stage": "execute"}


def _root_intent(**extra: Any) -> dict[str, Any]:
    return {"slug": "parent", "scope": [SCOPE_FILE], **SAFETY_LISTS, **extra}


def _descendant_of(intent_data: dict[str, Any], depth: int = 1) -> dict[str, Any]:
    lineage = [(CHILD_PAYLOAD, CHILD_ENTRY), (GRANDCHILD_PAYLOAD, GRANDCHILD_ENTRY)]
    for payload, entry in lineage[:depth]:
        intent_data = _build_child_intent(FlowContext(token_reduce=False, intent_data=intent_data), payload, entry)
    return intent_data


def _plan_listing(*paths: str) -> str:
    bullets = "".join(f"- `{path}`\n" for path in paths)
    return f"# Plan\n\n## Touch Set\n\n{bullets}\n## Step 1: x\n"


@pytest.mark.parametrize("depth", [1, 2], ids=["child", "grandchild"])
def test_a_descendant_intent_holds_the_parent_safety_lists(depth: int):
    descendant = _descendant_of(_root_intent(), depth)

    assert {name: descendant[name] for name in SAFETY_LISTS} == SAFETY_LISTS


@pytest.mark.parametrize("depth", [1, 2], ids=["child", "grandchild"])
def test_the_inherited_lists_are_copies_not_aliases(depth: int):
    parent = _root_intent(**{name: list(values) for name, values in SAFETY_LISTS.items()})
    descendant = _descendant_of(parent, depth)

    for name in SAFETY_LISTS:
        descendant[name].append("docs/extra.md")

    assert {name: parent[name] for name in SAFETY_LISTS} == SAFETY_LISTS


@pytest.mark.parametrize("value", [None, "lib/", {"path": "lib/"}])
def test_a_missing_or_non_list_parent_value_is_not_inherited(value: Any):
    parent = {"slug": "parent", "scope": [SCOPE_FILE]}
    if value is not None:
        parent.update(dict.fromkeys(SAFETY_LISTS, value))

    child = _descendant_of(parent)

    assert not set(SAFETY_LISTS) & child.keys()


def test_the_planner_prompt_of_a_grandchild_shows_the_lists(tmp_path: Path):
    grandchild = _descendant_of(_root_intent(), 2)
    plan_md_rel = "plans/grandchild/P-1-test.md"
    plan_context = planner_helpers.PlanContext(
        repo_dir=str(tmp_path),
        intent_branch=GRANDCHILD_ENTRY["intent_branch"],
        intent_branch_prefix=GRANDCHILD_ENTRY["intent_branch"].removesuffix("/_"),
        plan_id="P-1-test",
        plan_branch=PLAN_BRANCH,
        plan_seq=1700000000,
        agent_name="pi-agent",
        model_name="claude-sonnet",
        safe_model="claude-sonnet",
        entropy_budget=10.0,
        plan_md_rel=plan_md_rel,
        plan_md_path=str(tmp_path / plan_md_rel),
    )

    intent_json = planner_helpers.build_template_values(plan_context, "1.0", grandchild)["intent_json"]

    for entry in (value for values in SAFETY_LISTS.values() for value in values):
        assert entry in intent_json


def test_the_executor_prompt_of_a_grandchild_shows_the_lists(tmp_path: Path):
    executed_intent = intent_creator._ledger_row(_descendant_of(_root_intent(), 2))
    inputs = ExecutionPromptInputs({}, _plan_listing(SCOPE_FILE), executed_intent, targeted_tests=True)

    prompt = build_execution_prompt(str(tmp_path), PLAN_BRANCH, inputs, "E-6-a-m")

    assert {name: executed_intent[name] for name in SAFETY_LISTS} == SAFETY_LISTS
    for entry in (value for values in SAFETY_LISTS.values() for value in values):
        assert entry in prompt


def test_the_child_plan_touch_set_never_admits_the_excluded_file(tmp_path: Path):
    child = {**_descendant_of(_root_intent()), "scope_expansion": [dict(ENGINE_EXPANSION)]}
    plan_content = _plan_listing(SCOPE_FILE, EXCLUDED_FILE)
    out_of_scope = plan_scope_guard._out_of_scope_touch_set_paths(child, plan_content)
    stage = PlanStage(
        context=FlowContext(token_reduce=False, intent_data=child),
        start_time="2026-12-25T00:00:00Z",
        intent_prefix=CHILD,
        repo_dir=str(tmp_path),
        plan_branch=PLAN_BRANCH,
        plan_content=plan_content,
    )

    refused = stage.widen_or_refuse(out_of_scope)

    assert out_of_scope == [EXCLUDED_FILE]
    assert EXCLUDED_FILE in _excluded_path_refusals(child, out_of_scope)
    assert refused is not None and refused.status == StageStatus.FAILED
    assert child["scope_expansion"] == [ENGINE_EXPANSION]
    assert stage.scope_widening == []


@pytest.mark.parametrize("flow_intent", [_root_intent, lambda: _descendant_of(_root_intent())], ids=["root", "child"])
def test_stage_3_refuses_the_excluded_change_without_widening(monkeypatch: pytest.MonkeyPatch, flow_intent):
    intent_data = flow_intent()
    context = FlowContext(
        token_reduce=False, intent_data=intent_data, plan_branch=PLAN_BRANCH, execution_branch=EXEC_BRANCH
    )
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(
        touch_set_guard, "_resolve_effective_touch_set", lambda *_a, **_k: TouchSet.from_row([SCOPE_FILE])
    )
    monkeypatch.setattr(
        touch_set_guard,
        "_append_superseding_execution_row",
        lambda _ctx, _branch, row, _base=None: recorded.append(row),
    )
    summary_row = {"execution_id": "E-6-a-m", "test_pass_rate": 1.0}
    base_payload = {"execution_branch": EXEC_BRANCH, "status": "success"}

    result = touch_set_violation_result(
        context, "2026-12-25T00:00:00Z", summary_row, [SCOPE_FILE, EXCLUDED_FILE], base_payload
    )

    assert result is not None and result.status == StageStatus.FAILED
    assert result.payload[_TOUCH_SET_WIDENING_EXCLUDED] == [EXCLUDED_FILE]
    assert not {"touch_set_violation", "scope_widening", "execution_branch_preserved"} & result.payload.keys()
    assert "replan_requested" not in result.payload
    assert "scope_expansion" not in intent_data
    assert recorded[-1]["failure_reason"] == _TOUCH_SET_WIDENING_EXCLUDED and "scope_widening" not in recorded[-1]


def test_the_child_planner_never_records_the_excluded_file_after_the_feedback(tmp_path: Path, capsys):
    child = _descendant_of(_root_intent())
    feedback = _excluded_change_replan_feedback(PLAN_BRANCH, _excluded_path_refusals(child, [EXCLUDED_FILE]), 1)
    plan = tmp_path / "P-5.md"
    plan.write_text(_plan_listing(SCOPE_FILE), encoding="utf-8")

    row = planner_helpers._touch_set_field(str(plan), child, replan_feedback=feedback)

    assert row == {"touch_set": [{"path": SCOPE_FILE}]}
    assert EXCLUDED_FILE not in capsys.readouterr().err


@pytest.mark.parametrize("depth", [1, 2], ids=["child", "grandchild"])
def test_a_descendant_skips_a_root_scope_path_like_its_root(depth: int):
    root = _root_intent(scope=[SCOPE_FILE, EXCLUDED_FILE])
    descendant = _descendant_of(root, depth)
    plan_content = _plan_listing(SCOPE_FILE, EXCLUDED_FILE)

    assert descendant["root_scope"] == [SCOPE_FILE, EXCLUDED_FILE]
    for intent_data in (root, descendant):
        assert _excluded_path_refusals(intent_data, [EXCLUDED_FILE]) == {}
        assert plan_scope_guard._out_of_scope_touch_set_paths(intent_data, plan_content) == []
