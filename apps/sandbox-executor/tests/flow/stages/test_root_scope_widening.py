from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.admission_decision import AdmissionDecision
from sandbox_executor.flow.stages import touch_set_widening
from sandbox_executor.flow.stages.root_scope_widening import (
    BUDGET_CONFIG_CHANGE,
    EXECUTION_NOT_PASSING,
    FILES_OUTSIDE_ROOT_SCOPE,
    NO_ROOT_SCOPE,
    decide_root_scope_admission,
)
from sandbox_executor.module_budget_guard import MODULE_BUDGET_CONFIG
from sandbox_executor.touch_set import TouchSet, TouchSetEntry

DECLARED_FILE = "apps/a.py"
EXPANDED_FILE = "tests/test_a.py"
OUTSIDE_ROOT_SCOPE = "apps/outside.py"
ROOT_SCOPE = [DECLARED_FILE, EXPANDED_FILE]
EXEC_BRANCH = "I-1-root/P-1-a-b/E-1-a-b/_"
PLAN_BRANCH = "I-1-root/P-1-a-b/_"
PASSING_SOURCE = {"execution_branch": EXEC_BRANCH, "test_pass_rate": 1.0}
DECLARED = TouchSet((TouchSetEntry(DECLARED_FILE),))


def test_files_inside_the_root_scope_of_a_passing_execution_are_admitted():
    decision = decide_root_scope_admission(ROOT_SCOPE, [DECLARED_FILE, EXPANDED_FILE], True)

    assert decision.admitted is True
    assert decision.refusal is None


def test_files_outside_the_root_scope_are_refused():
    decision = decide_root_scope_admission(ROOT_SCOPE, [OUTSIDE_ROOT_SCOPE], True)

    assert decision.admitted is False
    assert decision.refusal == FILES_OUTSIDE_ROOT_SCOPE


@pytest.mark.parametrize("root_scope", [None, "apps/a.py", [], [{"path": 7}]])
def test_a_missing_or_malformed_root_scope_is_refused(root_scope: Any):
    decision = decide_root_scope_admission(root_scope, [DECLARED_FILE], True)

    assert decision.refusal == NO_ROOT_SCOPE


def test_a_non_passing_execution_is_refused():
    decision = decide_root_scope_admission(ROOT_SCOPE, [DECLARED_FILE], False)

    assert decision.refusal == EXECUTION_NOT_PASSING


def test_budget_config_changes_are_refused():
    decision = decide_root_scope_admission([MODULE_BUDGET_CONFIG, DECLARED_FILE], [MODULE_BUDGET_CONFIG], True)

    assert decision.refusal == BUDGET_CONFIG_CHANGE


def _context(root_scope: Any, tmp_path: Path) -> FlowContext:
    intent_data: dict[str, Any] = {"slug": "root-scope", "scope": [DECLARED_FILE]}
    if root_scope is not None:
        intent_data["root_scope"] = root_scope
    return FlowContext(
        token_reduce=False,
        target_worktree=str(tmp_path / "no-git-here"),
        intent_data=intent_data,
        plan_branch=PLAN_BRANCH,
        execution_branch=EXEC_BRANCH,
    )


def _stub_readmit(monkeypatch: pytest.MonkeyPatch, decision: AdmissionDecision) -> list[TouchSet]:
    readmitted: list[TouchSet] = []

    def fake_readmit(_ctx: FlowContext, widened: TouchSet) -> AdmissionDecision:
        readmitted.append(widened)
        return decision

    monkeypatch.setattr(touch_set_widening, "readmit_widened_touch_set", fake_readmit)
    return readmitted


def test_the_root_scope_path_admits_and_preserves_a_passing_execution(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    ctx = _context(ROOT_SCOPE, tmp_path)
    readmitted = _stub_readmit(monkeypatch, AdmissionDecision(admitted=True))

    preserved, widened, decision = touch_set_widening.try_preserve_passing_widening(
        ctx, DECLARED, [EXPANDED_FILE], PASSING_SOURCE
    )

    assert preserved is True
    assert widened is not None and [entry.path for entry in widened.entries] == [DECLARED_FILE, EXPANDED_FILE]
    assert decision is not None and decision.admitted
    assert [entry.path for entry in readmitted[0].entries] == [DECLARED_FILE, EXPANDED_FILE]
    assert [entry["path"] for entry in ctx.intent_data["scope_expansion"]] == [EXPANDED_FILE]
    assert any("widened touch set by 1 file(s)" in line and "re-admitted" in line for line in ctx.logs)


def test_files_outside_the_root_scope_are_refused_and_logged(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    ctx = _context(ROOT_SCOPE, tmp_path)
    monkeypatch.setattr(
        touch_set_widening,
        "readmit_widened_touch_set",
        lambda *_args: pytest.fail("admission must not run for files outside the root scope"),
    )

    preserved, widened, decision = touch_set_widening.try_preserve_passing_widening(
        ctx, DECLARED, [OUTSIDE_ROOT_SCOPE], PASSING_SOURCE
    )

    assert (preserved, widened, decision) == (False, None, None)
    assert any(FILES_OUTSIDE_ROOT_SCOPE in line and "falling back to Stage 2 re-plan" in line for line in ctx.logs)


def test_a_failed_admission_is_refused_and_logged(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    ctx = _context(ROOT_SCOPE, tmp_path)
    _stub_readmit(monkeypatch, AdmissionDecision(admitted=False, reason="another flow holds the files"))

    preserved, widened, decision = touch_set_widening.try_preserve_passing_widening(
        ctx, DECLARED, [EXPANDED_FILE], PASSING_SOURCE
    )

    assert preserved is False
    assert widened is not None
    assert decision is not None and not decision.admitted
    assert any("admission refused" in line and "another flow holds the files" in line for line in ctx.logs)
    assert "scope_expansion" not in ctx.intent_data


@pytest.mark.parametrize("pass_rate", [0.5, None], ids=["partial-pass", "unmeasured"])
def test_a_non_passing_execution_never_reaches_the_root_scope_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, pass_rate: float | None
) -> None:
    ctx = _context(ROOT_SCOPE, tmp_path)
    monkeypatch.setattr(
        touch_set_widening,
        "readmit_widened_touch_set",
        lambda *_args: pytest.fail("admission must not run for a non-passing execution"),
    )

    preserved, widened, decision = touch_set_widening.try_preserve_passing_widening(
        ctx, DECLARED, [EXPANDED_FILE], {**PASSING_SOURCE, "test_pass_rate": pass_rate}
    )

    assert (preserved, widened, decision) == (False, None, None)
    assert not any("widened touch set refusal" in line for line in ctx.logs)


def test_without_a_root_scope_the_widening_behaviour_is_unchanged(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    ctx = _context(None, tmp_path)
    monkeypatch.setattr(
        touch_set_widening,
        "readmit_widened_touch_set",
        lambda *_args: pytest.fail("admission must not run without a root scope"),
    )

    preserved, widened, decision = touch_set_widening.try_preserve_passing_widening(
        ctx, DECLARED, [EXPANDED_FILE], PASSING_SOURCE
    )

    assert (preserved, widened, decision) == (False, None, None)
    assert not any("widened touch set refusal" in line for line in ctx.logs)
