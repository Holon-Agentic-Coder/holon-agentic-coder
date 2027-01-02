from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import admission
from sandbox_executor.flow.admission import AdmissionDecision, check_admission
from sandbox_executor.flow.admission_decision import decide_admission
from sandbox_executor.flow.admission_lock import admission_lock
from sandbox_executor.flow.in_flight import (
    MAX_LISTED_PULL_REQUESTS,
    MAX_OPEN_PULL_REQUESTS,
    AdmissionUnavailable,
    PullRequestRef,
    open_flow_pull_requests,
    pull_request_of_branch,
)
from sandbox_executor.flow.pr_changed_files import _pull_request_changed_files
from sandbox_executor.github_rate_limit_scope import DeferredRefusal, deferring_rate_limit_waits
from sandbox_executor.github_rate_limit_wait import GRAPHQL_RESOURCE, REST_RESOURCE, is_graphql_rate_limit_refusal

from tests.flow.admission_scenarios import (
    OWN_PLAN,
    FakeGitHubCli,
    RemotePullRequest,
    SleepHookClock,
    admission_lock_can_be_taken,
    own_context,
    rate_limited_gh,
)
from tests.flow.helpers import OTHER_HEAD, _git, make_plan_branch, no_worktrees
from tests.flow.test_admission import SECOND_HEAD, _default_checkpoint_admission
from tests.flow.test_pr_changed_files_retry import _ScriptedGh
from tests.test_github_rate_limit_wait import (
    EXPECTED_WAIT_SECONDS,
    GRAPHQL_REFUSAL,
    RESET,
    REST_REFUSAL,
    SECONDARY_REFUSAL,
    gh_answer,
)

OWN_ROOT = "I-100-own"
GRAPHQL_REFUSED = (1, "", GRAPHQL_REFUSAL)
OPEN_ENDPOINT = "repos/{owner}/{repo}/pulls?state=open&per_page=100"
BRANCH_ENDPOINT = "repos/{owner}/{repo}/pulls?state=all&head={owner}:" + OTHER_HEAD.replace("/", "%2F") + "&per_page=20"
FILES_ENDPOINT = "repos/{owner}/{repo}/pulls/%d/files"
REST_RESETS_FIRST_AFTER_SECONDS = 300
FILES_LISTING_LIMIT = 3000
PULL_REQUESTS = [
    RemotePullRequest(7, OTHER_HEAD, ("lib/x.py", "src/app.py")),
    RemotePullRequest(9, SECOND_HEAD, ("lib/new.py",), {"lib/new.py": "lib/old.py"}),
]
UNANSWERED_GRAPHQL_REFUSAL = DeferredRefusal(EXPECTED_WAIT_SECONDS, time.sleep, "the graphql quota is exhausted")


@pytest.fixture
def own_plan(flow_repos) -> Path:
    host, _origin = flow_repos
    make_plan_branch(host, OWN_PLAN, [{"path": "src/app.py"}, {"path": "lib/old.py"}])
    pull_request_heads = [f"main:refs/heads/{head}" for head in (OTHER_HEAD, SECOND_HEAD)]
    _git(host, "push", "-q", "origin", OWN_PLAN, *pull_request_heads)
    return host


def _rest_row(number: int, head: str = OTHER_HEAD, state: str = "open", merged_at: str | None = None) -> dict[str, Any]:
    return {"number": number, "state": state, "merged_at": merged_at, "head": {"ref": head}, "base": {"ref": "main"}}


def _answered(rows: Any) -> tuple[int, str, str]:
    return (0, json.dumps(rows), "")


@pytest.mark.parametrize(
    ("answer", "is_graphql_refusal"),
    [
        (gh_answer(1, stdout="", stderr=GRAPHQL_REFUSAL), True),
        (gh_answer(1, stdout="", stderr=REST_REFUSAL), False),
        (gh_answer(1, stdout="", stderr=f"GraphQL: {SECONDARY_REFUSAL}"), False),
        (gh_answer(0, stdout=f"a comment quoting '{GRAPHQL_REFUSAL}'", stderr=""), False),
    ],
    ids=["graphql-quota", "rest-quota", "secondary-limit", "successful-output-quoting-a-refusal"],
)
def test_only_a_primary_refusal_of_the_graphql_quota_is_one_rest_can_answer(
    answer: subprocess.CompletedProcess[str], is_graphql_refusal: bool
):
    assert is_graphql_rate_limit_refusal(answer) is is_graphql_refusal


