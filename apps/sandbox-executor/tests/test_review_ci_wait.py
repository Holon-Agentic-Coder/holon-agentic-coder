from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor import review_target
from sandbox_executor.budgets import (
    DEFAULT_REVIEW_CI_WAIT_SECONDS,
    ENV_REVIEW_CI_WAIT,
    resolve_review_ci_wait_seconds,
)
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus, run_review_loop, run_review_stage
from sandbox_executor.flow.github.ci_policy import CORE_WORKFLOWS_PENDING_CHECK_NAME, summarise_ci_checks
from sandbox_executor.flow.github.ci_wait import (
    CI_WAIT_POLL_CEILING_SECONDS,
    CiWaitPolicy,
    wait_for_pending_ci,
)
from sandbox_executor.flow.review import loop as loop_module
from sandbox_executor.flow.review import loop_finalize
from sandbox_executor.flow.review.ci_outcome import NO_BLOCKER_RECORDED, describe_ci_outcome, gate_ci_flags
from sandbox_executor.flow.stages import review as review_stage
from sandbox_executor.review_target import DiffVerdict

from tests.flow.github.fake_github import FakeGitHub, checks_for, view_for
from tests.review_fakes import FakeEnsemble, install_fake_reviewers

EXEC_TARGET = "I-100-intent/P-200-plan/E-300-exec/_"
CLEAN_MERGE = {"is_dirty": False, "merge_state_status": "CLEAN", "mergeable": "MERGEABLE"}
PENDING = {
    "source": "github_cli",
    "pending": 1,
    "failed": 0,
    "passed": 0,
    "all_passed": False,
    "total": 1,
    "checks": [{"name": "macos-tests", "bucket": "pending", "state": "QUEUED"}],
}
PASSED = {"source": "github_cli", "pending": 0, "failed": 0, "passed": 1, "all_passed": True, "total": 1}
FAILED_CHECK = {
    "source": "github_cli",
    "pending": 0,
    "failed": 1,
    "passed": 0,
    "all_passed": False,
    "total": 1,
    "checks": [{"name": "lint", "bucket": "fail", "state": "FAILURE"}],
}


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class RecordingContext:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def log(self, message: str) -> None:
        self.lines.append(message)


class CallRecorder:
    def __init__(self, *results: object, default: object = None) -> None:
        self._results = list(results)
        self._default = default
        self.calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    @property
    def call_count(self) -> int:
        return len(self.calls)

    def __call__(self, *args: object, **kwargs: object) -> object:
        self.calls.append((args, kwargs))
        if self._results:
            return self._results.pop(0)
        return dict(self._default) if isinstance(self._default, dict) else self._default


def git_result(returncode: int = 0, stdout: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout)


def _context(tmp_path: Path, payload: dict | None = None) -> FlowContext:
    (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True, exist_ok=True)
    ctx = FlowContext(
        repo_dir=str(tmp_path), execution_branch=EXEC_TARGET, agent="fake-agent", model="fake-model", token_reduce=False
    )
    ctx.stage_results["execute"] = StageResult(
        stage=FlowStage.EXECUTE,
        status=StageStatus.SUCCESS,
        payload=payload or {"head_sha": "stage3-head", "test_pass_rate": 1.0, "exit_code": 0},
    )
    return ctx


def _github(*probes: dict, merge: dict = CLEAN_MERGE, head_sha: str | None = None) -> FakeGitHub:
    return FakeGitHub(
        checks_sequence=[checks_for(probe) for probe in probes], standing_view=view_for(merge), head_sha=head_sha
    )


def _missing_ref_repo(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)


def _probe(*buckets: tuple[str, str]) -> dict:
    checks = [{"name": name, "bucket": bucket, "state": bucket.upper()} for name, bucket in buckets]
    count = {b: sum(1 for _, bucket in buckets if bucket == b) for b in ("pass", "fail", "pending")}
    return {
        "source": "github_cli",
        "pending": count["pending"],
        "failed": count["fail"],
        "passed": count["pass"],
        "all_passed": count["pass"] == len(buckets),
        "total": len(buckets),
        "checks": checks,
    }


def _run_loop(tmp_path: Path, monkeypatch, probes: list[dict], fake: FakeTime, payload: dict | None = None, **kwargs):
    head_sha = kwargs.pop("head_sha", None)
    install_fake_reviewers(monkeypatch)
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    monkeypatch.setattr(loop_finalize, "_resolve_review_commit", lambda *_args, **_kwargs: "abc1234")
    monkeypatch.setattr(review_target, "verify_review_diff", lambda *_args, **_kwargs: (DiffVerdict.VERIFIED, "1 path"))
    return run_review_loop(
        _context(tmp_path, payload),
        target=EXEC_TARGET,
        max_iterations=2,
        ensemble_size=3,
        auto_pr=False,
        run_ensemble_fn=FakeEnsemble(),
        clock=fake.clock,
        sleep=fake.sleep,
        github=_github(*probes, head_sha=head_sha),
        **kwargs,
    )


