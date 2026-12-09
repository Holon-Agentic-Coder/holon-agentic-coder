from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest
from sandbox_executor.flow.github.ci_failure_detail import MAX_STEP_LOOKUPS, STEP_LOOKUP_TIMEOUT_SECONDS, parse_run_id
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy, CiWaitResult, wait_for_pending_ci
from sandbox_executor.flow.github.ci_wait_timing import _CheckTiming, _gh_timing_lookup, _slowest_suffix, _timing_of

CREATED = "2026-12-08T10:00:00Z"
ZERO_TIME = "0001-01-01T00:00:00Z"
MACOS_RUN_ID = "111"
LINT_RUN_ID = "222"
STATE_OF_BUCKET = {"pending": "QUEUED", "pass": "SUCCESS", "fail": "FAILURE"}
SETTLED_LINE_WITHOUT_SUFFIX = "[Review Loop] CI wait settled after 15s: 1 passed, 0 failed, 0 other."


def job(name: str, started: Any, completed: Any) -> dict[str, Any]:
    return {"name": name, "startedAt": started, "completedAt": completed}


def run_payload(created: Any, *jobs: Any) -> dict[str, Any]:
    return {"createdAt": created, "jobs": list(jobs)}


MACOS_JOB = job("macos-tests", "2026-12-08T10:13:10Z", "2026-12-08T10:21:33Z")
MACOS_RUN = run_payload(CREATED, MACOS_JOB)
LINT_RUN = run_payload(CREATED, job("lint", "2026-12-08T10:00:05Z", "2026-12-08T10:00:45Z"))
MACOS_SUFFIX = "; slowest check 'macos-tests' queued 790s, ran 503s"


def run_link(run_id: str) -> str:
    return f"https://github.com/o/r/actions/runs/{run_id}/job/1"


def ci_check(name: str, bucket: str, run_id: str = MACOS_RUN_ID) -> dict[str, Any]:
    return {"name": name, "bucket": bucket, "state": STATE_OF_BUCKET[bucket], "link": run_link(run_id)}


def ci_status(*checks: dict[str, Any]) -> dict[str, Any]:
    buckets = [check["bucket"] for check in checks]
    return {
        "source": "github_cli",
        "pending": buckets.count("pending"),
        "failed": buckets.count("fail"),
        "passed": buckets.count("pass"),
        "all_passed": buckets.count("pass") == len(buckets),
        "total": len(buckets),
        "checks": list(checks),
    }


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class RecordingContext:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def log(self, message: str) -> None:
        self.lines.append(message)


class ScriptedProbe:
    def __init__(self, statuses: list[dict[str, Any]]) -> None:
        self._statuses = list(statuses)

    def __call__(self) -> dict[str, Any]:
        return self._statuses.pop(0) if len(self._statuses) > 1 else self._statuses[0]


class RecordingLookup:
    def __init__(self, runs_by_id: dict[str, Any]) -> None:
        self._runs_by_id = runs_by_id
        self.checks: list[Any] = []

    def __call__(self, check: Any) -> Any:
        self.checks.append(check)
        return self._runs_by_id.get(parse_run_id(check.get("link")))

    @property
    def looked_up_names(self) -> list[str]:
        return [check["name"] for check in self.checks]


class RecordingRun:
    def __init__(self, returncode: int = 0, stdout: str = "", error: Exception | None = None) -> None:
        self._returncode = returncode
        self._stdout = stdout
        self._error = error
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((argv, kwargs))
        if self._error is not None:
            raise self._error
        return subprocess.CompletedProcess(argv, self._returncode, self._stdout, "")


def wait_through(
    statuses: list[dict[str, Any]], check_timing: Any, budget_seconds: float = 600.0
) -> tuple[list[str], CiWaitResult]:
    fake, context = FakeClock(), RecordingContext()
    policy = CiWaitPolicy(budget_seconds, 15.0, clock=fake.clock, sleep=fake.sleep, check_timing=check_timing)
    _, result = wait_for_pending_ci(context, ScriptedProbe(statuses[1:]), statuses[0], policy)
    return context.lines, result


def test_timing_of_a_check_that_queued_longer_than_it_ran():
    assert _timing_of(MACOS_RUN, "macos-tests") == _CheckTiming("macos-tests", 790.0, 503.0)


def test_timing_of_a_check_with_no_queue_reports_zero_queued_seconds():
    run = run_payload(CREATED, job("lint", CREATED, "2026-12-08T10:00:40Z"))

    assert _timing_of(run, "lint") == _CheckTiming("lint", 0.0, 40.0)


def test_timing_of_clamps_a_job_that_started_before_the_run_was_created():
    run = run_payload(CREATED, job("lint", "2026-12-08T09:59:50Z", "2026-12-08T10:00:20Z"))

    assert _timing_of(run, "lint") == _CheckTiming("lint", 0.0, 30.0)


