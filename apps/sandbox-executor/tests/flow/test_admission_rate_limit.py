from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from sandbox_executor.budgets import StageTimer
from sandbox_executor.flow.admission import check_admission, format_refusal
from sandbox_executor.flow.admission_lock import admission_lock
from sandbox_executor.flow.admission_rate_limit import MAX_RATE_LIMIT_WAITS_PER_ADMISSION, RATE_LIMIT_REFUSAL_KIND
from sandbox_executor.flow.run_lock import release_flow_run_lock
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
    FakeGitHubCli,
    RemotePullRequest,
    SleepHookClock,
    admission_lock_can_be_taken,
    own_context,
    rate_limited_gh,
    run_stage_admission,
)
from tests.flow.helpers import OTHER_HEAD, _git, make_plan_branch, no_worktrees
from tests.flow.test_admission import _default_checkpoint_admission
from tests.test_github_rate_limit_wait import EXPECTED_WAIT_SECONDS

OVERLAPPING_PULL_REQUEST = RemotePullRequest(7, OTHER_HEAD, ("src/app.py",))
WAIT_BOUND_BELOW_THE_RESET = 60.0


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
def clock() -> SleepHookClock:
    return SleepHookClock()


@pytest.fixture
def exhausted_cli(clock: SleepHookClock) -> FakeGitHubCli:
    return FakeGitHubCli(clock.now, exhausted_until=dict(BOTH_QUOTAS_EXHAUSTED))


def _stopped_watcher() -> contextlib.AbstractContextManager[None]:
    stop_event = threading.Event()
    stop_event.set()
    return watcher_wait_scope(stop_event)


@dataclass(frozen=True)
class NoWaitCase:
    surrounding_scope: Callable[[], contextlib.AbstractContextManager[None]]
    why_no_wait_is_made: str
    reset_headers_hidden: bool = False


def test_the_wait_runs_with_the_lock_released_and_the_flow_is_then_admitted(own_plan, clock, exhausted_cli):
    lock_could_be_taken: list[bool] = []
    clock.during_sleep.append(lambda: lock_could_be_taken.append(admission_lock_can_be_taken(own_plan)))
    context = own_context(target_worktree=str(own_plan))

    decision = check_admission(context, rate_limited_gh(exhausted_cli, clock), no_worktrees)

    assert decision.admitted and not decision.overridden
    assert lock_could_be_taken == [True]
    assert clock.slept == [EXPECTED_WAIT_SECONDS]
    assert _default_checkpoint_admission(own_plan) == {"state": "admitted"}
    assert any("the admission lock is released for a wait of 602 s" in line for line in context.logs)


def test_the_decision_after_a_wait_is_made_again_from_fresh_reads(own_plan, clock, exhausted_cli):
    recorded_when_the_sleep_starts: list[dict | None] = []
    clock.during_sleep.append(lambda: recorded_when_the_sleep_starts.append(_default_checkpoint_admission(own_plan)))
    clock.during_sleep.append(lambda: exhausted_cli.pull_requests.append(OVERLAPPING_PULL_REQUEST))

    decision = check_admission(
        own_context(target_worktree=str(own_plan)), rate_limited_gh(exhausted_cli, clock), no_worktrees
    )

    assert not decision.admitted and decision.refusal_kind is None
    assert [(entry.number, entry.files) for entry in decision.blocked_by] == [(7, ("src/app.py",))]
    assert recorded_when_the_sleep_starts == [None]
    recorded = _default_checkpoint_admission(own_plan)
    assert recorded is not None and recorded["state"] == "blocked"
    assert [entry["number"] for entry in recorded["blocked_by"]] == [7]


def test_an_admission_waits_at_most_twice_and_then_refuses_as_retryable(own_plan, clock, exhausted_cli, monkeypatch):
    exhausted_cli.quota_never_returns = True

    _context, result = run_stage_admission(monkeypatch, own_plan, rate_limited_gh(exhausted_cli, clock))

    assert len(clock.slept) == MAX_RATE_LIMIT_WAITS_PER_ADMISSION == 2
    assert exhausted_cli.decisions == 3
    assert result is not None
    assert result.payload["admission_refusal_kind"] == RATE_LIMIT_REFUSAL_KIND
    assert result.payload["retryable"] is True
    assert _default_checkpoint_admission(own_plan) is None
    message = str(result.error)
    assert "retryable" in message and "2 rate-limit waits were already made" in message
    assert "lock holder" not in message and "--allow-overlap" in message


def test_the_refusal_message_of_a_rate_limit_names_no_lock_holder(own_plan, clock, exhausted_cli):
    exhausted_cli.quota_never_returns = True

    decision = check_admission(
        own_context(target_worktree=str(own_plan)), rate_limited_gh(exhausted_cli, clock), no_worktrees
    )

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
    ],
    ids=["unreadable-reset", "reset-beyond-the-wait-bound", "stopped-wait"],
)
def test_a_refused_read_no_wait_can_answer_is_a_retryable_refusal_without_a_sleep(
    no_wait: NoWaitCase, own_plan, clock, exhausted_cli
):
    exhausted_cli.reset_headers_hidden = no_wait.reset_headers_hidden

    with no_wait.surrounding_scope():
        decision = check_admission(
            own_context(target_worktree=str(own_plan)), rate_limited_gh(exhausted_cli, clock), no_worktrees
        )

    assert clock.slept == []
    assert not decision.admitted and not decision.overridden
    assert decision.refusal_kind == RATE_LIMIT_REFUSAL_KIND and decision.to_payload()["retryable"] is True
    assert no_wait.why_no_wait_is_made in str(decision.reason)
    assert _default_checkpoint_admission(own_plan) is None
    assert admission_lock_can_be_taken(own_plan)


def test_a_wait_outside_the_lock_is_credited_to_the_stage_timer(own_plan, clock, exhausted_cli):
    stage_timer = StageTimer("execute", 7200.0, clock=clock.now)

    with rate_limit_wait_bound(lambda: PRIMARY_QUOTA_WINDOW_SECONDS, credit_timer=stage_timer):
        decision = check_admission(
            own_context(target_worktree=str(own_plan)), rate_limited_gh(exhausted_cli, clock), no_worktrees
        )

    assert decision.admitted
    assert clock.slept == [EXPECTED_WAIT_SECONDS]
    assert stage_timer.rate_limit_wait_seconds == EXPECTED_WAIT_SECONDS
    assert stage_timer.elapsed() == 0.0


def test_the_lock_alone_defers_the_wait_and_the_same_call_after_the_hold_sleeps(own_plan, clock, exhausted_cli):
    gh = rate_limited_gh(exhausted_cli, clock)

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
