from __future__ import annotations

import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import github_rate_limit_wait
from sandbox_executor.budgets import StageTimer
from sandbox_executor.e2e_guards import enforce_zero_pr_guard
from sandbox_executor.e2e_types import ZeroPRGuardViolationError
from sandbox_executor.flow.context import FlowContext, FlowStage
from sandbox_executor.flow.pipeline_stage_scope import _stage_scope
from sandbox_executor.flow.review.iteration_attribution import _attributed_iteration
from sandbox_executor.github_rate_limit_scope import (
    deferred_refusals_of_scope,
    deferring_rate_limit_waits,
    stopped_while_waiting,
)
from sandbox_executor.github_rate_limit_wait import (
    PRIMARY_QUOTA_WINDOW_SECONDS,
    REST_RESOURCE,
    GitHubRateLimitWait,
    rate_limit_wait_bound,
    watcher_wait_scope,
)

from tests.test_flow_e2e_harness import FakeE2EGhRunner
from tests.test_github_rate_limit_wait import (
    EXPECTED_WAIT_SECONDS,
    GRAPHQL_REFUSAL,
    PR_CREATE,
    ScriptedGh,
    WallClock,
    gh_answer,
    quota_headers,
)

_JOIN_TIMEOUT_SECONDS = 5.0
_CREATED = gh_answer(0, stdout="https://github.com/o/r/pull/7\n")
_REFUSED = gh_answer(1, stderr=GRAPHQL_REFUSAL)
_REFUSED_WITH_QUOTA_LEFT = (_REFUSED, quota_headers(4999), quota_headers(4999, resource=REST_RESOURCE))
_E2E_PREFIX = "I-123456-e2e-run"
_STRAY_E2E_PR = {"number": 77, "headRefName": f"{_E2E_PREFIX}/_", "baseRefName": "main", "state": "OPEN"}


@pytest.mark.parametrize("stage", [FlowStage.PLAN, FlowStage.REVIEW])
def test_a_wait_inside_a_stage_leaves_the_stage_elapsed_time_unchanged(stage: FlowStage) -> None:
    clock = WallClock()
    stage_timer = StageTimer(stage.value, 7200.0, clock=clock.now)

    with _stage_scope(stage, stage_timer):
        result = GitHubRateLimitWait(ScriptedGh(quota_headers(0), _CREATED), clock.rate_limit_clock)(PR_CREATE)
        clock.instant += 30.0

    assert result is _CREATED
    assert clock.slept == [EXPECTED_WAIT_SECONDS]
    assert stage_timer.elapsed() == 30.0
    assert stage_timer.rate_limit_wait_seconds == EXPECTED_WAIT_SECONDS


def test_a_wait_inside_an_iteration_leaves_the_stage_and_the_iteration_unchanged() -> None:
    clock = WallClock()
    stage_timer = StageTimer("review", 7200.0, clock=clock.now)
    runtime = SimpleNamespace(context=FlowContext(), clock=clock.now, iteration_budget_seconds=7200.0)

    with _stage_scope(FlowStage.REVIEW, stage_timer), _attributed_iteration(runtime, 1) as iteration_timer:
        GitHubRateLimitWait(ScriptedGh(quota_headers(0), _CREATED), clock.rate_limit_clock)(PR_CREATE)
        clock.instant += 20.0

    assert stage_timer.elapsed() == 20.0
    assert iteration_timer.elapsed() == 20.0
    assert iteration_timer.ci_wait_seconds is None
    assert "GitHub rate-limit wait 602.0s, unattributed 20.0s" in runtime.context.logs[-1]


def test_a_wait_inside_a_credited_ci_wait_is_credited_once_and_not_reported_as_ci_wait() -> None:
    clock = WallClock()
    runtime = SimpleNamespace(context=FlowContext(), clock=clock.now, iteration_budget_seconds=7200.0)

    with _attributed_iteration(runtime, 1) as iteration_timer:
        ci_wait_started = clock.now()
        GitHubRateLimitWait(ScriptedGh(quota_headers(0), _CREATED), clock.rate_limit_clock)(PR_CREATE)
        clock.instant += 100.0
        iteration_timer.credit(clock.now() - ci_wait_started)

    assert iteration_timer.elapsed() == 0.0
    assert iteration_timer.ci_wait_seconds == 100.0
    assert iteration_timer.rate_limit_wait_seconds == EXPECTED_WAIT_SECONDS