def test_timing_of_clamps_a_job_that_completed_before_it_started():
    run = run_payload(CREATED, job("lint", "2026-12-08T10:00:20Z", "2026-12-08T10:00:10Z"))

    assert _timing_of(run, "lint") == _CheckTiming("lint", 20.0, 0.0)


def test_timing_of_reads_a_timestamp_without_zone_as_utc():
    run = run_payload("2026-12-08T10:00:00", MACOS_JOB)

    assert _timing_of(run, "macos-tests") == _CheckTiming("macos-tests", 790.0, 503.0)


def test_timing_of_picks_the_job_with_the_check_name_among_several():
    run = run_payload(CREATED, "not-a-job", job("lint", CREATED, CREATED), MACOS_JOB)

    assert _timing_of(run, "macos-tests") == _CheckTiming("macos-tests", 790.0, 503.0)


@pytest.mark.parametrize(
    "run",
    [
        pytest.param(run_payload(CREATED, job("lint", CREATED, CREATED)), id="missing-job"),
        pytest.param({"createdAt": CREATED}, id="jobs-missing"),
        pytest.param({"createdAt": CREATED, "jobs": MACOS_JOB}, id="jobs-not-a-list"),
        pytest.param(run_payload(CREATED, "macos-tests"), id="job-not-an-object"),
        pytest.param(None, id="run-is-none"),
        pytest.param([MACOS_JOB], id="run-not-an-object"),
        pytest.param({"jobs": [MACOS_JOB]}, id="created-missing"),
        pytest.param(run_payload(CREATED, job("macos-tests", "not-a-time", CREATED)), id="unparsable-started"),
        pytest.param(run_payload(CREATED, {"name": "macos-tests", "startedAt": CREATED}), id="completed-missing"),
        pytest.param(run_payload(1765188000, MACOS_JOB), id="created-not-a-string"),
        pytest.param(run_payload(CREATED, job("macos-tests", CREATED, ZERO_TIME)), id="completed-is-zero-time"),
        pytest.param(run_payload(CREATED, job("macos-tests", ZERO_TIME, ZERO_TIME)), id="started-is-zero-time"),
    ],
)
def test_timing_of_is_none_when_the_job_or_a_timestamp_is_unusable(run):
    assert _timing_of(run, "macos-tests") is None


def test_gh_timing_lookup_runs_gh_run_view_under_the_proxy_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("CI_WAIT_TIMING_PARENT_ONLY", "from-parent")
    monkeypatch.setenv("CI_WAIT_TIMING_SHARED", "from-parent")
    monkeypatch.setenv("DOCKER_CLI_HINTS", "true")
    proxy_env = {"CI_WAIT_TIMING_SHARED": "from-proxy", "CI_WAIT_TIMING_PROXY_ONLY": "http://proxy.invalid:3128"}
    run = RecordingRun(stdout=json.dumps(MACOS_RUN))

    payload = _gh_timing_lookup(str(tmp_path), proxy_env, run=run)(ci_check("macos-tests", "pass"))

    assert payload == MACOS_RUN
    [(argv, kwargs)] = run.calls
    assert argv == ["gh", "run", "view", MACOS_RUN_ID, "--json", "createdAt,jobs"]
    assert kwargs["cwd"] == str(tmp_path)
    assert kwargs["timeout"] == STEP_LOOKUP_TIMEOUT_SECONDS
    assert kwargs["check"] is False
    assert kwargs["capture_output"] is True
    assert kwargs["text"] is True
    child_env = kwargs["env"]
    assert child_env["DOCKER_CLI_HINTS"] == "false"
    assert child_env["CI_WAIT_TIMING_PARENT_ONLY"] == "from-parent"
    assert proxy_env.items() <= child_env.items()


@pytest.mark.parametrize(
    "run",
    [
        pytest.param(RecordingRun(returncode=1, stdout=json.dumps(MACOS_RUN)), id="non-zero-exit"),
        pytest.param(RecordingRun(error=OSError("gh is not installed")), id="os-error"),
        pytest.param(RecordingRun(error=subprocess.TimeoutExpired("gh", STEP_LOOKUP_TIMEOUT_SECONDS)), id="timeout"),
        pytest.param(RecordingRun(stdout="{not json"), id="invalid-json"),
        pytest.param(RecordingRun(stdout=""), id="empty-output"),
        pytest.param(RecordingRun(stdout=json.dumps([MACOS_RUN])), id="json-not-an-object"),
    ],
)
def test_gh_timing_lookup_is_none_when_gh_fails_or_prints_no_json_object(tmp_path, run):
    lookup = _gh_timing_lookup(str(tmp_path), {}, run=run)

    assert lookup(ci_check("macos-tests", "pass")) is None
    assert len(run.calls) == 1


