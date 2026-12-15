from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import run_review_loop
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review.head_test_evidence import (
    TEST_SOURCE_CI_HEAD,
    TEST_SOURCE_REVIEW_LOCAL,
    TEST_SOURCE_STAGE_3,
    HeadEvidenceDecisionInput,
    choose_evidence,
)

from tests.flow.github.fake_github import FakeGitHub
from tests.review_fakes import FakeEnsemble, install_fake_reviewers, objecting_reviewer
from tests.test_review_ci_wait import EXEC_TARGET, PASSED, CallRecorder, FakeTime, _context, _github, _probe
from tests.test_review_ci_wait_loop import _patch_loop_env

UNMEASURED = TestMeasurement(None, None, None, None, 127, "host suite not run in this test", "")
PENDING_PROBE = _probe(("unit", "pending"))
UNMARKED_STAGE_3 = {"test_pass_rate": 1.0, "exit_code": 0}
PendingCiLoop = Callable[[Path, FakeTime, FakeGitHub, float, CallRecorder], dict]


def _no_dispositions_resolver(target, iteration, findings, action_ids, rejected_findings):
    del iteration, findings, action_ids, rejected_findings
    return {"dispositions": [], "head_sha": target.head_sha, "pushed": False}


@pytest.fixture
def pending_ci_loop(monkeypatch: pytest.MonkeyPatch) -> PendingCiLoop:
    def run(tmp_path: Path, fake: FakeTime, github: FakeGitHub, ci_wait_budget: float, host_run: CallRecorder) -> dict:
        monkeypatch.setattr(local_tests, "run_measurement", host_run)
        install_fake_reviewers(monkeypatch)
        _patch_loop_env(monkeypatch)
        return run_review_loop(
            _context(tmp_path, UNMARKED_STAGE_3),
            target=EXEC_TARGET,
            max_iterations=1,
            ensemble_size=1,
            auto_pr=False,
            run_ensemble_fn=FakeEnsemble([objecting_reviewer(1)]),
            run_resolver_fn=_no_dispositions_resolver,
            clock=fake.clock,
            sleep=fake.sleep,
            github=github,
            ci_wait_budget=ci_wait_budget,
        )

    return run


def test_pending_github_ci_is_waited_on_instead_of_preempting_with_a_host_run(
    tmp_path: Path, pending_ci_loop: PendingCiLoop
) -> None:
    fake = FakeTime()
    host_run = CallRecorder(default=UNMEASURED)
    res = pending_ci_loop(tmp_path, fake, _github(PENDING_PROBE, PASSED, head_sha="stage3-head"), 600.0, host_run)

    assert fake.sleeps == [15.0]
    assert host_run.call_count == 0
    assert res["ci_checks"]["test_source"] == TEST_SOURCE_CI_HEAD
    assert res["ci_checks"]["all_passed"] is True


def test_host_run_fires_once_the_bounded_wait_spent_its_budget(tmp_path: Path, pending_ci_loop: PendingCiLoop) -> None:
    fake = FakeTime()
    host_run = CallRecorder(default=UNMEASURED)
    res = pending_ci_loop(tmp_path, fake, _github(PENDING_PROBE, head_sha="stage3-head"), 30.0, host_run)

    assert sum(fake.sleeps) == 30.0
    assert host_run.call_count == 1
    assert res["ci_checks"]["ci_wait_exhausted"] is True
    assert res["ci_checks"]["test_source"] == TEST_SOURCE_REVIEW_LOCAL
    assert res["tests_failed"] is False


def _pending_decision(**overrides) -> str:
    ci_status = {"source": "github_cli", "pending": 1, "failed": 0, "all_passed": False, **overrides}
    return choose_evidence(
        HeadEvidenceDecisionInput(
            ci_status=ci_status,
            stage_3_evidence=(None, False),
            stage_3_head="",
            current_head="head-a",
            pr_head_sha="head-a",
        )
    )


def test_a_pending_ci_head_does_not_force_the_host_run_while_ci_can_still_decide() -> None:
    assert _pending_decision() == TEST_SOURCE_STAGE_3


def test_a_pending_ci_head_with_a_spent_wait_bound_forces_the_host_run() -> None:
    assert _pending_decision(ci_wait_exhausted=True) == TEST_SOURCE_REVIEW_LOCAL


def test_a_failed_check_forces_the_host_run_despite_other_pending_checks() -> None:
    assert _pending_decision(failed=1) == TEST_SOURCE_REVIEW_LOCAL


def test_a_pending_head_on_a_different_pr_head_still_forces_the_host_run() -> None:
    decision = choose_evidence(
        HeadEvidenceDecisionInput(
            ci_status={"source": "github_cli", "pending": 1, "failed": 0, "all_passed": False},
            stage_3_evidence=(None, False),
            stage_3_head="",
            current_head="head-a",
            pr_head_sha="head-b",
        )
    )
    assert decision == TEST_SOURCE_REVIEW_LOCAL


def test_a_passing_ci_head_stays_strict_about_pending_checks() -> None:
    passing = {"source": "github_cli", "pending": 1, "failed": 0, "all_passed": True}
    settled = choose_evidence(
        HeadEvidenceDecisionInput(
            ci_status={**passing, "pending": 0},
            stage_3_evidence=(None, False),
            stage_3_head="",
            current_head="head-a",
            pr_head_sha="head-a",
        )
    )
    assert settled == TEST_SOURCE_CI_HEAD