def test_back_off_grows_to_its_ceiling_and_no_further():
    assert CI_WAIT_POLL_CEILING_SECONDS == 15.0
    fake_small = FakeTime()
    policy_small = CiWaitPolicy(50.0, 3.0, CI_WAIT_POLL_CEILING_SECONDS, clock=fake_small.clock, sleep=fake_small.sleep)
    status, result = wait_for_pending_ci(RecordingContext(), CallRecorder(default=PENDING), dict(PENDING), policy_small)

    assert fake_small.sleeps == [3.0, 6.0, 12.0, 15.0, 14.0]
    assert result.exhausted is True
    assert result.waited_seconds == 50.0
    assert status["pending"] == 1

    fake_default = FakeTime()
    policy_default = CiWaitPolicy(
        50.0, 15.0, CI_WAIT_POLL_CEILING_SECONDS, clock=fake_default.clock, sleep=fake_default.sleep
    )
    wait_for_pending_ci(RecordingContext(), CallRecorder(default=PENDING), dict(PENDING), policy_default)
    assert fake_default.sleeps == [15.0, 15.0, 15.0, 5.0]

    fake_clamped = FakeTime()
    policy_clamped = CiWaitPolicy(
        35.0, 30.0, CI_WAIT_POLL_CEILING_SECONDS, clock=fake_clamped.clock, sleep=fake_clamped.sleep
    )
    wait_for_pending_ci(RecordingContext(), CallRecorder(default=PENDING), dict(PENDING), policy_clamped)
    assert fake_clamped.sleeps == [15.0, 15.0, 5.0]


@pytest.mark.parametrize(
    ("poll_interval", "ceiling", "second_sleep"),
    [
        (5.0, CI_WAIT_POLL_CEILING_SECONDS, 10.0),
        (10.0, CI_WAIT_POLL_CEILING_SECONDS, 15.0),
        (15.0, CI_WAIT_POLL_CEILING_SECONDS, 15.0),
        (120.0, CI_WAIT_POLL_CEILING_SECONDS, 15.0),
        (500.0, 120.0, 120.0),
    ],
)
def test_each_poll_doubles_the_interval_up_to_the_ceiling(poll_interval, ceiling, second_sleep):
    fake = FakeTime()
    policy = CiWaitPolicy(1800.0, poll_interval, ceiling, clock=fake.clock, sleep=fake.sleep)
    wait_for_pending_ci(RecordingContext(), CallRecorder(dict(PENDING), dict(PASSED)), dict(PENDING), policy)
    assert fake.sleeps == [min(poll_interval, ceiling), second_sleep]


def test_wait_ends_as_soon_as_nothing_is_pending():
    fake = FakeTime()
    probe = CallRecorder(dict(PENDING), dict(PASSED))
    policy = CiWaitPolicy(1800.0, 15.0, clock=fake.clock, sleep=fake.sleep)
    status, result = wait_for_pending_ci(RecordingContext(), probe, dict(PENDING), policy)

    assert fake.sleeps == [15.0, 15.0]
    assert status["all_passed"] is True
    assert result.exhausted is False


@pytest.mark.parametrize("raw", ["abc", "-5", "0", "nan", "inf", "1e308"])
def test_invalid_wait_budget_falls_back_with_a_warning_naming_only_the_variable(raw, caplog):
    with caplog.at_level(logging.WARNING, logger="sandbox_executor.budgets"):
        seconds = resolve_review_ci_wait_seconds({ENV_REVIEW_CI_WAIT: raw})

    assert seconds == DEFAULT_REVIEW_CI_WAIT_SECONDS == 1800.0
    assert ENV_REVIEW_CI_WAIT in caplog.text
    assert raw == "0" or raw not in caplog.text


def test_wait_budget_environment_override_and_default():
    assert resolve_review_ci_wait_seconds({ENV_REVIEW_CI_WAIT: "900"}) == 900.0
    assert resolve_review_ci_wait_seconds({}) == 1800.0


def test_pending_outcome_names_the_checks_and_the_budget_and_says_no_test_failed():
    wait = {"state": "pending", "budget_seconds": 1800.0, "waited_seconds": 1800.0, "pending_checks": ["macos", "lint"]}
    message = describe_ci_outcome(dict(PENDING), wait, False)

    assert "CI still pending after the wait budget" in message
    assert "macos, lint" in message
    assert "1800 s" in message
    assert "no test failed" in message
    assert "test suite reported failures" not in message


