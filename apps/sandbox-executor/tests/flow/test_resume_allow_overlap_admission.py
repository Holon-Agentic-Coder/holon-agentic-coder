from __future__ import annotations

import argparse
from pathlib import Path

import pytest
from sandbox_executor.cli.commands._flow_resume import apply_run_switches
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.admission import AdmissionDecision, check_admission, format_refusal
from sandbox_executor.flow.checkpoint import load_checkpoint, save_checkpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.run_lock import acquire_flow_run_lock, release_flow_run_lock
from sandbox_executor.flow.stages.children import _child_context

from tests.flow.admission_scenarios import (
    BOTH_QUOTAS_EXHAUSTED,
    OTHER_PULL_REQUEST,
    OWN_PLAN,
    FakeGitHubCli,
    SleepHookClock,
    rate_limited_gh,
)
from tests.flow.helpers import OTHER_HEAD, OTHER_PLAN, FakeGh, _git, make_plan_branch, no_worktrees
from tests.flow.test_admission_order import _saved_stage3_flow
from tests.flow_repo_templates import derived_template, replace_with_copy, template_name

OWN_INTENT_BRANCH = "I-100-own/_"
SLUG = "resume-overlap-admission"
TOUCH_SET = [{"path": "src/app.py"}]
OVERLAP_DIFF = ["src/app.py"]
REPO_NAMES = ("origin.git", "host")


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


def decide_after_a_resume(host: Path, *, allow_overlap_passed: bool) -> AdmissionDecision:
    resumed = resumed_context(host, allow_overlap_passed=allow_overlap_passed)
    overlapping = FakeGh([OTHER_PULL_REQUEST], {7: OVERLAP_DIFF})
    return check_admission(resumed, overlapping, no_worktrees)


@pytest.fixture(autouse=True)
def _release_run_locks():
    yield
    release_flow_run_lock()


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
    decision = decide_after_a_resume(own_plan_host, allow_overlap_passed=False)
    assert not decision.admitted and not decision.overridden
    message = format_refusal(decision)
    assert OTHER_HEAD in message and "src/app.py" in message

    kept = decide_after_a_resume(own_plan_host, allow_overlap_passed=True)
    assert kept.admitted and kept.overridden


def test_the_same_resume_with_the_flag_passed_again_is_admitted_as_an_override(own_plan_host: Path):
    decision = decide_after_a_resume(own_plan_host, allow_overlap_passed=True)
    assert decision.admitted and decision.overridden


def test_a_decomposed_child_built_from_a_resumed_context_carries_the_resumed_switch_value(own_plan_host: Path):
    dropped = _child_context(resumed_context(own_plan_host, allow_overlap_passed=False), {"slug": "child"})
    assert dropped.allow_overlap is False
    # why: a resumed override the run kept has to reach the child, or the copy could be dropped unnoticed
    kept = _child_context(resumed_context(own_plan_host, allow_overlap_passed=True), {"slug": "child"})
    assert kept.allow_overlap is True


def test_a_read_still_refused_after_two_rate_limit_waits_is_admitted_as_a_recorded_override(own_plan_host: Path):
    clock = SleepHookClock()
    never_answering = FakeGitHubCli(clock.now, exhausted_until=dict(BOTH_QUOTAS_EXHAUSTED), quota_never_returns=True)
    resumed = resumed_context(own_plan_host, allow_overlap_passed=True)

    decision = check_admission(resumed, rate_limited_gh(never_answering, clock), no_worktrees)

    assert decision.admitted and decision.overridden
    assert len(clock.slept) == 2 and never_answering.decisions == 3
    assert resumed.admission == {"state": "admitted", "override": True, "override_conflicts": []}
    saved = load_checkpoint(get_default_checkpoint_path(str(own_plan_host), SLUG)).context
    assert saved.admission == resumed.admission


def test_a_waiting_flow_is_admitted_after_a_rival_decided_during_its_wait_and_was_blocked_by_it(
    own_plan_host: Path, tmp_path: Path
):
    rival_worktree = tmp_path / "rival"
    make_plan_branch(own_plan_host, OTHER_PLAN, [{"path": "src/"}])
    _git(own_plan_host, "push", "-q", "origin", OTHER_PLAN)
    _git(own_plan_host, "worktree", "add", "-q", "--detach", str(rival_worktree), "main")
    waiting = _saved_stage3_flow(own_plan_host, OWN_PLAN, "waiting")
    rival = _saved_stage3_flow(rival_worktree, OTHER_PLAN, "rival")
    for flow in (waiting, rival):
        assert acquire_flow_run_lock(flow.target_worktree, flow.flow_slug, f"live-{flow.flow_slug}") is not None
    clock = SleepHookClock()
    cli = FakeGitHubCli(clock.now, exhausted_until=dict(BOTH_QUOTAS_EXHAUSTED))
    rival_decisions: list[AdmissionDecision] = []
    clock.during_sleep.append(lambda: rival_decisions.append(check_admission(rival, FakeGh([], {}))))

    decision = check_admission(waiting, rate_limited_gh(cli, clock))

    (rival_decision,) = rival_decisions
    assert not rival_decision.admitted
    assert [entry.plan_branch for entry in rival_decision.blocked_by] == [OWN_PLAN]
    assert decision.admitted and not decision.overridden
    assert waiting.admission == {"state": "admitted"}
