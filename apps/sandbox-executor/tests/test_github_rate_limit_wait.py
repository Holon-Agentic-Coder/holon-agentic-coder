from __future__ import annotations

import logging
import os
import subprocess
import sys
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import github_rate_limit_wait
from sandbox_executor.github_rate_limit_wait import (
    GRAPHQL_RESOURCE,
    PRIMARY_QUOTA_WINDOW_SECONDS,
    REST_RESOURCE,
    GitHubQuota,
    GitHubRateLimitWait,
    RateLimitClock,
    rate_limit_wait_bound,
    read_quota,
)

NOW = 1_800_000_000.0
SECONDS_UNTIL_RESET = 600
RESET = int(NOW) + SECONDS_UNTIL_RESET
RESET_ISO_UTC = "2027-01-15T08:10:00Z"
WAIT_MARGIN_SECONDS = 2.0
EXPECTED_WAIT_SECONDS = SECONDS_UNTIL_RESET + WAIT_MARGIN_SECONDS
GRAPHQL_REFUSAL = "GraphQL: API rate limit already exceeded for user ID 1234."
REST_REFUSAL = "gh: API rate limit exceeded for user ID 1234. (HTTP 403)"
SECONDARY_REFUSAL = "HTTP 403: You have exceeded a secondary rate limit. Please wait a few minutes."
GRAPHQL_HEADER_CALL = ["gh", "api", "--include", "graphql", "-f", "query=query{viewer{login}}"]
REST_HEADER_CALL = ["gh", "api", "--include", "user"]
PR_BODY = "confidential body text"
PR_CREATE = ["gh", "pr", "create", "--title", "confidential title", "--body", PR_BODY]
RUN_VIEW = ["gh", "run", "view", "4242", "--json", "jobs"]
SPAWN_OPTIONS = {
    "cwd": "/repo",
    "env": {"GH_TOKEN": "t"},
    "timeout": 30,
    "capture_output": True,
    "text": True,
    "check": False,
}


gh_answer = partial(subprocess.CompletedProcess[str], [])


def quota_headers(
    remaining: int, reset: int = RESET, resource: str = GRAPHQL_RESOURCE
) -> subprocess.CompletedProcess[str]:
    headers = (
        "HTTP/2.0 200 OK\r\n"
        "X-Ratelimit-Limit: 5000\r\n"
        f"X-Ratelimit-Remaining: {remaining}\r\n"
        f"X-Ratelimit-Reset: {reset}\r\n"
        f"X-Ratelimit-Resource: {resource}\r\n"
        "\r\n"
        "{}\n"
    )
    exhausted = remaining <= 0
    return gh_answer(1 if exhausted else 0, stdout=headers, stderr=GRAPHQL_REFUSAL if exhausted else "")


class ScriptedGh:
    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, argv: Any, **spawn_options: Any) -> Any:
        self.calls.append((list(argv), spawn_options))
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    @property
    def commands(self) -> list[list[str]]:
        return [argv for argv, _ in self.calls]


class WallClock:
    def __init__(self, instant: float = NOW) -> None:
        self.instant = instant
        self.slept: list[float] = []
        self.rate_limit_clock = RateLimitClock(now=self.now, sleep=self.sleep)

    def now(self) -> float:
        return self.instant

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.instant += seconds


def assert_rate_limit_endpoint_is_never_called(gh: ScriptedGh) -> None:
    assert not [word for argv in gh.commands for word in argv if "rate_limit" in word]


@pytest.fixture
def warnings(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.WARNING, logger=github_rate_limit_wait.__name__)
    return caplog


@pytest.mark.parametrize(
    "answer",
    [
        gh_answer(0, stdout="https://github.com/o/r/pull/7\n"),
        gh_answer(1, stderr="no pull requests found for branch"),
        gh_answer(1, stderr=SECONDARY_REFUSAL),
        gh_answer(0, stdout=f"a comment quoting '{GRAPHQL_REFUSAL}'"),
    ],
    ids=["success", "unrelated-failure", "secondary-limit", "successful-output-quoting-a-refusal"],
)
def test_a_call_github_did_not_refuse_is_spawned_once_and_never_waits(answer):
    gh, clock = ScriptedGh(answer), WallClock()

    result = GitHubRateLimitWait(gh, clock.rate_limit_clock)(PR_CREATE, **SPAWN_OPTIONS)

    assert result is answer
    assert gh.calls == [(PR_CREATE, SPAWN_OPTIONS)]
    assert clock.slept == []