def test_failed_outcome_names_every_failed_check():
    status = {
        "source": "github_cli",
        "failed": 2,
        "pending": 0,
        "checks": [
            {"name": "lint", "bucket": "fail", "state": "FAILURE"},
            {"name": "unit", "bucket": "fail", "state": "FAILURE"},
            {"name": "docs", "bucket": "pass", "state": "SUCCESS"},
        ],
    }

    assert describe_ci_outcome(status, None, False) == "Autonomous review consensus failed: CI failed: lint, unit."


def test_old_phrase_only_when_tests_really_failed_and_neutral_otherwise():
    local = {"source": "local_tests", "failed": 1, "checks": [{"name": "local_tests", "bucket": "fail"}]}

    assert "test suite reported failures" in describe_ci_outcome(local, None, True)
    assert describe_ci_outcome(dict(PASSED), None, False) == NO_BLOCKER_RECORDED
    assert "test suite reported failures" not in NO_BLOCKER_RECORDED


def test_stage_error_reports_pending_after_the_wait_budget(tmp_path, monkeypatch):
    ctx = _context(tmp_path)
    loop_res = {
        "consensus": {"approved": False, "status": "rejected"},
        "mergeability": {"is_dirty": False},
        "ci_checks": dict(PENDING),
        "ci_wait": {"state": "pending", "budget_seconds": 1800.0, "waited_seconds": 1800.0, "pending_checks": ["x"]},
        "tests_failed": False,
    }
    monkeypatch.setattr(review_stage, "run_git", lambda *_args, **_kwargs: git_result(0, ""))
    monkeypatch.setattr(review_stage, "_checkout_execution_branch", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(review_stage, "at_stage_boundary", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(loop_module, "run_review_loop", lambda *_args, **_kwargs: loop_res)

    result = run_review_stage(ctx)

    assert result.status == StageStatus.FAILED
    assert "CI still pending after the wait budget" in result.error
    assert "test suite reported failures" not in result.error


def test_wait_stops_at_once_when_a_check_has_already_failed():
    fake = FakeTime()
    probe = CallRecorder(default=PENDING)
    mixed = {**PENDING, "failed": 1}
    policy = CiWaitPolicy(1800.0, 15.0, clock=fake.clock, sleep=fake.sleep)
    status, result = wait_for_pending_ci(RecordingContext(), probe, mixed, policy)

    assert fake.sleeps == []
    assert probe.call_count == 0
    assert status["failed"] == 1
    assert result.exhausted is False


def test_pending_from_a_source_that_is_not_waited_on_is_not_a_missing_blocker():
    status = {**PENDING, "source": "other"}

    message = describe_ci_outcome(status, None, False)
    assert "CI still pending and not waited for: macos-tests" in message
    assert message != NO_BLOCKER_RECORDED


def test_wait_logs_a_start_line_each_finished_check_and_one_summary_but_nothing_for_unchanged_polls():
    fake = FakeTime()
    context = RecordingContext()
    start = _probe(("lint", "pending"), ("unit", "pending"), ("docs", "pending"))
    probes = [
        _probe(("lint", "pending"), ("unit", "pending"), ("docs", "pending")),
        _probe(("lint", "pass"), ("unit", "pending"), ("docs", "pending")),
        _probe(("lint", "pass"), ("unit", "pass"), ("docs", "skipping")),
    ]
    policy = CiWaitPolicy(1800.0, 15.0, clock=fake.clock, sleep=fake.sleep)
    status, result = wait_for_pending_ci(context, CallRecorder(*probes), start, policy)

    assert result.exhausted is False and status["pending"] == 0
    assert context.lines == [
        "[Review Loop] Tracking 3 GitHub CI check(s): 3 pending (budget 1800s).",
        "[Review Loop] CI check 'lint' finished: pass (2 pending).",
        "[Review Loop] CI check 'unit' finished: pass (0 pending).",
        "[Review Loop] CI check 'docs' finished: skipping (0 pending).",
        "[Review Loop] CI wait settled after 45s: 2 passed, 0 failed, 1 other.",
    ]
    assert not any("Waiting for" in line for line in context.lines)


def test_wait_past_its_deadline_logs_one_start_line_and_one_budget_summary_naming_the_pending_checks():
    fake = FakeTime()
    context = RecordingContext()
    pending = _probe(("lint", "pass"), ("macos-tests", "pending"))
    policy = CiWaitPolicy(100.0, 15.0, clock=fake.clock, sleep=fake.sleep)
    _, result = wait_for_pending_ci(context, CallRecorder(default=pending), dict(pending), policy)

    assert result.exhausted is True
    assert context.lines == [
        "[Review Loop] Tracking 2 GitHub CI check(s): 1 pending (budget 100s).",
        "[Review Loop] CI wait budget of 100s spent: 1 check(s) still pending (macos-tests).",
    ]


def test_wait_stopped_on_a_failure_reports_the_checks_still_pending():
    fake = FakeTime()
    context = RecordingContext()
    start = {"source": "github_cli", "pending": 3, "failed": 0, "passed": 0, "total": 3}
    probes = [dict(start, pending=2, failed=1)]
    policy = CiWaitPolicy(1800.0, 15.0, clock=fake.clock, sleep=fake.sleep)
    wait_for_pending_ci(context, CallRecorder(*probes), start, policy)

    assert (
        context.lines[-1]
        == "[Review Loop] CI wait stopped on a failure after 15s: 0 passed, 1 failed, 2 still pending, 0 other."
    )


def test_wait_without_check_names_logs_the_pending_count_change():
    fake = FakeTime()
    context = RecordingContext()
    start = {"source": "github_cli", "pending": 2, "failed": 0, "passed": 0, "total": 2}
    probes = [dict(start, pending=1, passed=1), dict(start, pending=0, passed=2)]
    policy = CiWaitPolicy(1800.0, 15.0, clock=fake.clock, sleep=fake.sleep)
    wait_for_pending_ci(context, CallRecorder(*probes), start, policy)

    assert context.lines[1:] == [
        "[Review Loop] CI checks pending: 2 -> 1.",
        "[Review Loop] CI checks pending: 1 -> 0.",
        "[Review Loop] CI wait settled after 30s: 2 passed, 0 failed, 0 other.",
    ]


CODEQL_CHECKS = [
    {"name": "CodeQL", "workflow": "", "bucket": "pass", "state": "SUCCESS"},
    {"name": "Analyze (actions)", "workflow": "CodeQL", "bucket": "pass", "state": "SUCCESS"},
    {"name": "Analyze (python)", "workflow": "CodeQL", "bucket": "pass", "state": "SUCCESS"},
]
CORE_UNIT_CHECK = {"name": "unit", "workflow": "Test - Unit", "bucket": "pass", "state": "SUCCESS"}


def _codeql_only_status() -> dict:
    return summarise_ci_checks([dict(c) for c in CODEQL_CHECKS])


def test_codeql_only_status_stays_pending_until_core_checks_arrive():
    fake = FakeTime()
    context = RecordingContext()
    core_arrived = summarise_ci_checks([*(dict(c) for c in CODEQL_CHECKS), dict(CORE_UNIT_CHECK)])
    probe = CallRecorder(_codeql_only_status(), _codeql_only_status(), core_arrived)
    policy = CiWaitPolicy(1800.0, 15.0, clock=fake.clock, sleep=fake.sleep)
    start = _codeql_only_status()
    status, result = wait_for_pending_ci(context, probe, start, policy)

    assert start["all_passed"] is False
    assert probe.call_count == 3
    assert status["all_passed"] is True
    assert result.exhausted is False
    assert any(CORE_WORKFLOWS_PENDING_CHECK_NAME in line for line in context.lines)


def test_exhausted_wait_on_codeql_only_names_the_core_workflows_as_pending():
    fake = FakeTime()
    policy = CiWaitPolicy(60.0, 15.0, clock=fake.clock, sleep=fake.sleep)
    status, result = wait_for_pending_ci(
        RecordingContext(), CallRecorder(default=_codeql_only_status()), _codeql_only_status(), policy
    )

    assert result.exhausted is True
    assert status["all_passed"] is False
    assert result.as_record()["pending_checks"] == [CORE_WORKFLOWS_PENDING_CHECK_NAME]
    assert gate_ci_flags(status, False) == (None, False)


def test_review_loop_never_approves_on_codeql_only_checks(tmp_path, monkeypatch):
    fake = FakeTime()
    codeql_only = {"source": "github_cli", "checks": CODEQL_CHECKS}
    res = _run_loop(tmp_path, monkeypatch, [codeql_only], fake, ci_wait_budget=100.0)

    assert res["consensus"]["approved"] is False
    assert res["ci_checks"]["all_passed"] is False
    assert res["ci_checks"]["core_checks_registered"] is False
    assert res["tests_failed"] is False
    assert not any(finding.startswith("FIND-CI") for finding in res["findings"])
    assert res["ci_wait"]["state"] == "pending"
    assert res["ci_wait"]["pending_checks"] == [CORE_WORKFLOWS_PENDING_CHECK_NAME]