def test_the_iteration_bound_is_the_time_left_when_the_refusal_arrives() -> None:
    clock = WallClock()
    gh = ScriptedGh(quota_headers(0), _CREATED)

    with _attributed_iteration(
        SimpleNamespace(context=FlowContext(), clock=clock.now, iteration_budget_seconds=600.0), 1
    ):
        clock.instant += 100.0
        with rate_limit_wait_bound(lambda: PRIMARY_QUOTA_WINDOW_SECONDS):
            bound_inside_a_wider_scope = github_rate_limit_wait._wait_bound_seconds()
        result = GitHubRateLimitWait(gh, clock.rate_limit_clock)(PR_CREATE)

    assert bound_inside_a_wider_scope == 500.0
    assert result is not _CREATED
    assert clock.slept == []
    assert gh.answers == [_CREATED]


def test_a_plain_worker_thread_started_in_an_iteration_is_bounded_and_credits_the_iteration() -> None:
    clock = WallClock()
    seen_on_worker: list[tuple[float, object]] = []

    def worker() -> None:
        bound = github_rate_limit_wait._wait_bound_seconds()
        seen_on_worker.append(
            (bound, GitHubRateLimitWait(ScriptedGh(quota_headers(0), _CREATED), clock.rate_limit_clock)(PR_CREATE))
        )

    with _attributed_iteration(
        SimpleNamespace(context=FlowContext(), clock=clock.now, iteration_budget_seconds=1000.0), 1
    ) as iteration_timer:
        clock.instant += 100.0
        worker_thread = threading.Thread(target=worker)
        worker_thread.start()
        worker_thread.join(timeout=_JOIN_TIMEOUT_SECONDS)

    assert seen_on_worker == [(900.0, _CREATED)]
    assert iteration_timer.elapsed() == 100.0


def test_two_owning_threads_leave_a_plain_thread_with_the_quota_window_and_no_credit() -> None:
    clock = WallClock()
    first_owner_timer = StageTimer("plan", 7200.0, clock=clock.now)
    second_owner_timer = StageTimer("plan", 7200.0, clock=clock.now)
    seen_on_plain_thread: list[float] = []

    def plain_thread() -> None:
        seen_on_plain_thread.append(github_rate_limit_wait._wait_bound_seconds())
        GitHubRateLimitWait(ScriptedGh(quota_headers(0), _CREATED), clock.rate_limit_clock)(PR_CREATE)

    def second_owner() -> None:
        with rate_limit_wait_bound(lambda: 700.0, credit_timer=second_owner_timer):
            plain = threading.Thread(target=plain_thread)
            plain.start()
            plain.join(timeout=_JOIN_TIMEOUT_SECONDS)

    with rate_limit_wait_bound(lambda: 800.0, credit_timer=first_owner_timer):
        owner = threading.Thread(target=second_owner)
        owner.start()
        owner.join(timeout=_JOIN_TIMEOUT_SECONDS)

    assert seen_on_plain_thread == [PRIMARY_QUOTA_WINDOW_SECONDS]
    assert clock.slept == [EXPECTED_WAIT_SECONDS]
    assert first_owner_timer.rate_limit_wait_seconds == 0.0
    assert second_owner_timer.rate_limit_wait_seconds == 0.0


def test_scopes_are_removed_when_the_body_raises() -> None:
    clock = WallClock()
    stage_timer = StageTimer("plan", 7200.0, clock=clock.now)

    with pytest.raises(RuntimeError), rate_limit_wait_bound(lambda: 10.0, credit_timer=stage_timer):
        raise RuntimeError("stage failed")
    bound_on_a_plain_thread: list[float] = []

    def read_bound() -> None:
        bound = github_rate_limit_wait._wait_bound_seconds()
        bound_on_a_plain_thread.append(bound)

    plain = threading.Thread(target=read_bound)
    plain.start()
    plain.join(timeout=_JOIN_TIMEOUT_SECONDS)

    assert github_rate_limit_wait._wait_bound_seconds() == PRIMARY_QUOTA_WINDOW_SECONDS
    assert bound_on_a_plain_thread == [PRIMARY_QUOTA_WINDOW_SECONDS]


