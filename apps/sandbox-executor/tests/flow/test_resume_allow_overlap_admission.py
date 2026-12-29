from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path

import pytest
from sandbox_executor.cli.commands._flow_resume import apply_run_switches
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.admission import AdmissionDecision, check_admission, format_refusal
from sandbox_executor.flow.checkpoint import load_checkpoint, save_checkpoint
from sandbox_executor.flow.checkpoint_discovery import get_default_checkpoint_path
from sandbox_executor.flow.github.merge import GhRunner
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
from tests.flow.test_admission_order import MERGED, MERGING_HEAD, OPEN, _saved_stage3_flow
from tests.flow_repo_templates import derived_template, replace_with_copy, template_name

OWN_INTENT_BRANCH = "I-100-own/_"
SLUG = "resume-overlap-admission"
TOUCH_SET = [{"path": "src/app.py"}]
OVERLAP_DIFF = ["src/app.py"]
REPO_NAMES = ("origin.git", "host")
THIRD_PLAN = "I-400-fourth/P-401-aaaaaaaa-claude-agent-claude-opus-5-5/_"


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


@dataclass(frozen=True)
class WaitingFlowAndRival:
    waiting: FlowContext
    rival: FlowContext


def blocked_by_a_pull_request_merged_since(context: FlowContext) -> None:
    assert not check_admission(context, OPEN).admitted
    assert [entry["number"] for entry in context.admission["blocked_by"]] == [7]


@pytest.fixture
def waiting_flow_and_rival(own_plan_host: Path, tmp_path: Path, blocked_before: str | None) -> WaitingFlowAndRival:
    make_plan_branch(own_plan_host, OTHER_PLAN, [{"path": "src/"}])
    _git(own_plan_host, "push", "-q", "origin", OTHER_PLAN, f"main:refs/heads/{MERGING_HEAD}")
    rival_worktree = tmp_path / "rival"
    _git(own_plan_host, "worktree", "add", "-q", "--detach", str(rival_worktree), "main")
    places = {"waiting": (own_plan_host, OWN_PLAN), "rival": (rival_worktree, OTHER_PLAN)}
    flows: dict[str, FlowContext] = {}
    # why: a flow saved without a record is in flight, so the flow blocked by the pull request alone is saved first
    for slug in sorted(places, key=lambda slug: slug != blocked_before):
        flows[slug] = _saved_stage3_flow(*places[slug], slug)
        if slug == blocked_before:
            blocked_by_a_pull_request_merged_since(flows[slug])
    for slug, flow in flows.items():
        assert acquire_flow_run_lock(flow.target_worktree, slug, f"live-{slug}") is not None
    return WaitingFlowAndRival(**flows)


def rate_limited_until_the_reset() -> tuple[SleepHookClock, GhRunner]:
    clock = SleepHookClock()
    cli = FakeGitHubCli(clock.now, exhausted_until=dict(BOTH_QUOTAS_EXHAUSTED))
    return clock, rate_limited_gh(cli, clock)


@pytest.mark.parametrize("rival_waits_too", [False, True], ids=["rival-decides-at-once", "rival-waits-too"])
@pytest.mark.parametrize("blocked_before", [None, "rival", "waiting"])
def test_a_waiting_flow_is_admitted_and_a_rival_that_decided_during_its_wait_is_blocked_by_it(
    waiting_flow_and_rival: WaitingFlowAndRival, rival_waits_too: bool
):
    waiting, rival = waiting_flow_and_rival.waiting, waiting_flow_and_rival.rival
    clock, gh = rate_limited_until_the_reset()
    rival_clock, rate_limited_rival_gh = rate_limited_until_the_reset()
    rival_gh = rate_limited_rival_gh if rival_waits_too else MERGED
    rival_decisions: list[AdmissionDecision] = []
    clock.during_sleep.append(lambda: rival_decisions.append(check_admission(rival, rival_gh)))

    decision = check_admission(waiting, gh)

    (rival_decision,) = rival_decisions
    assert len(clock.slept) == 1 and len(rival_clock.slept) == int(rival_waits_too)
    assert not rival_decision.admitted
    assert [entry.plan_branch for entry in rival_decision.blocked_by] == [OWN_PLAN]
    assert decision.admitted and not decision.overridden
    assert waiting.admission is not None and waiting.admission["state"] == "admitted"
    assert not check_admission(rival, MERGED).admitted


@pytest.mark.parametrize("blocked_before", ["rival"])
def test_a_flow_still_defers_after_its_wait_to_an_older_waiter_it_did_not_refuse(
    waiting_flow_and_rival: WaitingFlowAndRival,
):
    waiting, rival = waiting_flow_and_rival.waiting, waiting_flow_and_rival.rival
    clock, gh = rate_limited_until_the_reset()

    decision = check_admission(waiting, gh)

    assert len(clock.slept) == 1
    assert not decision.admitted and [entry.plan_branch for entry in decision.blocked_by] == [OTHER_PLAN]
    assert check_admission(rival, MERGED).admitted


def test_a_waiting_flow_is_admitted_when_the_rival_it_refused_is_all_that_blocks_an_older_waiter(
    own_plan_host: Path, tmp_path: Path
):
    make_plan_branch(own_plan_host, OTHER_PLAN, [{"path": "src/"}])
    make_plan_branch(own_plan_host, THIRD_PLAN, TOUCH_SET)
    _git(own_plan_host, "push", "-q", "origin", OTHER_PLAN, THIRD_PLAN)

    def live_flow(worktree: Path, plan_branch: str, slug: str) -> FlowContext:
        if worktree != own_plan_host:
            _git(own_plan_host, "worktree", "add", "-q", "--detach", str(worktree), "main")
        assert acquire_flow_run_lock(str(worktree), slug, f"live-{slug}") is not None
        return _saved_stage3_flow(worktree, plan_branch, slug)

    rival = live_flow(tmp_path / "rival", OTHER_PLAN, "rival")
    third = live_flow(tmp_path / "third", THIRD_PLAN, "third")
    assert [entry.plan_branch for entry in check_admission(third, MERGED).blocked_by] == [OTHER_PLAN]
    waiting = live_flow(own_plan_host, OWN_PLAN, "waiting")
    clock, gh = rate_limited_until_the_reset()
    rival_decisions: list[AdmissionDecision] = []
    clock.during_sleep.append(lambda: rival_decisions.append(check_admission(rival, MERGED)))

    decision = check_admission(waiting, gh)

    assert len(clock.slept) == 1
    assert [[entry.plan_branch for entry in refused.blocked_by] for refused in rival_decisions] == [[OWN_PLAN]]
    assert decision.admitted and not decision.overridden
    assert not check_admission(third, MERGED).admitted and not check_admission(rival, MERGED).admitted
