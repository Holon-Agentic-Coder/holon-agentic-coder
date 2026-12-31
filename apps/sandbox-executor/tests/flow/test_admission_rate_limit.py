from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.budgets import StageTimer
from sandbox_executor.flow import FlowContext, admission
from sandbox_executor.flow.admission import AdmissionDecision, check_admission, format_refusal
from sandbox_executor.flow.admission_lock import admission_lock
from sandbox_executor.flow.admission_rate_limit import MAX_RATE_LIMIT_WAITS_PER_ADMISSION, RATE_LIMIT_REFUSAL_KIND
from sandbox_executor.flow.checkpoint import save_admission
from sandbox_executor.flow.run_lock import acquire_flow_run_lock, release_flow_run_lock
from sandbox_executor.github_rate_limit_scope import deferred_refusals_of_scope
from sandbox_executor.github_rate_limit_wait import (
    PRIMARY_QUOTA_WINDOW_SECONDS,
    rate_limit_wait_bound,
    watcher_wait_scope,
)

from tests.flow.admission_scenarios import (
    BOTH_QUOTAS_EXHAUSTED,
    OPEN_PULL_REQUESTS_READ,
    OWN_PLAN,
    PULL_REQUEST_MERGED,
    FakeGitHubCli,
    RemotePullRequest,
    SleepHookClock,
    admission_lock_can_be_taken,
    own_context,
    rate_limited_gh,
    run_stage_admission,
)
from tests.flow.helpers import OTHER_HEAD, OTHER_PLAN, _git, make_plan_branch, no_worktrees
from tests.flow.test_admission import _default_checkpoint_admission, _flow_at_stage_3
from tests.flow.test_admission_order import _saved_stage3_flow
from tests.flow.test_admission_remote_in_flight import local_flow_at_execute, publish
from tests.test_github_rate_limit_wait import EXPECTED_WAIT_SECONDS

OVERLAPPING_PULL_REQUEST = RemotePullRequest(7, OTHER_HEAD, ("src/app.py",))
WAIT_BOUND_BELOW_THE_RESET = 60.0
BLOCKED_AT = "2026-11-20T01:00:00.000Z"
ADMITTED_AT = "2026-11-20T01:30:00.000Z"
SECONDS_FROM_BLOCKED_TO_ADMITTED = 1800.0
BARRIER_TIMEOUT_SECONDS = 30


@pytest.fixture(autouse=True)
def _release_run_locks():
    yield
    release_flow_run_lock()


@pytest.fixture
def own_plan(flow_repos) -> Path:
    host, _origin = flow_repos
    make_plan_branch(host, OWN_PLAN, [{"path": "src/app.py"}])
    _git(host, "push", "-q", "origin", OWN_PLAN, f"main:refs/heads/{OTHER_HEAD}")
    return host


@pytest.fixture
def clock_and_cli() -> tuple[SleepHookClock, FakeGitHubCli]:
    clock = SleepHookClock()
    return clock, FakeGitHubCli(clock.now, exhausted_until=dict(BOTH_QUOTAS_EXHAUSTED))


