from __future__ import annotations

import shutil
from types import SimpleNamespace

import pytest
from sandbox_executor import review_target
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import run_review_loop
from sandbox_executor.flow.review import ensemble, local_tests, loop_finalize
from sandbox_executor.quota_park import read_quota_stop
from sandbox_executor.review_target import DiffVerdict

from tests.flow.github.fake_github import FakeGitHub
from tests.review_fakes import FakeEnsemble, clean_reviewer, failed_reviewers
from tests.test_review_ci_wait import CLEAN_MERGE, EXEC_TARGET, CallRecorder, FakeTime, _context

SPEND_LIMIT = "the reviewer exited with code 1 (quota: You've hit your monthly spend limit.)"
NAMED_RESET = "the reviewer exited with code 1 (quota (resets 2026-12-09T18:00Z): You've hit your usage limit.)"
PENDING_CI = {"source": "github_cli", "pending": 1, "failed": 0, "passed": 0, "total": 1, "all_passed": False}
NOT_MEASURED_STAGE3 = {"head_sha": "stage3-head", "test_pass_rate": None, "exit_code": 0}
QUOTA_LOG_LINE = (
    "[Review Loop] Every reviewer stopped on quota at iteration 1; "
    "ending the iteration without waiting for CI or measuring tests."
)


def _refuse_measurement(_workspace: str) -> TestMeasurement:
    raise AssertionError("local tests measured")


def _run_one_iteration(tmp_path, monkeypatch, reviewers, fake: FakeTime):
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    monkeypatch.setattr(loop_finalize, "_resolve_review_commit", lambda *_args, **_kwargs: "abc1234")
    monkeypatch.setattr(review_target, "verify_review_diff", lambda *_args, **_kwargs: (DiffVerdict.VERIFIED, "1 path"))
    ctx = _context(tmp_path, NOT_MEASURED_STAGE3)
    result = run_review_loop(
        ctx,
        target=EXEC_TARGET,
        max_iterations=1,
        ensemble_size=3,
        auto_pr=False,
        run_ensemble_fn=FakeEnsemble(reviewers),
        clock=fake.clock,
        sleep=fake.sleep,
        github=FakeGitHub(probes=[PENDING_CI, PENDING_CI, PENDING_CI], merge=CLEAN_MERGE, head_sha="stage3-head"),
    )
    return ctx, result


@pytest.mark.parametrize("reason", [SPEND_LIMIT, NAMED_RESET])
def test_fixture_reasons_are_read_as_quota_stops(reason):
    assert read_quota_stop(reason) is not None


@pytest.mark.parametrize("reason", [SPEND_LIMIT, NAMED_RESET])
def test_every_reviewer_on_quota_ends_iteration_without_ci_wait_or_tests(tmp_path, monkeypatch, reason):
    monkeypatch.setattr(local_tests, "run_measurement", _refuse_measurement)
    fake = FakeTime()

    ctx, result = _run_one_iteration(tmp_path, monkeypatch, failed_reviewers(1, 2, 3, reason=reason), fake)

    assert result["consensus"]["approved"] is False
    assert result["ensemble_verdict"] == "FAILED"
    assert result.get("error") is None
    assert fake.sleeps == []
    assert fake.now <= 60.0
    assert any(line.endswith(QUOTA_LOG_LINE) for line in ctx.logs)


def test_one_approved_reviewer_keeps_ci_and_test_evidence_path(tmp_path, monkeypatch):
    measurement = CallRecorder(default=TestMeasurement(None, None, None, None, 127, "not run", ""))
    monkeypatch.setattr(local_tests, "run_measurement", measurement)
    reviewers = [*failed_reviewers(1, 2, reason=SPEND_LIMIT), clean_reviewer(3)]

    ctx, _result = _run_one_iteration(tmp_path, monkeypatch, reviewers, FakeTime())

    assert measurement.call_count >= 1
    assert not any(line.endswith(QUOTA_LOG_LINE) for line in ctx.logs)


def test_non_quota_failure_is_not_treated_as_all_quota(tmp_path, monkeypatch):
    measurement = CallRecorder(default=TestMeasurement(None, None, None, None, 127, "not run", ""))
    monkeypatch.setattr(local_tests, "run_measurement", measurement)
    reviewers = [*failed_reviewers(1, 2, reason=SPEND_LIMIT), *failed_reviewers(3)]

    ctx, _result = _run_one_iteration(tmp_path, monkeypatch, reviewers, FakeTime())

    assert measurement.call_count >= 1
    assert not any(line.endswith(QUOTA_LOG_LINE) for line in ctx.logs)


def test_empty_or_shapeless_reviewers_are_not_quota_stopped():
    context = SimpleNamespace(log=CallRecorder())

    assert ensemble._quota_stopped(context, SimpleNamespace(reviewers=[], iteration=1)) is False
    assert ensemble._quota_stopped(context, SimpleNamespace(reviewers=[object()], iteration=1)) is False
    assert context.log.call_count == 0