def test_a_command_that_is_not_gh_passes_through_even_when_its_output_reads_like_a_refusal():
    refusal_like = gh_answer(1, stderr=GRAPHQL_REFUSAL)
    gh, clock = ScriptedGh(refusal_like), WallClock()

    result = GitHubRateLimitWait(gh, clock.rate_limit_clock)(["git", "fetch", "origin"], cwd="/repo")

    assert result is refusal_like
    assert gh.commands == [["git", "fetch", "origin"]]
    assert clock.slept == []


def test_a_graphql_refusal_waits_until_the_reset_and_retries_the_same_command(warnings):
    created = gh_answer(0, stdout="https://github.com/o/r/pull/7\n")
    gh = ScriptedGh(gh_answer(1, stderr=GRAPHQL_REFUSAL), quota_headers(0), created)
    clock = WallClock()

    result = GitHubRateLimitWait(gh, clock.rate_limit_clock)(PR_CREATE, **SPAWN_OPTIONS)

    assert result is created
    assert gh.commands == [PR_CREATE, GRAPHQL_HEADER_CALL, PR_CREATE]
    assert [options for _, options in gh.calls] == [SPAWN_OPTIONS] * 3
    assert clock.slept == [EXPECTED_WAIT_SECONDS]
    assert_rate_limit_endpoint_is_never_called(gh)
    assert "graphql rate limit reached" in warnings.text
    assert f"remaining=0, reset={RESET_ISO_UTC}" in warnings.text
    assert "waiting 602 s before retrying 'gh pr create'" in warnings.text
    assert PR_BODY not in warnings.text
    assert "confidential" not in warnings.text


def test_a_rest_refusal_reads_the_reset_from_a_rest_header_call():
    viewed = gh_answer(0, stdout='{"jobs": []}')
    exhausted_rest = quota_headers(0, resource=REST_RESOURCE)
    gh, clock = ScriptedGh(gh_answer(1, stderr=REST_REFUSAL), exhausted_rest, viewed), WallClock()

    result = GitHubRateLimitWait(gh, clock.rate_limit_clock)(RUN_VIEW, **SPAWN_OPTIONS)

    assert result is viewed
    assert gh.commands == [RUN_VIEW, REST_HEADER_CALL, RUN_VIEW]
    assert clock.slept == [EXPECTED_WAIT_SECONDS]
    assert_rate_limit_endpoint_is_never_called(gh)


def test_headers_in_the_refused_output_spare_the_header_call():
    api_call = ["gh", "api", "--include", "repos/o/r/pulls/7"]
    refused_with_headers = quota_headers(0, resource=REST_RESOURCE)
    answered = gh_answer(0, stdout="{}")
    gh, clock = ScriptedGh(refused_with_headers, answered), WallClock()

    result = GitHubRateLimitWait(gh, clock.rate_limit_clock)(api_call, **SPAWN_OPTIONS)

    assert result is answered
    assert gh.commands == [api_call, api_call]
    assert clock.slept == [EXPECTED_WAIT_SECONDS]


def test_the_other_quota_is_read_when_the_guessed_one_is_not_exhausted(warnings):
    created = gh_answer(0, stdout="https://github.com/o/r/pull/7\n")
    gh = ScriptedGh(
        gh_answer(1, stderr=GRAPHQL_REFUSAL),
        quota_headers(4000),
        quota_headers(0, resource=REST_RESOURCE),
        created,
    )
    clock = WallClock()

    result = GitHubRateLimitWait(gh, clock.rate_limit_clock)(PR_CREATE, **SPAWN_OPTIONS)

    assert result is created
    assert gh.commands == [PR_CREATE, GRAPHQL_HEADER_CALL, REST_HEADER_CALL, PR_CREATE]
    assert clock.slept == [EXPECTED_WAIT_SECONDS]
    assert "core rate limit reached" in warnings.text


def test_a_refusal_with_no_exhausted_quota_is_retried_at_once_without_waiting(warnings):
    created = gh_answer(0, stdout="https://github.com/o/r/pull/7\n")
    gh = ScriptedGh(
        gh_answer(1, stderr=GRAPHQL_REFUSAL), quota_headers(4000), quota_headers(4900, resource=REST_RESOURCE), created
    )
    clock = WallClock()

    result = GitHubRateLimitWait(gh, clock.rate_limit_clock)(PR_CREATE, **SPAWN_OPTIONS)

    assert result is created
    assert clock.slept == []
    assert "no quota is exhausted; retrying now" in warnings.text


