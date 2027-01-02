from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.admission_decision import AdmissionConflict, AdmissionDecision
from sandbox_executor.flow.context import FlowContext, StageStatus
from sandbox_executor.flow.stages import touch_set_guard, touch_set_widening
from sandbox_executor.flow.stages.touch_set_guard import (
    _TOUCH_SET_WIDENING_EXCLUDED,
    TOUCH_SET_VIOLATION,
    touch_set_violation_result,
)
from sandbox_executor.module_budget_guard import MODULE_BUDGET_CHANGE_REFUSED, MODULE_BUDGET_CONFIG

from tests.flow.helpers import _configure_identity, _git

PLAN_BRANCH = "I-1-rule/P-1-a-b/_"
EXEC_BRANCH = "I-1-rule/P-1-a-b/E-1-a-b/_"
WORKFLOW_PATH = ".github/workflows/ci.yml"
REGISTRY_MAIN = "apps/app/src/pkg/env_registry.py"
REGISTRY_PART = "apps/app/src/pkg/env_registry_core.py"
REGISTRY_NEW = "apps/app/src/pkg/env_registry_ci.py"
ENV_DOC = "docs/environment_variables.md"
TEST_WF_A = "apps/app/tests/test_ci_workflow.py"
TEST_WF_B = "apps/app/tests/test_ci_matrix.py"
TEST_WF_C = "apps/app/tests/test_ci_permissions.py"
SEVEN_RULE_FILES = [
    REGISTRY_MAIN,
    REGISTRY_PART,
    REGISTRY_NEW,
    ENV_DOC,
    TEST_WF_A,
    TEST_WF_B,
    TEST_WF_C,
]
PLANNED_SOURCE = "apps/app/src/pkg/runner.py"
SIBLING_COMPANION = "apps/app/src/pkg/runner_helper.py"
UNRELATED_SOURCE = "apps/other/src/other/unrelated.py"
TEST_NO_WORKFLOW = "apps/app/tests/test_unrelated.py"
TEST_NEW_WORKFLOW = "apps/app/tests/test_new_ci_workflow.py"
START_TIME = "2027-01-01T00:00:00Z"


