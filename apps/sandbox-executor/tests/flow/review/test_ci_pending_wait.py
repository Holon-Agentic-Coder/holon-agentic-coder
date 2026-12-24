from __future__ import annotations

import dataclasses
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.budgets import StageTimer
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import run_review_loop
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs
from sandbox_executor.flow.review.head_test_evidence import (
    TEST_SOURCE_CI_HEAD,
    TEST_SOURCE_REVIEW_LOCAL,
    TEST_SOURCE_STAGE_3,
    HeadEvidenceDecisionInput,
    choose_evidence,
)
from sandbox_executor.flow.review.loop import _pending_ci_settling_seams, _PendingCiSettlingSeams
from sandbox_executor.github_rate_limit_wait import rate_limit_wait_bound

from tests.flow.github.fake_github import FakeGitHub
from tests.review_fakes import FakeEnsemble, install_fake_reviewers, objecting_reviewer
from tests.test_review_ci_wait import EXEC_TARGET, PASSED, CallRecorder, FakeTime, _context, _probe
from tests.test_review_ci_wait_loop import _patch_loop_env

UNMEASURED = TestMeasurement(None, None, None, None, 127, "host suite not run in this test", "")
PENDING_PROBE = _probe(("unit", "pending"))
UNMARKED_STAGE_3 = {"test_pass_rate": 1.0, "exit_code": 0}
DIRTY_MERGE = {"is_dirty": True, "mergeable": "CONFLICTING"}
PendingCiLoop = Callable[[Path, FakeTime, list[dict], float, CallRecorder], dict]


@pytest.fixture
def pending_ci_loop(monkeypatch: pytest.MonkeyPatch) -> PendingCiLoop:
    def run(tmp_path: Path, fake: FakeTime, probes: list[dict], ci_wait_budget: float, host_run: CallRecorder) -> dict:
        monkeypatch.setattr(local_tests, "run_measurement", host_run)
        install_fake_reviewers(monkeypatch)
        _patch_loop_env(monkeypatch)
        return run_review_loop(
            _context(tmp_path, UNMARKED_STAGE_3),
            target=EXEC_TARGET,
            max_iterations=1,
            ensemble_size=1,
            auto_pr=False,
            run_ensemble_fn=FakeEnsemble(),
            clock=fake.clock,
            sleep=fake.sleep,
            github=FakeGitHub(probes=probes, merge=DIRTY_MERGE, head_sha="stage3-head"),
            ci_wait_budget=ci_wait_budget,
        )

    return run


def test_pending_github_ci_is_waited_on_instead_of_preempting_with_a_host_run(
    tmp_path: Path, pending_ci_loop: PendingCiLoop
) -> None:
    fake = FakeTime()
    host_run = CallRecorder(default=UNMEASURED)
    res = pending_ci_loop(tmp_path, fake, [PENDING_PROBE, PASSED], 600.0, host_run)

    assert fake.sleeps == [15.0]
    assert host_run.call_count == 0
    assert res["ci_checks"]["test_source"] == TEST_SOURCE_CI_HEAD
    assert res["ci_checks"]["all_passed"] is True


def test_host_run_fires_once_the_bounded_wait_spent_its_budget(tmp_path: Path, pending_ci_loop: PendingCiLoop) -> None:
    fake = FakeTime()
    host_run = CallRecorder(default=UNMEASURED)
    res = pending_ci_loop(tmp_path, fake, [PENDING_PROBE], 30.0, host_run)

    assert sum(fake.sleeps) == 30.0
    assert host_run.call_count == 1
    assert res["ci_checks"]["ci_wait_exhausted"] is True
    assert res["ci_checks"]["test_source"] == TEST_SOURCE_REVIEW_LOCAL
    assert res["tests_failed"] is False


class _SteppingHead:
    def __init__(self, heads: list[str]) -> None:
        self._heads = list(heads)

    def __call__(self, *args: object, **kwargs: object) -> str:
        head = self._heads[0]
        if len(self._heads) > 1:
            self._heads.pop(0)
        return head


def _dirty_pending_ci_seams(
    tmp_path: Path, fake: FakeTime, *, pr_heads: list[str], review_heads: list[str]
) -> _PendingCiSettlingSeams:
    inputs = CiInspectionInputs(
        repo_dir=str(tmp_path),
        review_target=EXEC_TARGET,
        proxy_env={},
        github=SimpleNamespace(pr_head_sha=_SteppingHead(pr_heads)),
        test_gate=SimpleNamespace(_tester=SimpleNamespace(_head=_SteppingHead(review_heads))),
        ci_policy=CiWaitPolicy(30.0, 15.0, clock=fake.clock, sleep=fake.sleep),
        probe_ci=CallRecorder(default=PENDING_PROBE),
        wait_registration=lambda *args, **kwargs: None,
        pr_allowed=False,
        ci_registration_timeout=None,
        ci_poll_interval=15.0,
        clock=fake.clock,
        sleep=fake.sleep,
        is_dirty=True,
    )
    return _pending_ci_settling_seams(inputs, _context(tmp_path, UNMARKED_STAGE_3))