def test_a_reset_beyond_the_wait_bound_returns_the_refusal_unchanged_and_logs_why(warnings):
    refusal = gh_answer(1, stderr=GRAPHQL_REFUSAL)
    beyond_the_quota_window = int(NOW + PRIMARY_QUOTA_WINDOW_SECONDS + 60)
    gh, clock = ScriptedGh(refusal, quota_headers(0, reset=beyond_the_quota_window)), WallClock()

    result = GitHubRateLimitWait(gh, clock.rate_limit_clock)(PR_CREATE, **SPAWN_OPTIONS)

    assert result is refusal
    assert gh.commands == [PR_CREATE, GRAPHQL_HEADER_CALL]
    assert clock.slept == []
    assert "refusal of 'gh pr create' is returned unchanged" in warnings.text
    assert "beyond the wait bound of 3600 s" in warnings.text
    assert "remaining=0" in warnings.text
    assert PR_BODY not in warnings.text


@pytest.mark.parametrize(
    "header_call_outcome",
    [
        gh_answer(1, stderr="error connecting to api.github.com"),
        gh_answer(0, stdout="X-Ratelimit-Remaining: many\r\nX-Ratelimit-Reset: soon\r\n"),
        OSError("gh is not installed"),
        subprocess.TimeoutExpired(cmd="gh", timeout=30),
    ],
    ids=["header-call-fails", "malformed-headers", "spawn-error", "timeout"],
)
def test_an_unreadable_reset_returns_the_refusal_unchanged_and_logs_why(header_call_outcome, warnings):
    refusal = gh_answer(1, stderr=GRAPHQL_REFUSAL)
    gh, clock = ScriptedGh(refusal, header_call_outcome), WallClock()

    result = GitHubRateLimitWait(gh, clock.rate_limit_clock)(PR_CREATE, **SPAWN_OPTIONS)

    assert result is refusal
    assert gh.commands == [PR_CREATE, GRAPHQL_HEADER_CALL]
    assert clock.slept == []
    assert "returned unchanged: no reset time could be read from GitHub" in warnings.text


def test_a_refusal_that_persists_is_retried_a_bounded_number_of_times():
    refusals = [gh_answer(1, stderr=GRAPHQL_REFUSAL) for _ in range(3)]
    gh = ScriptedGh(refusals[0], quota_headers(0), refusals[1], quota_headers(0, reset=RESET + 700), refusals[2])
    clock = WallClock()

    result = GitHubRateLimitWait(gh, clock.rate_limit_clock)(PR_CREATE, **SPAWN_OPTIONS)

    assert result is refusals[2]
    assert gh.commands.count(PR_CREATE) == 3
    assert gh.answers == []
    assert clock.slept == [EXPECTED_WAIT_SECONDS, 700.0]


def test_the_wait_bound_shortens_the_limit_and_the_quota_window_returns_afterwards():
    refusal = gh_answer(1, stderr=GRAPHQL_REFUSAL)
    created = gh_answer(0, stdout="https://github.com/o/r/pull/7\n")
    gh = ScriptedGh(refusal, quota_headers(0), refusal, quota_headers(0), created)
    clock = WallClock()
    seconds_left_in_stage = [EXPECTED_WAIT_SECONDS - 1]

    with rate_limit_wait_bound(lambda: seconds_left_in_stage[0]):
        bounded = GitHubRateLimitWait(gh, clock.rate_limit_clock)(PR_CREATE, **SPAWN_OPTIONS)
        slept_inside_the_bound = list(clock.slept)
    unbounded = GitHubRateLimitWait(gh, clock.rate_limit_clock)(PR_CREATE, **SPAWN_OPTIONS)

    assert bounded is refusal
    assert slept_inside_the_bound == []
    assert unbounded is created
    assert clock.slept == [EXPECTED_WAIT_SECONDS]