def test_gh_timing_lookup_starts_no_process_for_a_link_that_names_no_actions_run(tmp_path):
    run = RecordingRun(stdout=json.dumps(MACOS_RUN))
    lookup = _gh_timing_lookup(str(tmp_path), {}, run=run)

    assert lookup({"name": "external", "link": "https://ci.example.invalid/build/7"}) is None
    assert lookup({"name": "unlinked"}) is None
    assert run.calls == []


def test_slowest_suffix_is_empty_without_a_lookup():
    assert _slowest_suffix([ci_check("macos-tests", "pass")], None) == ""


def test_slowest_suffix_looks_a_run_up_once_and_names_its_slowest_check():
    lookup = RecordingLookup({MACOS_RUN_ID: run_payload(CREATED, job("lint", CREATED, CREATED), MACOS_JOB)})

    suffix = _slowest_suffix([ci_check("lint", "pass"), ci_check("macos-tests", "pass")], lookup)

    assert suffix == MACOS_SUFFIX
    assert lookup.looked_up_names == ["lint"]


def test_slowest_suffix_names_the_first_of_two_equally_slow_checks():
    a_minute_later = "2026-12-08T10:01:00Z"
    ran_a_minute = job("first", CREATED, a_minute_later)
    queued_a_minute = job("second", a_minute_later, a_minute_later)
    lookup = RecordingLookup({MACOS_RUN_ID: run_payload(CREATED, ran_a_minute, queued_a_minute)})

    suffix = _slowest_suffix([ci_check("first", "pass"), ci_check("second", "pass")], lookup)

    assert suffix == "; slowest check 'first' queued 0s, ran 60s"


def test_slowest_suffix_rounds_to_whole_seconds():
    run = run_payload(CREATED, job("lint", "2026-12-08T10:00:01.600Z", "2026-12-08T10:00:04.000Z"))

    suffix = _slowest_suffix([ci_check("lint", "pass")], RecordingLookup({MACOS_RUN_ID: run}))

    assert suffix == "; slowest check 'lint' queued 2s, ran 2s"


def test_slowest_suffix_looks_up_at_most_the_capped_number_of_distinct_runs():
    run_ids = [str(1000 + position) for position in range(MAX_STEP_LOOKUPS + 2)]
    finished = [ci_check(f"check-{run_id}", "pass", run_id) for run_id in run_ids]
    runs = {run_id: run_payload(CREATED, job(f"check-{run_id}", CREATED, "2026-12-08T10:00:10Z")) for run_id in run_ids}
    beyond_the_cap = run_ids[-1]
    runs[beyond_the_cap] = run_payload(CREATED, job(f"check-{beyond_the_cap}", CREATED, "2026-12-08T11:00:00Z"))
    lookup = RecordingLookup(runs)

    suffix = _slowest_suffix(finished, lookup)

    assert lookup.looked_up_names == [f"check-{run_id}" for run_id in run_ids[:MAX_STEP_LOOKUPS]]
    assert suffix == f"; slowest check 'check-{run_ids[0]}' queued 0s, ran 10s"


def test_slowest_suffix_is_empty_when_every_lookup_fails_and_asks_once_per_run():
    lookup = RecordingLookup({})

    suffix = _slowest_suffix([ci_check("lint", "pass"), ci_check("macos-tests", "pass")], lookup)

    assert suffix == ""
    assert lookup.looked_up_names == ["lint"]


def test_slowest_suffix_skips_an_entry_without_a_link_or_a_name():
    lookup = RecordingLookup({MACOS_RUN_ID: MACOS_RUN})

    assert _slowest_suffix([{"name": "macos-tests"}, {"link": run_link(MACOS_RUN_ID)}], lookup) == ""
    assert lookup.checks == []


def test_settled_line_names_the_slowest_check_with_queued_and_running_seconds():
    lookup = RecordingLookup({MACOS_RUN_ID: MACOS_RUN})
    statuses = [ci_status(ci_check("macos-tests", "pending")), ci_status(ci_check("macos-tests", "pass"))]

    lines, result = wait_through(statuses, lookup)

    assert lines[-1] == (
        "[Review Loop] CI wait settled after 15s: 1 passed, 0 failed, 0 other; "
        "slowest check 'macos-tests' queued 790s, ran 503s."
    )
    assert lookup.checks == [ci_check("macos-tests", "pass")]
    assert set(result.as_record()) == {"state", "budget_seconds", "waited_seconds", "pending_checks"}