def test_a_spent_bound_is_still_marked_on_every_later_inspection_of_that_head(tmp_path: Path) -> None:
    fake = FakeTime()
    seams = _dirty_pending_ci_seams(tmp_path, fake, pr_heads=["head-a"], review_heads=["head-a"])

    assert seams.probe_ci()["ci_wait_exhausted"] is True
    assert seams.probe_ci()["ci_wait_exhausted"] is True
    assert sum(fake.sleeps) == 30.0


def test_a_spent_wait_bound_earns_no_free_pass_for_the_next_head(tmp_path: Path) -> None:
    fake = FakeTime()
    seams = _dirty_pending_ci_seams(tmp_path, fake, pr_heads=["head-a", "head-b"], review_heads=["head-a", "head-b"])

    assert seams.probe_ci()["ci_wait_exhausted"] is True
    seams.probe_ci()

    # why: the spent bound belongs to head-a, so head-b still polls out its own 30s budget instead of being stamped.
    assert sum(fake.sleeps) == 60.0


def test_the_loop_seam_settle_wait_is_marked_while_running_and_credited_once(tmp_path: Path) -> None:
    fake = FakeTime()
    timer = StageTimer("review", 600.0, clock=fake.clock)
    left_while_waiting: list[float | None] = []
    sleep_on_the_fake_clock = fake.sleep

    def sleep(seconds: float) -> None:
        sleep_on_the_fake_clock(seconds)
        left_while_waiting.append(timer.remaining())

    fake.sleep = sleep
    seams = _dirty_pending_ci_seams(tmp_path, fake, pr_heads=["head-a"], review_heads=["head-a"])
    iteration_seams = dataclasses.replace(seams, iteration_timer=timer)
    with rate_limit_wait_bound(lambda: timer.remaining_capped(3600.0), credit_timer=timer, credits_ci_wait=True):
        assert iteration_seams.probe_ci()["ci_wait_exhausted"] is True
    assert left_while_waiting and set(left_while_waiting) == {600.0}
    assert timer.credited_seconds == 30.0
    assert timer.elapsed() == 0.0


def _objected_ci_loop_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_run: CallRecorder
) -> Callable[[FakeTime, list[dict], float], dict]:
    monkeypatch.setattr(local_tests, "run_measurement", host_run)
    install_fake_reviewers(monkeypatch)
    _patch_loop_env(monkeypatch)

    def run(fake: FakeTime, probes: list[dict], ci_wait_budget: float) -> dict:
        return run_review_loop(
            _context(tmp_path, UNMARKED_STAGE_3),
            target=EXEC_TARGET,
            max_iterations=1,
            ensemble_size=1,
            auto_pr=False,
            run_ensemble_fn=FakeEnsemble([objecting_reviewer(1)]),
            clock=fake.clock,
            sleep=fake.sleep,
            github=FakeGitHub(probes=probes, merge=DIRTY_MERGE, head_sha="stage3-head"),
            ci_wait_budget=ci_wait_budget,
        )

    return run


def test_a_pending_ci_head_on_an_objected_dirty_pr_is_waited_out_instead_of_running_the_host_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeTime()
    host_run = CallRecorder(default=UNMEASURED)
    res = _objected_ci_loop_runner(tmp_path, monkeypatch, host_run)(fake, [PENDING_PROBE, PASSED], 600.0)

    assert fake.sleeps == [15.0]
    assert host_run.call_count == 0
    assert res["ci_checks"]["test_source"] == TEST_SOURCE_CI_HEAD
    assert res["ci_checks"]["all_passed"] is True


def test_an_objected_iteration_falls_back_to_the_host_run_once_its_wait_bound_is_spent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeTime()
    host_run = CallRecorder(default=UNMEASURED)
    res = _objected_ci_loop_runner(tmp_path, monkeypatch, host_run)(fake, [PENDING_PROBE], 30.0)

    assert sum(fake.sleeps) == 30.0
    assert host_run.call_count == 1
    assert res["ci_checks"]["ci_wait_exhausted"] is True
    assert res["ci_checks"]["test_source"] == TEST_SOURCE_REVIEW_LOCAL


def _pending_decision(stage_3_evidence: tuple[float | None, bool] = (None, False), **overrides) -> str:
    ci_status = {"source": "github_cli", "pending": 1, "failed": 0, "all_passed": False, **overrides}
    return choose_evidence(
        HeadEvidenceDecisionInput(
            ci_status=ci_status,
            stage_3_evidence=stage_3_evidence,
            stage_3_head="head-a",
            current_head="head-a",
            pr_head_sha="head-a",
        )
    )


def test_a_pending_ci_head_keeps_measured_stage_3_evidence_while_ci_can_still_decide() -> None:
    assert _pending_decision((1.0, False)) == TEST_SOURCE_STAGE_3


def test_an_unmeasured_pending_ci_head_without_a_spent_bound_still_keeps_the_host_run() -> None:
    assert _pending_decision() == TEST_SOURCE_REVIEW_LOCAL


def test_a_pending_ci_head_with_a_spent_wait_bound_forces_the_host_run() -> None:
    assert _pending_decision(ci_wait_exhausted=True) == TEST_SOURCE_REVIEW_LOCAL


def test_a_spent_wait_bound_replaces_measured_stage_3_evidence_with_the_host_run() -> None:
    assert _pending_decision((1.0, False), ci_wait_exhausted=True) == TEST_SOURCE_REVIEW_LOCAL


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