def test_the_wait_bound_is_read_when_the_refusal_arrives_not_when_the_scope_opens():
    created = gh_answer(0, stdout="https://github.com/o/r/pull/7\n")
    gh, clock = ScriptedGh(gh_answer(1, stderr=GRAPHQL_REFUSAL), quota_headers(0), created), WallClock()
    seconds_left_in_stage = [1.0]

    with rate_limit_wait_bound(lambda: seconds_left_in_stage[0]):
        seconds_left_in_stage[0] = EXPECTED_WAIT_SECONDS
        result = GitHubRateLimitWait(gh, clock.rate_limit_clock)(PR_CREATE, **SPAWN_OPTIONS)

    assert result is created
    assert clock.slept == [EXPECTED_WAIT_SECONDS]


def test_the_wait_bound_is_restored_when_the_scope_ends_with_an_error():
    created = gh_answer(0, stdout="https://github.com/o/r/pull/7\n")
    gh, clock = ScriptedGh(gh_answer(1, stderr=GRAPHQL_REFUSAL), quota_headers(0), created), WallClock()

    with pytest.raises(RuntimeError), rate_limit_wait_bound(lambda: 0.0):
        raise RuntimeError("stage failed")

    assert GitHubRateLimitWait(gh, clock.rate_limit_clock)(PR_CREATE, **SPAWN_OPTIONS) is created
    assert clock.slept == [EXPECTED_WAIT_SECONDS]


def test_a_past_reset_waits_only_the_margin():
    created = gh_answer(0, stdout="ok")
    gh = ScriptedGh(gh_answer(1, stderr=GRAPHQL_REFUSAL), quota_headers(0, reset=int(NOW) - 30), created)
    clock = WallClock()

    assert GitHubRateLimitWait(gh, clock.rate_limit_clock)(PR_CREATE, **SPAWN_OPTIONS) is created
    assert clock.slept == [WAIT_MARGIN_SECONDS]


def test_the_default_clock_is_resolved_when_the_refusal_arrives(monkeypatch):
    created = gh_answer(0, stdout="ok")
    gh, clock = ScriptedGh(gh_answer(1, stderr=GRAPHQL_REFUSAL), quota_headers(0), created), WallClock()
    waiting = GitHubRateLimitWait(gh)
    monkeypatch.setattr(github_rate_limit_wait, "default_clock", clock.rate_limit_clock)

    assert waiting(PR_CREATE, **SPAWN_OPTIONS) is created
    assert clock.slept == [EXPECTED_WAIT_SECONDS]


@pytest.mark.parametrize(
    "refusal",
    [
        SimpleNamespace(returncode=1, stdout=GRAPHQL_REFUSAL),
        SimpleNamespace(returncode=1, stdout=b"", stderr=GRAPHQL_REFUSAL.encode()),
        SimpleNamespace(returncode=1, stdout=None, stderr=GRAPHQL_REFUSAL),
    ],
    ids=["no-stderr", "bytes-output", "uncaptured-stdout"],
)
def test_a_refusal_is_recognised_in_any_result_shape_a_runner_returns(refusal):
    created = gh_answer(0, stdout="ok")
    gh, clock = ScriptedGh(refusal, quota_headers(0), created), WallClock()

    assert GitHubRateLimitWait(gh, clock.rate_limit_clock)(PR_CREATE, **SPAWN_OPTIONS) is created
    assert clock.slept == [EXPECTED_WAIT_SECONDS]


def test_a_result_without_a_return_code_passes_through():
    gh, clock = ScriptedGh(None), WallClock()

    assert GitHubRateLimitWait(gh, clock.rate_limit_clock)(PR_CREATE, **SPAWN_OPTIONS) is None
    assert gh.commands == [PR_CREATE]


def test_a_command_word_outside_the_known_gh_words_is_never_logged(warnings):
    gh = ScriptedGh(gh_answer(1, stderr=GRAPHQL_REFUSAL), OSError("gh is not installed"))

    GitHubRateLimitWait(gh, WallClock().rate_limit_clock)(
        ["gh", "issue", "confidential-word", "--body", PR_BODY], **SPAWN_OPTIONS
    )

    assert "refusal of 'gh issue' is returned unchanged" in warnings.text
    assert "confidential" not in warnings.text


def test_read_quota_reports_the_quota_a_header_printing_call_names():
    gh = ScriptedGh(quota_headers(4321))

    quota = read_quota(gh, GRAPHQL_RESOURCE, cwd="/repo", timeout=5, text=False)

    assert quota == GitHubQuota(GRAPHQL_RESOURCE, 4321, RESET)
    assert quota.reset_iso_utc() == RESET_ISO_UTC
    assert not quota.exhausted
    assert gh.calls == [
        (GRAPHQL_HEADER_CALL, {"cwd": "/repo", "timeout": 5, "capture_output": True, "text": True, "check": False})
    ]
    assert_rate_limit_endpoint_is_never_called(gh)