def test_a_stopped_watcher_wait_returns_the_refusal_after_one_call_and_credits_no_timer() -> None:
    clock = WallClock()
    stage_timer = StageTimer("plan", 7200.0, clock=clock.now)
    stop_event = threading.Event()
    stop_event.set()
    gh = ScriptedGh(quota_headers(0), _CREATED)

    with rate_limit_wait_bound(lambda: 900.0, credit_timer=stage_timer), watcher_wait_scope(stop_event):
        bound_in_watcher = github_rate_limit_wait._wait_bound_seconds()
        result = GitHubRateLimitWait(gh, clock.rate_limit_clock)(PR_CREATE)

    assert bound_in_watcher == 900.0
    assert result is not _CREATED
    assert len(gh.calls) == 1
    assert clock.slept == []
    assert stage_timer.rate_limit_wait_seconds == 0.0
    assert stage_timer.elapsed() == 0.0


def test_a_refusal_inside_the_deferring_scope_returns_without_a_sleep_and_records_the_wait() -> None:
    clock = WallClock()
    gh = ScriptedGh(quota_headers(0), _CREATED)

    with deferring_rate_limit_waits() as deferred:
        result = GitHubRateLimitWait(gh, clock.rate_limit_clock)(PR_CREATE)

    assert result is not _CREATED
    assert clock.slept == []
    assert gh.commands == [PR_CREATE]
    assert [(entry.seconds, entry.sleep) for entry in deferred.entries] == [(EXPECTED_WAIT_SECONDS, clock.sleep)]
    assert deferred.shortest_wait() is deferred.entries[0]


@pytest.mark.parametrize(
    ("answers", "bound_seconds", "reason"),
    [
        ((_REFUSED, gh_answer(0)), 900.0, "no reset time could be read"),
        ((quota_headers(0),), 60.0, "beyond the wait bound of 60 s"),
        ((*_REFUSED_WITH_QUOTA_LEFT, *_REFUSED_WITH_QUOTA_LEFT, _REFUSED), 900.0, "no quota is exhausted"),
    ],
    ids=["unreadable-reset", "reset-beyond-the-bound", "refused-with-quota-left"],
)
def test_a_refusal_that_stands_inside_the_deferring_scope_records_that_no_wait_is_possible(
    answers: tuple[subprocess.CompletedProcess[str], ...], bound_seconds: float, reason: str
) -> None:
    clock = WallClock()

    with rate_limit_wait_bound(lambda: bound_seconds), deferring_rate_limit_waits() as deferred:
        result = GitHubRateLimitWait(ScriptedGh(*answers), clock.rate_limit_clock)(PR_CREATE)

    assert result is answers[0]
    assert clock.slept == []
    assert [entry.seconds for entry in deferred.entries] == [None]
    assert reason in deferred.entries[0].reason
    assert deferred.shortest_wait() is None


def test_the_same_wrapper_sleeps_again_once_the_deferring_scope_is_left() -> None:
    clock = WallClock()
    waiting_gh = GitHubRateLimitWait(ScriptedGh(quota_headers(0), quota_headers(0), _CREATED), clock.rate_limit_clock)

    with deferring_rate_limit_waits():
        refused_inside_the_scope = waiting_gh(PR_CREATE)
    answered_after_the_scope = waiting_gh(PR_CREATE)

    assert refused_inside_the_scope is not _CREATED
    assert answered_after_the_scope is _CREATED
    assert clock.slept == [EXPECTED_WAIT_SECONDS]
    assert deferred_refusals_of_scope() is None