def test_a_decision_from_rest_reads_equals_the_decision_from_the_primary_reads(own_plan):
    clock = SleepHookClock()
    context = own_context(target_worktree=str(own_plan))
    primary = FakeGitHubCli(clock.now, list(PULL_REQUESTS), page_size=1)
    graphql_exhausted = FakeGitHubCli(clock.now, list(PULL_REQUESTS), {GRAPHQL_RESOURCE: float(RESET)}, page_size=1)

    from_primary_reads = decide_admission(context, rate_limited_gh(primary, clock), no_worktrees)
    with deferring_rate_limit_waits() as deferred:
        from_rest_reads = decide_admission(context, rate_limited_gh(graphql_exhausted, clock), no_worktrees)

    assert from_rest_reads == from_primary_reads
    assert [(entry.number, entry.files) for entry in from_rest_reads.blocked_by] == [
        (7, ("src/app.py",)),
        (9, ("lib/old.py",)),
    ]
    assert primary.rest_reads == []
    assert graphql_exhausted.rest_reads == [OPEN_ENDPOINT, FILES_ENDPOINT % 7, FILES_ENDPOINT % 9]
    assert deferred.entries == [] and clock.slept == []


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([_rest_row(5, state="closed", merged_at="2026-12-01T00:00:00Z")], PullRequestRef(5, "MERGED")),
        ([_rest_row(5, state="closed")], PullRequestRef(5, "CLOSED")),
        ([_rest_row(8, state="closed"), _rest_row(5)], PullRequestRef(5, "OPEN")),
        ([_rest_row(5, head=SECOND_HEAD)], None),
    ],
    ids=["merged", "closed", "open-wins-over-a-newer-closed", "another-head-is-ignored"],
)
def test_the_pull_request_of_a_branch_is_read_over_rest_when_graphql_is_exhausted(
    rows: list[dict[str, Any]], expected: PullRequestRef | None
):
    gh = _ScriptedGh([GRAPHQL_REFUSED, _answered(rows)])

    assert pull_request_of_branch("/repo", OTHER_HEAD, gh) == expected
    assert gh.argvs[1] == ["api", BRANCH_ENDPOINT]


@pytest.mark.parametrize(
    ("heads", "reason"),
    [
        (
            [f"feature-{number}" for number in range(MAX_LISTED_PULL_REQUESTS + 1)],
            f"more than {MAX_LISTED_PULL_REQUESTS} open pull requests; not all could be listed",
        ),
        (
            [f"I-{200 + number}-other/P-1-a/E-2-b/_" for number in range(MAX_OPEN_PULL_REQUESTS + 1)],
            f"more than {MAX_OPEN_PULL_REQUESTS} open flow pull requests; not all compared",
        ),
    ],
    ids=["listed-pull-requests", "flow-pull-requests"],
)
def test_the_limits_of_the_open_pull_request_read_hold_over_rest(heads: list[str], reason: str):
    rows = [_rest_row(number, head=head) for number, head in enumerate(heads, start=1)]
    gh = _ScriptedGh([GRAPHQL_REFUSED, _answered([rows])])

    assert open_flow_pull_requests("/repo", OWN_ROOT, gh) == AdmissionUnavailable(reason)
    assert gh.argvs[1] == ["api", "--paginate", "--slurp", OPEN_ENDPOINT]


def test_a_files_listing_that_may_be_cut_off_refuses_and_keeps_the_refusal_unanswered():
    files = [{"filename": f"src/file_{number}.py"} for number in range(FILES_LISTING_LIMIT)]
    gh = _ScriptedGh([GRAPHQL_REFUSED, _answered([files])])

    with deferring_rate_limit_waits() as deferred:
        deferred.entries.append(UNANSWERED_GRAPHQL_REFUSAL)
        changed = _pull_request_changed_files(gh, 5, "/repo")

    assert isinstance(changed, str) and f"limit of {FILES_LISTING_LIMIT} files" in changed
    assert deferred.entries == [UNANSWERED_GRAPHQL_REFUSAL]


def test_a_diff_too_large_after_the_wait_still_refuses_a_files_listing_that_may_be_cut_off(own_plan):
    clock = SleepHookClock()
    listed_files = tuple(f"docs/page_{number}.py" for number in range(FILES_LISTING_LIMIT))
    cli = FakeGitHubCli(
        clock.now,
        [RemotePullRequest(7, OTHER_HEAD, listed_files)],
        {GRAPHQL_RESOURCE: float(RESET)},
        diffs_are_too_large=True,
    )

    decision = check_admission(own_context(target_worktree=str(own_plan)), rate_limited_gh(cli, clock), no_worktrees)

    assert not decision.admitted and not decision.overridden
    assert f"limit of {FILES_LISTING_LIMIT} files" in str(decision.reason)
    assert clock.slept == [EXPECTED_WAIT_SECONDS] and cli.decisions == 2
    assert cli.rest_reads == [OPEN_ENDPOINT, FILES_ENDPOINT % 7, FILES_ENDPOINT % 7]
    assert _default_checkpoint_admission(own_plan) is None