def _seed_rule_repo(flow_repos: tuple[Path, Path]) -> Path:
    host, _origin = flow_repos
    _configure_identity(host)
    files = {
        WORKFLOW_PATH: "name: ci\non: [push]\n",
        PLANNED_SOURCE: "def run():\n    return 1\n",
        REGISTRY_MAIN: "VARS = []\n",
        REGISTRY_PART: "CORE = []\n",
        ENV_DOC: "# Environment variables\n",
        TEST_WF_A: "WORKFLOW = '.github/workflows/ci.yml'\n",
        TEST_WF_B: "def test_ci():\n    assert 'ci.yml'\n",
        TEST_WF_C: "TARGET = 'ci.yml'\n",
        TEST_NO_WORKFLOW: "def test_other():\n    assert 'other.yml'\n",
    }
    for rel, content in files.items():
        target = host / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(host, "add", *files.keys())
    _git(host, "commit", "-q", "-m", "seed repository rule files")
    _git(host, "push", "-q", "origin", "main")
    _git(host, "checkout", "-q", "-B", PLAN_BRANCH, "main")
    plan_row = {
        "plan_id": "P-1-a-b",
        "intent_branch": "I-1-rule/_",
        "touch_set": [{"path": WORKFLOW_PATH}, {"path": PLANNED_SOURCE}],
    }
    with (host / "holon-knowledge/ledger/plans.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(plan_row) + "\n")
    _git(host, "commit", "-q", "-am", "plan")
    _git(host, "push", "-q", "origin", f"HEAD:refs/heads/{PLAN_BRANCH}")
    _git(host, "fetch", "-q", "origin")
    return host


def _context(host: Path, **extra_intent: Any) -> FlowContext:
    return FlowContext(
        target_worktree=str(host),
        plan_branch=PLAN_BRANCH,
        execution_branch=EXEC_BRANCH,
        intent_data={
            "slug": "rule-files",
            "target_branch": "main",
            "scope": [WORKFLOW_PATH, PLANNED_SOURCE],
            **extra_intent,
        },
        token_reduce=False,
    )


def _stub_writes(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(
        touch_set_guard,
        "_append_superseding_execution_row",
        lambda _ctx, _branch, row, _base_ref=None: recorded.append(row) or None,
    )
    return recorded


def test_stage_3_widens_in_place_for_seven_rule_files_and_bounded_companion(
    flow_repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
):
    host = _seed_rule_repo(flow_repos)
    ctx = _context(host)
    refusals = _stub_writes(monkeypatch)
    readmitted: list[list[str]] = []
    monkeypatch.setattr(
        touch_set_widening,
        "readmit_widened_touch_set",
        lambda _c, widened: readmitted.append([e.path for e in widened.entries]) or AdmissionDecision(admitted=True),
    )
    payload: dict[str, Any] = {"execution_branch": EXEC_BRANCH, "status": "success"}
    changed = [WORKFLOW_PATH, PLANNED_SOURCE, *SEVEN_RULE_FILES, SIBLING_COMPANION]

    result = touch_set_violation_result(
        ctx, START_TIME, {"execution_id": "E-1", "test_pass_rate": 1.0}, changed, payload
    )

    assert result is None
    assert refusals == []
    assert payload["touch_set_widened"] is True
    assert payload["execution_branch_preserved"] is True
    assert set(payload["widened_touch_set_paths"]) == {*SEVEN_RULE_FILES, SIBLING_COMPANION}
    assert len(readmitted) == 1
    assert set(readmitted[0]) == {WORKFLOW_PATH, PLANNED_SOURCE, *SEVEN_RULE_FILES, SIBLING_COMPANION}


@pytest.mark.parametrize(
    "bad_file",
    [TEST_NO_WORKFLOW, TEST_NEW_WORKFLOW, UNRELATED_SOURCE],
    ids=["test-without-workflow", "new-workflow-test", "unrelated-source"],
)
def test_non_rule_file_does_not_widen_in_place(
    bad_file: str, flow_repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
):
    host = _seed_rule_repo(flow_repos)
    (host / TEST_NEW_WORKFLOW).write_text("assert 'ci.yml'\n", encoding="utf-8")
    ctx = _context(host)
    refusals = _stub_writes(monkeypatch)
    monkeypatch.setattr(
        touch_set_widening,
        "readmit_widened_touch_set",
        lambda _c, _w: AdmissionDecision(admitted=True),
    )
    payload: dict[str, Any] = {"execution_branch": EXEC_BRANCH, "status": "success"}
    changed = [WORKFLOW_PATH, PLANNED_SOURCE, *SEVEN_RULE_FILES, bad_file]

    result = touch_set_violation_result(
        ctx, START_TIME, {"execution_id": "E-1", "test_pass_rate": 1.0}, changed, payload
    )

    assert result is not None
    assert result.status == StageStatus.FAILED
    assert result.payload["replan_requested"] is True
    assert bad_file in result.payload[TOUCH_SET_VIOLATION]
    assert len(refusals) == 1


def test_workflow_test_text_is_read_from_target_branch_not_execution_branch(
    flow_repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
):
    host = _seed_rule_repo(flow_repos)
    _git(host, "checkout", "-q", "-B", EXEC_BRANCH, PLAN_BRANCH)
    (host / TEST_NO_WORKFLOW).write_text("assert 'ci.yml'\n", encoding="utf-8")
    _git(host, "commit", "-q", "-am", "mention workflow on execution branch only")
    ctx = _context(host)
    _stub_writes(monkeypatch)
    monkeypatch.setattr(
        touch_set_widening,
        "readmit_widened_touch_set",
        lambda _c, _w: AdmissionDecision(admitted=True),
    )
    payload: dict[str, Any] = {"execution_branch": EXEC_BRANCH, "status": "success"}

    result = touch_set_violation_result(
        ctx,
        START_TIME,
        {"execution_id": "E-1", "test_pass_rate": 1.0},
        [WORKFLOW_PATH, PLANNED_SOURCE, TEST_NO_WORKFLOW],
        payload,
    )

    assert result is not None
    assert result.status == StageStatus.FAILED
    assert result.payload[TOUCH_SET_VIOLATION] == [TEST_NO_WORKFLOW]


@pytest.mark.parametrize("list_name", ["out_of_scope", "reserved"])
def test_rule_file_on_excluded_or_reserved_list_is_refused_with_six_or_more_files(
    list_name: str, flow_repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
):
    host = _seed_rule_repo(flow_repos)
    ctx = _context(host, **{list_name: [ENV_DOC]})
    refusals = _stub_writes(monkeypatch)
    payload: dict[str, Any] = {"execution_branch": EXEC_BRANCH, "status": "success"}
    changed = [WORKFLOW_PATH, PLANNED_SOURCE, *SEVEN_RULE_FILES]

    result = touch_set_violation_result(
        ctx, START_TIME, {"execution_id": "E-1", "test_pass_rate": 1.0}, changed, payload
    )

    assert result is not None
    assert result.status == StageStatus.FAILED
    assert result.payload["failure_reason"] == _TOUCH_SET_WIDENING_EXCLUDED
    assert result.payload[_TOUCH_SET_WIDENING_EXCLUDED] == [ENV_DOC]
    assert len(refusals) == 1


@pytest.mark.parametrize("holder", ["pull request #9", "local flow on branch I-2/P-2/_"])
def test_rule_file_held_by_another_flow_or_pr_does_not_widen_with_six_or_more_files(
    holder: str, flow_repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
):
    host = _seed_rule_repo(flow_repos)
    ctx = _context(host)
    refusals = _stub_writes(monkeypatch)
    conflict = AdmissionConflict(holder, (ENV_DOC,))
    monkeypatch.setattr(
        touch_set_widening,
        "readmit_widened_touch_set",
        lambda _c, _w: AdmissionDecision(admitted=False, conflicts=(conflict,)),
    )
    payload: dict[str, Any] = {"execution_branch": EXEC_BRANCH, "status": "success"}
    changed = [WORKFLOW_PATH, PLANNED_SOURCE, *SEVEN_RULE_FILES]

    result = touch_set_violation_result(
        ctx, START_TIME, {"execution_id": "E-1", "test_pass_rate": 1.0}, changed, payload
    )

    assert result is not None
    assert result.status == StageStatus.FAILED
    assert result.payload["replan_requested"] is True
    assert set(result.payload[TOUCH_SET_VIOLATION]) == set(SEVEN_RULE_FILES)
    assert len(refusals) == 1


def test_module_budget_config_change_is_refused_with_six_or_more_files(
    flow_repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
):
    host = _seed_rule_repo(flow_repos)
    ctx = _context(host)
    refusals = _stub_writes(monkeypatch)
    payload: dict[str, Any] = {"execution_branch": EXEC_BRANCH, "status": "success"}
    changed = [WORKFLOW_PATH, PLANNED_SOURCE, *SEVEN_RULE_FILES, MODULE_BUDGET_CONFIG]

    result = touch_set_violation_result(
        ctx, START_TIME, {"execution_id": "E-1", "test_pass_rate": 1.0}, changed, payload
    )

    assert result is not None
    assert result.status == StageStatus.FAILED
    assert result.payload["failure_reason"] == MODULE_BUDGET_CHANGE_REFUSED
    assert result.payload[MODULE_BUDGET_CHANGE_REFUSED] == [MODULE_BUDGET_CONFIG]
    assert len(refusals) == 1