@pytest.fixture
def lock_could_be_taken_at_each_save(own_plan: Path, monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    probes: list[bool] = []

    def save_probing_the_lock(context: FlowContext, record: dict[str, Any] | None) -> str | None:
        probes.append(admission_lock_can_be_taken(own_plan))
        return save_admission(context, record)

    monkeypatch.setattr(admission, "save_admission", save_probing_the_lock)
    return probes


def _stopped_watcher() -> contextlib.AbstractContextManager[None]:
    stop_event = threading.Event()
    stop_event.set()
    return watcher_wait_scope(stop_event)


@dataclass(frozen=True)
class NoWaitCase:
    surrounding_scope: Callable[[], contextlib.AbstractContextManager[None]]
    why_no_wait_is_made: str
    reset_headers_hidden: bool = False
    quota_headers_show_quota_left: bool = False


@dataclass(frozen=True)
class RefusedRead:
    read: list[str]
    pull_request: RemotePullRequest
    admitted_after_the_wait: bool


def test_the_wait_runs_with_the_lock_released_and_the_flow_is_then_admitted(own_plan, clock_and_cli):
    clock, cli = clock_and_cli
    lock_could_be_taken: list[bool] = []
    clock.during_sleep.append(lambda: lock_could_be_taken.append(admission_lock_can_be_taken(own_plan)))
    context = own_context(target_worktree=str(own_plan))

    decision = check_admission(context, rate_limited_gh(cli, clock), no_worktrees)

    assert decision.admitted and not decision.overridden
    assert lock_could_be_taken == [True]
    assert clock.slept == [EXPECTED_WAIT_SECONDS]
    assert _default_checkpoint_admission(own_plan) == {"state": "admitted"}
    assert any("the admission lock is released for a wait of 602 s" in line for line in context.logs)


def test_the_decision_after_a_wait_is_made_again_from_fresh_reads(own_plan, clock_and_cli):
    clock, cli = clock_and_cli
    recorded_when_the_sleep_starts: list[dict | None] = []
    clock.during_sleep.append(lambda: recorded_when_the_sleep_starts.append(_default_checkpoint_admission(own_plan)))
    clock.during_sleep.append(lambda: cli.pull_requests.append(OVERLAPPING_PULL_REQUEST))

    decision = check_admission(own_context(target_worktree=str(own_plan)), rate_limited_gh(cli, clock), no_worktrees)

    assert not decision.admitted and decision.refusal_kind is None
    assert [(entry.number, entry.files) for entry in decision.blocked_by] == [(7, ("src/app.py",))]
    assert recorded_when_the_sleep_starts == [None]
    recorded = _default_checkpoint_admission(own_plan)
    assert recorded is not None and recorded["state"] == "blocked"
    assert [entry["number"] for entry in recorded["blocked_by"]] == [7]


def test_an_admission_waits_at_most_twice_and_then_refuses_as_retryable(own_plan, clock_and_cli, monkeypatch):
    clock, cli = clock_and_cli
    cli.quota_never_returns = True

    _context, result = run_stage_admission(monkeypatch, own_plan, rate_limited_gh(cli, clock))

    assert len(clock.slept) == MAX_RATE_LIMIT_WAITS_PER_ADMISSION == 2
    assert cli.decisions == 3
    assert result is not None
    assert result.payload["admission_refusal_kind"] == RATE_LIMIT_REFUSAL_KIND
    assert result.payload["retryable"] is True
    assert _default_checkpoint_admission(own_plan) is None
    message = str(result.error)
    assert "retryable" in message and "2 rate-limit waits were already made" in message
    assert "lock holder" not in message and "--allow-overlap" in message


def test_the_refusal_message_of_a_rate_limit_names_no_lock_holder(own_plan, clock_and_cli):
    clock, cli = clock_and_cli
    cli.quota_never_returns = True

    decision = check_admission(own_context(target_worktree=str(own_plan)), rate_limited_gh(cli, clock), no_worktrees)

    message = format_refusal(decision)
    assert not decision.admitted and not decision.overridden
    assert message.startswith(f"Stage 3 refused (retryable {RATE_LIMIT_REFUSAL_KIND}): ")
    assert "lock holder" not in message and "API rate limit" in message


@pytest.mark.parametrize(
    "no_wait",
    [
        NoWaitCase(contextlib.nullcontext, "no reset time could be read from GitHub", reset_headers_hidden=True),
        NoWaitCase(lambda: rate_limit_wait_bound(lambda: WAIT_BOUND_BELOW_THE_RESET), "beyond the wait bound of 60 s"),
        NoWaitCase(_stopped_watcher, "the rate-limit wait was stopped"),
        NoWaitCase(contextlib.nullcontext, "no quota is exhausted", quota_headers_show_quota_left=True),
    ],
    ids=["unreadable-reset", "reset-beyond-the-wait-bound", "stopped-wait", "refused-with-quota-left"],
)
def test_a_refused_read_no_wait_can_answer_is_a_retryable_refusal_without_a_sleep(
    no_wait: NoWaitCase, own_plan, clock_and_cli
):
    clock, cli = clock_and_cli
    cli.reset_headers_hidden = no_wait.reset_headers_hidden
    cli.quota_headers_show_quota_left = no_wait.quota_headers_show_quota_left

    with no_wait.surrounding_scope():
        decision = check_admission(
            own_context(target_worktree=str(own_plan)), rate_limited_gh(cli, clock), no_worktrees
        )

    assert clock.slept == []
    assert not decision.admitted and not decision.overridden
    assert decision.refusal_kind == RATE_LIMIT_REFUSAL_KIND and decision.to_payload()["retryable"] is True
    assert no_wait.why_no_wait_is_made in str(decision.reason)
    assert _default_checkpoint_admission(own_plan) is None
    assert admission_lock_can_be_taken(own_plan)


def test_a_stopped_wait_under_allow_overlap_is_an_override_recorded_under_the_hold_of_a_second_decision(
    own_plan, clock_and_cli, lock_could_be_taken_at_each_save
):
    clock, cli = clock_and_cli
    context = own_context(target_worktree=str(own_plan), allow_overlap=True)

    with _stopped_watcher():
        decision = check_admission(context, rate_limited_gh(cli, clock), no_worktrees)

    assert decision.admitted and decision.overridden
    assert clock.slept == [] and cli.decisions == 2
    assert lock_could_be_taken_at_each_save == [False]
    recorded = {"state": "admitted", "override": True, "override_conflicts": []}
    assert _default_checkpoint_admission(own_plan) == recorded


def test_a_wait_outside_the_lock_is_credited_to_the_stage_timer(own_plan, clock_and_cli):
    clock, cli = clock_and_cli
    stage_timer = StageTimer("execute", 7200.0, clock=clock.now)

    with rate_limit_wait_bound(lambda: PRIMARY_QUOTA_WINDOW_SECONDS, credit_timer=stage_timer):
        decision = check_admission(
            own_context(target_worktree=str(own_plan)), rate_limited_gh(cli, clock), no_worktrees
        )

    assert decision.admitted
    assert clock.slept == [EXPECTED_WAIT_SECONDS]
    assert stage_timer.rate_limit_wait_seconds == EXPECTED_WAIT_SECONDS
    assert stage_timer.elapsed() == 0.0


def test_the_lock_alone_defers_the_wait_and_the_same_call_after_the_hold_sleeps(own_plan, clock_and_cli):
    clock, cli = clock_and_cli
    gh = rate_limited_gh(cli, clock)

    with admission_lock(str(own_plan)):
        refused_under_the_hold = gh(OPEN_PULL_REQUESTS_READ, str(own_plan))
        deferred = deferred_refusals_of_scope()
        waits_left_to_the_holder = [entry.seconds for entry in deferred.entries] if deferred is not None else None
        slept_under_the_hold = list(clock.slept)
    answered_after_the_hold = gh(OPEN_PULL_REQUESTS_READ, str(own_plan))

    assert refused_under_the_hold.returncode != 0
    assert slept_under_the_hold == []
    assert waits_left_to_the_holder == [EXPECTED_WAIT_SECONDS]
    assert answered_after_the_hold.returncode == 0
    assert clock.slept == [EXPECTED_WAIT_SECONDS]
    assert deferred_refusals_of_scope() is None


def test_a_decision_is_recorded_under_the_hold_that_made_it_and_a_wait_records_nothing(
    own_plan, clock_and_cli, lock_could_be_taken_at_each_save
):
    clock, cli = clock_and_cli
    saves_when_the_sleep_starts: list[int] = []
    clock.during_sleep.append(lambda: saves_when_the_sleep_starts.append(len(lock_could_be_taken_at_each_save)))

    decision = check_admission(own_context(target_worktree=str(own_plan)), rate_limited_gh(cli, clock), no_worktrees)

    assert decision.admitted
    assert saves_when_the_sleep_starts == [0]
    assert lock_could_be_taken_at_each_save == [False]
    assert _default_checkpoint_admission(own_plan) == {"state": "admitted"}


def test_a_blocked_flow_that_waits_for_a_rate_limit_has_one_overlap_wait_from_its_first_refusal(own_plan, monkeypatch):
    clock = SleepHookClock()
    monkeypatch.setattr(admission, "utc_now_z", lambda: ADMITTED_AT if clock.slept else BLOCKED_AT)
    cli = FakeGitHubCli(clock.now, [OVERLAPPING_PULL_REQUEST])
    gh = rate_limited_gh(cli, clock)
    context = own_context(target_worktree=str(own_plan))
    assert not check_admission(context, gh, no_worktrees).admitted
    cli.pull_requests.clear()
    cli.exhausted_until.update(BOTH_QUOTAS_EXHAUSTED)
    recorded_during_the_wait: list[dict | None] = []
    clock.during_sleep.append(lambda: recorded_during_the_wait.append(_default_checkpoint_admission(own_plan)))

    decision = check_admission(context, gh, no_worktrees)

    assert decision.admitted and clock.slept == [EXPECTED_WAIT_SECONDS]
    (waiting,) = recorded_during_the_wait
    assert waiting is not None and (waiting["state"], waiting["blocked_since"]) == ("blocked", BLOCKED_AT)
    waited = {"waited_since": BLOCKED_AT, "waited_until": ADMITTED_AT}
    assert _default_checkpoint_admission(own_plan) == {"state": "admitted", **waited}
    assert context.step_timings["overlap_wait"] == {
        "wall_seconds": SECONDS_FROM_BLOCKED_TO_ADMITTED,
        "stage": "execute",
        "metadata": {"start_time": BLOCKED_AT, "end_time": ADMITTED_AT},
    }
    assert len([line for line in context.logs if "overlap wait ended" in line]) == 1


@pytest.mark.parametrize(
    "refused",
    [
        RefusedRead(OPEN_PULL_REQUESTS_READ, OVERLAPPING_PULL_REQUEST, admitted_after_the_wait=False),
        RefusedRead(["pr", "diff"], OVERLAPPING_PULL_REQUEST, admitted_after_the_wait=False),
        RefusedRead(
            ["pr", "list", "--state", "all"],
            replace(OVERLAPPING_PULL_REQUEST, state=PULL_REQUEST_MERGED),
            admitted_after_the_wait=True,
        ),
    ],
    ids=["open-pull-requests", "changed-files", "pull-request-of-a-branch"],
)
def test_whichever_read_is_refused_the_sleep_runs_with_the_lock_free(refused: RefusedRead, own_plan, tmp_path):
    clock = SleepHookClock()
    other_worktree = local_flow_at_execute(own_plan, tmp_path, execution_branch=OTHER_HEAD)
    publish(own_plan, OTHER_PLAN, OTHER_HEAD)
    assert acquire_flow_run_lock(str(other_worktree), "other", "live-other") is not None
    cli = FakeGitHubCli(clock.now, [refused.pull_request], quotas_run_out_at_read=refused.read)
    lock_could_be_taken: list[bool] = []
    clock.during_sleep.append(lambda: lock_could_be_taken.append(admission_lock_can_be_taken(own_plan)))

    decision = check_admission(own_context(target_worktree=str(own_plan)), rate_limited_gh(cli, clock))

    assert clock.slept == [EXPECTED_WAIT_SECONDS] and lock_could_be_taken == [True]
    assert sum(1 for args in cli.calls if args[: len(refused.read)] == refused.read) == 2
    assert len(cli.rest_reads) == 1
    assert decision.admitted is refused.admitted_after_the_wait and decision.refusal_kind is None
    assert cli.decisions == 2


@pytest.mark.parametrize("flow_at_stage_3", [_flow_at_stage_3, _saved_stage3_flow], ids=["unsaved", "saved"])
def test_two_flows_that_waited_for_the_same_reset_are_never_both_admitted(flow_at_stage_3, flow_repos, tmp_path):
    host, _origin = flow_repos
    worktrees = {OWN_PLAN: host, OTHER_PLAN: tmp_path / "second"}
    for plan_branch in worktrees:
        make_plan_branch(host, plan_branch, [{"path": "src/app.py"}])
    _git(host, "push", "-q", "origin", *worktrees)
    _git(host, "worktree", "add", "-q", "--detach", str(worktrees[OTHER_PLAN]), "main")
    clocks = {plan_branch: SleepHookClock() for plan_branch in worktrees}
    cli = FakeGitHubCli(
        lambda: max(clock.now() for clock in clocks.values()), exhausted_until=dict(BOTH_QUOTAS_EXHAUSTED)
    )
    both_flows_sleep = threading.Barrier(len(worktrees), timeout=BARRIER_TIMEOUT_SECONDS)
    decisions: dict[str, AdmissionDecision] = {}

    def admit(context: FlowContext, clock: SleepHookClock) -> None:
        clock.during_sleep.append(both_flows_sleep.wait)
        decisions[str(context.plan_branch)] = check_admission(context, rate_limited_gh(cli, clock))

    threads = []
    for number, (plan_branch, worktree) in enumerate(worktrees.items()):
        assert acquire_flow_run_lock(str(worktree), f"flow-{number}", f"live-{number}") is not None
        context = flow_at_stage_3(worktree, plan_branch, f"flow-{number}")
        threads.append(threading.Thread(target=admit, args=(context, clocks[plan_branch])))
        threads[-1].start()
    for thread in threads:
        thread.join(timeout=2 * BARRIER_TIMEOUT_SECONDS)

    assert not any(thread.is_alive() for thread in threads), "an admission check hung"
    assert [clock.slept for clock in clocks.values()] == [[EXPECTED_WAIT_SECONDS], [EXPECTED_WAIT_SECONDS]]
    (admitted_plan,) = [plan_branch for plan_branch, decision in decisions.items() if decision.admitted]
    (refused_plan,) = [plan_branch for plan_branch in worktrees if plan_branch != admitted_plan]
    assert [entry.plan_branch for entry in decisions[refused_plan].blocked_by] == [admitted_plan]