def test_stopped_on_a_failure_line_names_the_check_that_finished_in_the_last_poll():
    lookup = RecordingLookup({MACOS_RUN_ID: MACOS_RUN, LINT_RUN_ID: LINT_RUN})
    statuses = [
        ci_status(ci_check("lint", "pending", LINT_RUN_ID), ci_check("macos-tests", "pending")),
        ci_status(ci_check("lint", "fail", LINT_RUN_ID), ci_check("macos-tests", "pending")),
    ]

    lines, result = wait_through(statuses, lookup)

    assert lines[-1] == (
        "[Review Loop] CI wait stopped on a failure after 15s: 0 passed, 1 failed, 1 still pending, 0 other; "
        "slowest check 'lint' queued 5s, ran 40s."
    )
    assert lookup.looked_up_names == ["lint"]
    assert result.pending_checks == ("macos-tests",)


def test_budget_spent_line_is_unchanged_and_makes_no_lookup_after_an_earlier_check_finished():
    lookup = RecordingLookup({MACOS_RUN_ID: MACOS_RUN, LINT_RUN_ID: LINT_RUN})
    statuses = [
        ci_status(ci_check("lint", "pending", LINT_RUN_ID), ci_check("macos-tests", "pending")),
        ci_status(ci_check("lint", "pass", LINT_RUN_ID), ci_check("macos-tests", "pending")),
    ]

    lines, result = wait_through(statuses, lookup, budget_seconds=20.0)

    assert lines[-1] == "[Review Loop] CI wait budget of 20s spent: 1 check(s) still pending (macos-tests)."
    assert lookup.checks == []
    assert result.exhausted is True


def test_settled_line_names_the_slower_of_two_checks_that_finish_in_the_same_poll():
    lookup = RecordingLookup({MACOS_RUN_ID: MACOS_RUN, LINT_RUN_ID: LINT_RUN})
    statuses = [
        ci_status(ci_check("lint", "pending", LINT_RUN_ID), ci_check("macos-tests", "pending")),
        ci_status(ci_check("lint", "pass", LINT_RUN_ID), ci_check("macos-tests", "pass")),
    ]

    lines, _ = wait_through(statuses, lookup)

    assert lines[-1] == f"[Review Loop] CI wait settled after 15s: 2 passed, 0 failed, 0 other{MACOS_SUFFIX}."
    assert lookup.looked_up_names == ["lint", "macos-tests"]


def test_settled_line_considers_only_the_checks_of_the_last_finishing_poll():
    lookup = RecordingLookup({MACOS_RUN_ID: MACOS_RUN, LINT_RUN_ID: LINT_RUN})
    macos_passed = ci_check("macos-tests", "pass")
    statuses = [
        ci_status(ci_check("macos-tests", "pending"), ci_check("lint", "pending", LINT_RUN_ID)),
        ci_status(macos_passed, ci_check("lint", "pending", LINT_RUN_ID)),
        ci_status(macos_passed, ci_check("lint", "pending", LINT_RUN_ID)),
        ci_status(macos_passed, ci_check("lint", "pass", LINT_RUN_ID)),
    ]

    lines, _ = wait_through(statuses, lookup)

    assert lines[-1] == (
        "[Review Loop] CI wait settled after 45s: 2 passed, 0 failed, 0 other; slowest check 'lint' queued 5s, ran 40s."
    )
    assert lookup.looked_up_names == ["lint"]


@pytest.mark.parametrize(
    "check_timing",
    [
        pytest.param(None, id="no-lookup"),
        pytest.param(RecordingLookup({}), id="lookup-returns-none"),
        pytest.param(RecordingLookup({MACOS_RUN_ID: LINT_RUN}), id="run-without-the-job"),
    ],
)
def test_settled_line_is_unchanged_without_a_usable_timing(check_timing):
    statuses = [ci_status(ci_check("macos-tests", "pending")), ci_status(ci_check("macos-tests", "pass"))]

    lines, result = wait_through(statuses, check_timing)

    assert lines[-1] == SETTLED_LINE_WITHOUT_SUFFIX
    assert result == CiWaitResult(False, 15.0, 600.0, ())


def test_settled_line_is_unchanged_when_the_final_status_lists_no_checks():
    lookup = RecordingLookup({MACOS_RUN_ID: MACOS_RUN})
    counts_only = {"source": "github_cli", "pending": 0, "failed": 0, "passed": 1, "all_passed": True, "total": 1}

    lines, _ = wait_through([ci_status(ci_check("macos-tests", "pending")), counts_only], lookup)

    assert lines[-1] == SETTLED_LINE_WITHOUT_SUFFIX
    assert lookup.checks == []


def test_a_wait_that_never_tracked_a_pending_check_writes_no_line_and_makes_no_lookup():
    lookup = RecordingLookup({MACOS_RUN_ID: MACOS_RUN})

    lines, _ = wait_through([ci_status(ci_check("macos-tests", "pass"))], lookup)

    assert lines == []
    assert lookup.checks == []