def test_a_plain_thread_started_inside_the_deferring_scope_still_sleeps_on_its_own_clock() -> None:
    clock = WallClock()
    seen_on_worker: list[object] = []

    def worker() -> None:
        waiting_gh = GitHubRateLimitWait(ScriptedGh(quota_headers(0), _CREATED), clock.rate_limit_clock)
        seen_on_worker.append(waiting_gh(PR_CREATE))

    with deferring_rate_limit_waits() as deferred, rate_limit_wait_bound(lambda: 900.0):
        worker_thread = threading.Thread(target=worker)
        worker_thread.start()
        worker_thread.join(timeout=_JOIN_TIMEOUT_SECONDS)

    assert seen_on_worker == [_CREATED]
    assert clock.slept == [EXPECTED_WAIT_SECONDS]
    assert deferred.entries == []


def test_a_worker_that_opens_its_own_bound_inside_the_deferring_scope_still_sleeps_on_its_own_clock() -> None:
    clock = WallClock()
    seen_on_worker: list[tuple[object, object]] = []

    def worker() -> None:
        waiting_gh = GitHubRateLimitWait(ScriptedGh(quota_headers(0), _CREATED), clock.rate_limit_clock)
        with rate_limit_wait_bound(lambda: 800.0):
            seen_on_worker.append((deferred_refusals_of_scope(), waiting_gh(PR_CREATE)))

    with deferring_rate_limit_waits() as deferred, rate_limit_wait_bound(lambda: 900.0):
        worker_thread = threading.Thread(target=worker)
        worker_thread.start()
        worker_thread.join(timeout=_JOIN_TIMEOUT_SECONDS)
        collector_of_the_holder = deferred_refusals_of_scope()

    assert seen_on_worker == [(None, _CREATED)]
    assert clock.slept == [EXPECTED_WAIT_SECONDS]
    assert deferred.entries == []
    assert collector_of_the_holder is deferred


def test_a_deferring_scope_inside_a_watcher_scope_keeps_the_stop_event() -> None:
    clock = WallClock()
    stop_event = threading.Event()
    stop_event.set()

    with watcher_wait_scope(stop_event), deferring_rate_limit_waits():
        stopped = stopped_while_waiting(30.0, clock.sleep)

    assert stopped is True
    assert clock.slept == []


def _pr_commands(fake_gh: FakeE2EGhRunner, command: str) -> list[list[str]]:
    return [call for call in fake_gh.calls if call[:2] == ["pr", command]]


def test_a_close_refused_once_by_a_rate_limit_posts_its_comment_once(tmp_path: Path) -> None:
    fake_gh = FakeE2EGhRunner(prs=[_STRAY_E2E_PR])
    refused_closes: list[list[str]] = []

    def gh(argv: list[str], **spawn_options: Any) -> subprocess.CompletedProcess[str]:
        if argv[1:3] == ["pr", "comment"]:
            fake_gh.calls.append(argv[1:])
            return gh_answer(0)
        if argv[1:3] == ["pr", "close"] and not refused_closes:
            refused_closes.append(argv)
            return quota_headers(0)
        return fake_gh(argv[1:], cwd=spawn_options.get("cwd"))

    clock = WallClock()
    waiting_gh = GitHubRateLimitWait(gh, clock.rate_limit_clock)
    with pytest.raises(ZeroPRGuardViolationError, match="#77"):
        enforce_zero_pr_guard(
            str(tmp_path), _E2E_PREFIX, gh_runner=lambda args, cwd: waiting_gh(["gh", *args], cwd=cwd)
        )

    assert len(_pr_commands(fake_gh, "comment")) == 1
    assert fake_gh.closed_pr_numbers == [77]
    assert len(refused_closes) == 1
    assert clock.slept == [EXPECTED_WAIT_SECONDS]


def test_a_comment_refused_for_another_reason_still_closes_the_pull_request(tmp_path: Path) -> None:
    fake_gh = FakeE2EGhRunner(prs=[_STRAY_E2E_PR])

    with pytest.raises(ZeroPRGuardViolationError, match="#77"):
        enforce_zero_pr_guard(str(tmp_path), _E2E_PREFIX, gh_runner=fake_gh)

    assert _pr_commands(fake_gh, "comment") == [
        ["pr", "comment", "77", "--body", f"Closed stray E2E pull request for disposable intent {_E2E_PREFIX}."]
    ]
    assert fake_gh.closed_pr_numbers == [77]