def test_read_quota_spawns_nothing_for_a_resource_it_has_no_header_call_for():
    gh = ScriptedGh()

    assert read_quota(gh, "search") is None
    assert gh.calls == []


def test_a_real_child_process_runs_under_the_given_environment_and_directory(tmp_path):
    report = "import os; print(os.environ['HOLON_RATE_LIMIT_PROBE'], os.path.realpath(os.getcwd()))"

    result = GitHubRateLimitWait(subprocess.run)(
        [sys.executable, "-c", report],
        cwd=str(tmp_path),
        env={"HOLON_RATE_LIMIT_PROBE": "probe-value"},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.split(maxsplit=1) == ["probe-value", f"{os.path.realpath(tmp_path)}\n"]


RUN_LINK = "https://github.com/o/r/actions/runs/4242/job/77"
CHECK = {"name": "Tests", "link": RUN_LINK}


def _patched_subprocess_run(monkeypatch: pytest.MonkeyPatch, gh: ScriptedGh) -> None:
    monkeypatch.setattr(subprocess, "run", gh)
    monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/gh")


def _calibration_pr_head(gh: ScriptedGh, monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_executor.calibration.refs import _pull_request_head_via_gh

    _patched_subprocess_run(monkeypatch, gh)
    _pull_request_head_via_gh("7", "/repo")


def _review_target_pr_view(gh: ScriptedGh, monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_executor.review_target_pr import _default_run_gh

    _patched_subprocess_run(monkeypatch, gh)
    _default_run_gh(["gh", "pr", "view", "7", "--json", "headRefOid"], "/repo")


def _resume_guard_pr_state(gh: ScriptedGh, _monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_executor.cli.commands._flow_pr_state import pr_merge_or_queued_state

    pr_merge_or_queued_state("/repo", "feature", gh_runner=gh)


def _ci_failure_detail(gh: ScriptedGh, _monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_executor.flow.github.ci_failure_detail import gh_detail_lookup

    gh_detail_lookup("/repo", {}, run=gh)(dict(CHECK))


def _ci_failed_check_output(gh: ScriptedGh, _monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_executor.flow.github.ci_reverify import _gh_failed_check_output

    _gh_failed_check_output("/repo", "abc1234", run=gh)


def _ci_slowest_tests(gh: ScriptedGh, _monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_executor.flow.github.ci_slowest_tests import gh_slowest_lookup

    gh_slowest_lookup("/repo", {}, run=gh)(dict(CHECK))


def _ci_wait_timing(gh: ScriptedGh, _monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_executor.flow.github.ci_wait_timing import _gh_timing_lookup

    _gh_timing_lookup("/repo", {}, run=gh)(dict(CHECK))


def _issue_coverage_fetch(gh: ScriptedGh, _monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_executor.orchestration.issue_coverage import fetch_issue_markdown

    fetch_issue_markdown("o/r#5", run=gh)


@pytest.mark.parametrize(
    "call_site",
    [
        _calibration_pr_head,
        _review_target_pr_view,
        _resume_guard_pr_state,
        _ci_failure_detail,
        _ci_failed_check_output,
        _ci_slowest_tests,
        _ci_wait_timing,
        _issue_coverage_fetch,
    ],
)
def test_every_direct_gh_call_site_waits_out_a_rate_limit_refusal(call_site, monkeypatch):
    clock = WallClock()
    monkeypatch.setattr(github_rate_limit_wait, "default_clock", clock.rate_limit_clock)
    answered = gh_answer(0, stdout="[]")
    exhausted_rest = quota_headers(0, resource=REST_RESOURCE)
    gh = ScriptedGh(gh_answer(1, stderr=REST_REFUSAL), exhausted_rest, answered, answered, answered)

    call_site(gh, monkeypatch)

    refused, header_call, retried = gh.calls[:3]
    assert refused[0][0] == "gh"
    assert header_call[0] == REST_HEADER_CALL
    assert retried == refused
    assert clock.slept == [EXPECTED_WAIT_SECONDS]
    assert_rate_limit_endpoint_is_never_called(gh)
