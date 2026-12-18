from __future__ import annotations

import argparse
from pathlib import Path

import pytest
from sandbox_executor.cli.commands._flow_resume import apply_run_switches
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.admission import AdmissionDecision, check_admission, format_refusal
from sandbox_executor.flow.checkpoint import load_checkpoint, save_checkpoint
from sandbox_executor.flow.stages.children import _child_context

from tests.flow.helpers import OTHER_HEAD, FakeGh, _git, make_plan_branch, no_worktrees
from tests.flow_repo_templates import derived_template, replace_with_copy, template_name

OWN_INTENT_BRANCH = "I-100-own/_"
OWN_PLAN = "I-100-own/P-101-cccccccc-claude-agent-claude-opus-5-5/_"
SLUG = "resume-overlap-admission"
TOUCH_SET = [{"path": "src/app.py"}]
OVERLAP_DIFF = ["src/app.py"]
REPO_NAMES = ("origin.git", "host")


def other_pull_request(diff: list[str]) -> FakeGh:
    return FakeGh([{"number": 7, "headRefName": OTHER_HEAD, "baseRefName": "main"}], {7: diff})


def checkpoint_of(host: Path, *, allow_overlap: bool) -> FlowContext:
    stored = FlowContext(
        target_worktree=str(host),
        intent_data={"slug": SLUG},
        intent_branch=OWN_INTENT_BRANCH,
        plan_branch=OWN_PLAN,
        token_reduce=False,
        allow_overlap=allow_overlap,
    )
    return load_checkpoint(save_checkpoint(stored)).context


def resumed_context(host: Path, *, allow_overlap_passed: bool) -> FlowContext:
    resumed = checkpoint_of(host, allow_overlap=True)
    apply_run_switches(resumed, argparse.Namespace(allow_overlap=allow_overlap_passed))
    return resumed


def decision_after_a_resume_of(host: Path, *, allow_overlap_passed: bool) -> AdmissionDecision:
    return check_admission(
        resumed_context(host, allow_overlap_passed=allow_overlap_passed), other_pull_request(OVERLAP_DIFF), no_worktrees
    )


@pytest.fixture
def own_plan_host(flow_repos, tmp_path, tmp_path_factory, _flow_repos_template) -> Path:
    names = REPO_NAMES

    def scenario(root: Path) -> None:
        host = root / "host"
        make_plan_branch(host, OWN_PLAN, TOUCH_SET)
        _git(host, "push", "-q", "origin", OWN_PLAN)
        _git(host, "push", "-q", "origin", f"main:refs/heads/{OTHER_HEAD}")

    name = template_name("resume-overlap-admission", TOUCH_SET)
    replace_with_copy(derived_template(tmp_path_factory, name, _flow_repos_template, names, scenario), tmp_path, names)
    return flow_repos[0]


def test_a_resume_without_the_flag_is_refused_where_the_stored_override_would_have_admitted(own_plan_host: Path):
    decision = decision_after_a_resume_of(own_plan_host, allow_overlap_passed=False)
    assert not decision.admitted and not decision.overridden
    message = format_refusal(decision)
    assert OTHER_HEAD in message and "src/app.py" in message

    kept = decision_after_a_resume_of(own_plan_host, allow_overlap_passed=True)
    assert kept.admitted and kept.overridden


def test_the_same_resume_with_the_flag_passed_again_is_admitted_as_an_override(own_plan_host: Path):
    decision = decision_after_a_resume_of(own_plan_host, allow_overlap_passed=True)
    assert decision.admitted and decision.overridden


def test_a_decomposed_child_built_from_a_resumed_context_carries_the_resumed_switch_value(own_plan_host: Path):
    dropped = _child_context(resumed_context(own_plan_host, allow_overlap_passed=False), {"slug": "child"})
    assert dropped.allow_overlap is False
    # why: a resumed override the run kept has to reach the child, or the copy could be dropped unnoticed
    kept = _child_context(resumed_context(own_plan_host, allow_overlap_passed=True), {"slug": "child"})
    assert kept.allow_overlap is True