def test_a_complete_files_listing_names_every_file_and_answers_the_refusal():
    files = [{"filename": "assets/logo.png"}, {"filename": "src/new.py", "previous_filename": "src/old.py"}]
    gh = _ScriptedGh([GRAPHQL_REFUSED, _answered([files])])

    with deferring_rate_limit_waits() as deferred:
        deferred.entries.append(UNANSWERED_GRAPHQL_REFUSAL)
        changed = _pull_request_changed_files(gh, 5, "/repo")

    assert changed == ("assets/logo.png", "src/new.py", "src/old.py")
    assert deferred.entries == []


@pytest.mark.parametrize(
    ("rest_outcome", "reason"),
    [
        ((0, "<html>", ""), "returned output that is not JSON"),
        ((0, "{}", ""), "returned JSON that is not a list"),
        ((0, '[{"number": 1}]', ""), "returned a page that is not a list"),
        ((1, "", REST_REFUSAL), "API rate limit exceeded"),
    ],
    ids=["not-json", "not-a-list", "page-not-a-list", "rest-refused"],
)
def test_a_rest_answer_that_cannot_be_read_fails_closed(rest_outcome: tuple[int, str, str], reason: str):
    gh = _ScriptedGh([GRAPHQL_REFUSED, rest_outcome])

    with deferring_rate_limit_waits() as deferred:
        deferred.entries.append(UNANSWERED_GRAPHQL_REFUSAL)
        listed = open_flow_pull_requests("/repo", OWN_ROOT, gh)

    assert isinstance(listed, AdmissionUnavailable)
    assert reason in listed.reason and "the GraphQL rate limit refused 'gh pr list'" in listed.reason
    assert deferred.entries == [UNANSWERED_GRAPHQL_REFUSAL]


def test_an_exhausted_graphql_quota_is_answered_over_rest_under_one_hold_without_a_sleep(own_plan, monkeypatch):
    clock = SleepHookClock()
    cli = FakeGitHubCli(clock.now, [PULL_REQUESTS[0]], {GRAPHQL_RESOURCE: float(RESET)})
    holds: list[str] = []

    @contextmanager
    def counted_hold(repo_dir: str, *lock_arguments: Any, **lock_options: Any) -> Generator[str]:
        holds.append(repo_dir)
        with admission_lock(repo_dir, *lock_arguments, **lock_options) as path:
            yield path

    monkeypatch.setattr(admission, "admission_lock", counted_hold)

    decision = check_admission(own_context(target_worktree=str(own_plan)), rate_limited_gh(cli, clock), no_worktrees)

    assert not decision.admitted and decision.refusal_kind is None
    assert [(entry.number, entry.files) for entry in decision.blocked_by] == [(7, ("src/app.py",))]
    assert clock.slept == [] and len(holds) == 1 and cli.decisions == 1
    assert cli.rest_reads == [OPEN_ENDPOINT, FILES_ENDPOINT % 7]
    recorded = _default_checkpoint_admission(own_plan)
    assert recorded is not None and recorded["state"] == "blocked"


def test_with_both_quotas_exhausted_the_shorter_wait_is_slept_once_with_the_lock_free(own_plan):
    clock = SleepHookClock()
    rest_resets_first = float(RESET - REST_RESETS_FIRST_AFTER_SECONDS)
    cli = FakeGitHubCli(clock.now, exhausted_until={GRAPHQL_RESOURCE: float(RESET), REST_RESOURCE: rest_resets_first})
    lock_could_be_taken: list[bool] = []
    clock.during_sleep.append(lambda: lock_could_be_taken.append(admission_lock_can_be_taken(own_plan)))

    decision = check_admission(own_context(target_worktree=str(own_plan)), rate_limited_gh(cli, clock), no_worktrees)

    assert decision.admitted and not decision.overridden
    assert clock.slept == [EXPECTED_WAIT_SECONDS - REST_RESETS_FIRST_AFTER_SECONDS]
    assert lock_could_be_taken == [True] and cli.decisions == 2
    assert _default_checkpoint_admission(own_plan) == {"state": "admitted"}


def test_without_the_lock_the_shared_wait_sleeps_and_a_refusal_still_returned_is_answered_over_rest(own_plan):
    clock = SleepHookClock()
    cli = FakeGitHubCli(clock.now, exhausted_until={GRAPHQL_RESOURCE: float(RESET)}, quota_never_returns=True)

    decision = decide_admission(own_context(target_worktree=str(own_plan)), rate_limited_gh(cli, clock), no_worktrees)

    assert decision == AdmissionDecision(admitted=True)
    assert clock.slept == [EXPECTED_WAIT_SECONDS, EXPECTED_WAIT_SECONDS]
    assert cli.rest_reads == [OPEN_ENDPOINT]
