from __future__ import annotations

import shutil
from collections.abc import Callable
from typing import Any

import pytest
from sandbox_executor import review_target
from sandbox_executor.budgets import ENV_STAGE_BUDGET_MINUTES
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import run_review_loop
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy, CiWaitResult, settle_pending_ci, wait_for_pending_ci
from sandbox_executor.flow.review import ensemble as ensemble_module
from sandbox_executor.flow.review import local_tests, loop_finalize, loop_iteration, loop_runtime
from sandbox_executor.flow.review import loop as loop_module
from sandbox_executor.review_target import DiffVerdict

from tests.flow.github.fake_github import FakeGitHub
from tests.review_fakes import (
    FakeEnsemble,
    clean_reviewer,
    failed_reviewers,
    install_fake_reviewers,
    objecting_reviewer,
)
from tests.shallow_wrapper_helpers import ProcessResult, checked_git
from tests.test_review_ci_wait import (
    CLEAN_MERGE,
    EXEC_TARGET,
    FAILED_CHECK,
    PASSED,
    PENDING,
    CallRecorder,
    FakeTime,
    RecordingContext,
    _context,
    _probe,
    _run_loop,
)


def _patch_loop_env(
    monkeypatch: pytest.MonkeyPatch,
    commit: str = "abc1234",
    git_stdout: str | None = None,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    monkeypatch.setattr(loop_finalize, "_resolve_review_commit", lambda *_args, **_kwargs: commit)
    monkeypatch.setattr(review_target, "verify_review_diff", lambda *_args, **_kwargs: (DiffVerdict.VERIFIED, "1 path"))
    if git_stdout is not None:
        monkeypatch.setattr(local_tests, "run_git", lambda *_args, **_kwargs: ProcessResult(0, git_stdout))


def test_pending_checks_that_settle_reach_consensus_without_charging_the_iteration(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_STAGE_BUDGET_MINUTES["review_iteration"], "1")
    fake = FakeTime()
    res = _run_loop(
        tmp_path, monkeypatch, [PENDING, PENDING, PENDING, PENDING, PENDING, PASSED], fake, ci_wait_budget=600.0
    )

    assert fake.sleeps == [15.0, 15.0, 15.0, 15.0, 15.0]
    assert res["consensus"]["approved"] is True
    assert res["consensus"]["iterations"] == 1
    assert res["budget_breach"] is None
    assert "failed" not in res["iteration_summaries"][0]
    assert res["ci_wait"] is None


def test_exhausted_wait_reports_pending_never_failed_nor_all_passed(tmp_path, monkeypatch):
    fake = FakeTime()
    res = _run_loop(tmp_path, monkeypatch, [PENDING], fake, ci_wait_budget=100.0)

    assert res["consensus"]["approved"] is False
    assert res["ci_checks"]["all_passed"] is False
    assert res["tests_failed"] is False
    assert not any(finding.startswith("FIND-CI") for finding in res["findings"])
    assert res["ci_wait"] == {
        "state": "pending",
        "budget_seconds": 100.0,
        "waited_seconds": 200.0,
        "pending_checks": ["macos-tests"],
    }
    assert sum(fake.sleeps) == 200.0


def test_budget_already_spent_is_not_waited_out_again():
    fake = FakeTime()
    probe = CallRecorder(default=PENDING)
    status, waited = settle_pending_ci(RecordingContext(), probe, dict(PENDING), CiWaitPolicy(60.0, 15.0, 120.0), True)

    assert waited is None
    assert status["pending"] == 1
    assert probe.call_count == 0
    assert fake.sleeps == []


def test_wait_that_settles_into_a_failed_check_records_the_ci_finding(tmp_path, monkeypatch):
    res = _run_loop(tmp_path, monkeypatch, [PENDING, FAILED_CHECK], FakeTime(), ci_wait_budget=600.0)

    assert res["consensus"]["approved"] is False
    assert any(finding.startswith("FIND-CI") for finding in res["findings"])
    assert res["ci_wait"] is None
    assert res["ci_checks"]["failed"] == 1


def test_pending_checks_with_failed_local_tests_still_record_the_ci_finding(tmp_path, monkeypatch):
    res = _run_loop(
        tmp_path,
        monkeypatch,
        [PENDING],
        FakeTime(),
        payload={"head_sha": "stage3-head", "test_pass_rate": 0.5, "exit_code": 1},
        ci_wait_budget=30.0,
    )

    assert res["tests_failed"] is True
    assert res["consensus"]["approved"] is False
    assert any(finding.startswith("FIND-CI") for finding in res["findings"])
    assert res["ci_wait"]["state"] == "pending"


def test_stale_wait_record_is_cleared_when_a_later_probe_has_settled(tmp_path, monkeypatch):
    install_fake_reviewers(monkeypatch)
    fake = FakeTime()
    github = FakeGitHub(probes=[PENDING, PENDING, PENDING, PASSED], merge=CLEAN_MERGE)
    resolver = CallRecorder(default=ProcessResult())
    _patch_loop_env(monkeypatch)
    res = run_review_loop(
        _context(tmp_path, {"head_sha": "stage3-head", "test_pass_rate": 0.5, "exit_code": 1}),
        target=EXEC_TARGET,
        max_iterations=2,
        ensemble_size=1,
        auto_pr=False,
        run_ensemble_fn=FakeEnsemble([clean_reviewer(1)]),
        run_resolver_fn=resolver,
        clock=fake.clock,
        sleep=fake.sleep,
        github=github,
        ci_wait_budget=30.0,
    )

    assert res["total_iterations"] == 2
    assert res["ci_checks"]["pending"] == 0
    assert res["ci_wait"] is None


def test_stale_wait_record_is_cleared_when_a_later_iteration_takes_the_objected_fast_path(tmp_path, monkeypatch):
    install_fake_reviewers(monkeypatch)
    fake = FakeTime()
    github = FakeGitHub(probes=[PENDING, PENDING, PENDING, PASSED], merge=CLEAN_MERGE)
    rounds = iter([[clean_reviewer(1)], [objecting_reviewer(1)], [objecting_reviewer(1)]])
    _patch_loop_env(monkeypatch)
    res = run_review_loop(
        _context(tmp_path, {"head_sha": "stage3-head", "test_pass_rate": 0.5, "exit_code": 1}),
        target=EXEC_TARGET,
        max_iterations=2,
        ensemble_size=1,
        auto_pr=False,
        run_ensemble_fn=FakeEnsemble(lambda size: next(rounds)),
        run_resolver_fn=CallRecorder(default=ProcessResult()),
        clock=fake.clock,
        sleep=fake.sleep,
        github=github,
        ci_wait_budget=30.0,
    )

    assert res["total_iterations"] == 2
    assert res["ci_checks"]["pending"] == 0
    assert res["ci_wait"] is None


def test_spent_wait_is_cleared_when_the_resolver_pushes_a_new_head(tmp_path, monkeypatch):
    install_fake_reviewers(monkeypatch)
    fake = FakeTime()
    github = FakeGitHub(probes=[PENDING], merge=CLEAN_MERGE)
    resolver = CallRecorder(default={"dispositions": [], "head_sha": "newhead1", "pushed": True})
    _patch_loop_env(monkeypatch)
    run_review_loop(
        _context(tmp_path, {"head_sha": "stage3-head", "test_pass_rate": 0.5, "exit_code": 1}),
        target=EXEC_TARGET,
        max_iterations=2,
        ensemble_size=1,
        auto_pr=False,
        run_ensemble_fn=FakeEnsemble([clean_reviewer(1)]),
        run_resolver_fn=resolver,
        clock=fake.clock,
        sleep=fake.sleep,
        github=github,
        ci_wait_budget=30.0,
    )

    assert resolver.call_count >= 1
    assert sum(fake.sleeps) > 30.0


def test_pending_ci_settling_to_pass_overrides_stale_stage3_failure(tmp_path, monkeypatch):
    fake = FakeTime()
    res = _run_loop(
        tmp_path,
        monkeypatch,
        [PENDING, PASSED],
        fake,
        payload={"head_sha": "stage3-head", "test_pass_rate": 0.5, "exit_code": 1},
        head_sha="stage3-head",
        ci_wait_budget=600.0,
    )

    assert res["consensus"]["approved"] is True
    assert res["tests_failed"] is False
    assert res["findings"] == []
    assert res["ci_wait"] is None
    assert res["ci_checks"]["test_source"] == "ci_head"
    assert res["ci_checks"]["test_head_sha"] == "stage3-head"


def test_pending_ci_settling_on_moved_head_skips_local_tests_and_keeps_ci_head(tmp_path, monkeypatch):
    run = CallRecorder()
    monkeypatch.setattr(local_tests, "run_measurement", run)
    monkeypatch.setattr(local_tests, "run_git", lambda *_args, **_kwargs: ProcessResult(0, "moved\n"))
    fake = FakeTime()
    res = _run_loop(
        tmp_path,
        monkeypatch,
        [PENDING, PASSED],
        fake,
        payload={"head_sha": "stage3-head", "test_pass_rate": 1.0, "exit_code": 0},
        head_sha="moved",
        ci_wait_budget=600.0,
    )

    assert run.call_count == 0
    assert res["consensus"]["approved"] is True
    assert res["ci_checks"]["test_source"] == "ci_head"
    assert res["ci_checks"]["test_head_sha"] == "moved"


def test_ci_registration_runs_on_new_head_after_prior_iteration_local_failure(tmp_path, monkeypatch):
    install_fake_reviewers(monkeypatch)
    fake = FakeTime()
    local_only = {"source": "local_tests", "total": 1, "passed": 1, "failed": 0, "pending": 0, "all_passed": True}
    github = FakeGitHub(probes=[local_only, PASSED], merge=CLEAN_MERGE, head_sha="head-2")
    current_head = {"sha": "head-1"}

    def fake_resolver(findings, **kwargs):
        del kwargs
        current_head["sha"] = "head-2"
        applied = [{"id": row.id, "disposition": "applied"} for row in findings]
        return {"dispositions": applied, "head_sha": "head-2", "pushed": True}

    failing_local = TestMeasurement(0.5, 5, 5, 0, 1, None, "")
    reg = CallRecorder()
    monkeypatch.setattr(local_tests, "run_measurement", CallRecorder(default=failing_local))
    _patch_loop_env(monkeypatch, commit="head-2")
    monkeypatch.setattr(local_tests._ReviewLocalTests, "_head", lambda _self: current_head["sha"])
    monkeypatch.setattr(loop_runtime, "_wait_for_ci_registration", reg)
    res = run_review_loop(
        _context(tmp_path, {"head_sha": "head-1", "test_pass_rate": None, "exit_code": 0}),
        target=EXEC_TARGET,
        max_iterations=2,
        ensemble_size=3,
        auto_pr=False,
        run_ensemble_fn=FakeEnsemble(),
        run_resolver_fn=fake_resolver,
        clock=fake.clock,
        sleep=fake.sleep,
        github=github,
    )

    assert reg.call_count == 2
    assert res["consensus"]["approved"] is True
    assert res["total_iterations"] == 2
    assert res["ci_checks"]["test_source"] == "ci_head"
    assert res["ci_checks"]["test_head_sha"] == "head-2"


def test_stale_github_ci_cannot_approve_unmeasured_review_local_in_loop(tmp_path, monkeypatch):
    unmeasured = TestMeasurement(None, None, None, None, 127, "uv missing", "")
    monkeypatch.setattr(local_tests, "run_measurement", CallRecorder(default=unmeasured))
    monkeypatch.setattr(local_tests, "run_git", lambda *_args, **_kwargs: ProcessResult(0, "moved\n"))
    fake = FakeTime()
    res = _run_loop(
        tmp_path,
        monkeypatch,
        [PASSED],
        fake,
        payload={"head_sha": "stage3-head", "test_pass_rate": 1.0, "exit_code": 0},
        head_sha="older-pr-head",
        ci_wait_budget=600.0,
    )

    assert res["consensus"]["approved"] is False
    assert res["consensus"]["status"] == "not_measured"
    assert res["findings"] == ["FIND-CI-001"]
    assert res["ci_checks"]["source"] == "local_tests"
    assert res["ci_checks"]["measured"] is False
    assert res["ci_checks"]["test_source"] == "review_local"


@pytest.mark.parametrize("objecting", [False, True], ids=["clean-gate", "objecting-fast-path"])
def test_stale_github_ci_does_not_drop_failing_review_local_find_ci(tmp_path, monkeypatch, objecting):
    failing = TestMeasurement(0.5, 5, 5, 0, 1, None, "")
    monkeypatch.setattr(local_tests, "run_measurement", CallRecorder(default=failing))
    install_fake_reviewers(monkeypatch)
    fake = FakeTime()
    reviewer = objecting_reviewer(1) if objecting else clean_reviewer(1)
    github = FakeGitHub(probes=[PASSED], merge=CLEAN_MERGE, head_sha="older-pr-head")
    _patch_loop_env(monkeypatch, commit="moved", git_stdout="moved\n")
    res = run_review_loop(
        _context(tmp_path, {"head_sha": "stage3-head", "test_pass_rate": 1.0, "exit_code": 0}),
        target=EXEC_TARGET,
        max_iterations=1,
        ensemble_size=1,
        auto_pr=False,
        run_ensemble_fn=FakeEnsemble([reviewer]),
        clock=fake.clock,
        sleep=fake.sleep,
        github=github,
    )

    assert res["consensus"]["approved"] is False
    assert res["tests_failed"] is True
    assert "FIND-CI-001" in res["findings"]
    assert res["ci_checks"]["source"] == "local_tests"
    assert res["ci_checks"]["all_passed"] is False
    assert res["ci_checks"]["failed"] == 1
    assert res["ci_checks"]["test_source"] == "review_local"


def test_run_review_loop_dry_run_argument_overrides_false_context_dry_run(tmp_path, monkeypatch):
    install_fake_reviewers(monkeypatch)
    run = CallRecorder(default=TestMeasurement(1.0, 1, 0, 0, 0, None, ""))
    github = FakeGitHub(probes=[PASSED], merge=CLEAN_MERGE, head_sha="moved")
    monkeypatch.setattr(local_tests, "run_measurement", run)
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    monkeypatch.setattr(local_tests, "run_git", lambda *_args, **_kwargs: ProcessResult(0, "moved\n"))
    ctx = _context(tmp_path, {"head_sha": "stage3-head", "test_pass_rate": 1.0, "exit_code": 0})
    assert ctx.dry_run is False

    res = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=1, auto_pr=False, dry_run=True, github=github)

    assert run.call_count == 0
    assert "pr_head_sha" not in github.methods()
    assert res["consensus"]["approved"] is False
    assert res["consensus"]["status"] == "not_measured"
    assert res["ci_checks"]["test_source"] == "ci"


def test_objecting_fast_path_with_pending_ci_and_failing_review_local_raises_find_ci(tmp_path, monkeypatch):
    failing = TestMeasurement(0.5, 5, 5, 0, 1, None, "")
    monkeypatch.setattr(local_tests, "run_measurement", CallRecorder(default=failing))
    install_fake_reviewers(monkeypatch)
    fake = FakeTime()
    resolver_calls = []
    consensus_calls: list[tuple[object, ...]] = []
    real_decide = loop_iteration.decide_returned_consensus

    def fake_resolver(target, iteration, findings, action_ids, rejected_findings):
        del action_ids, rejected_findings
        resolver_calls.append({"findings": findings, "iteration": iteration})
        return {"dispositions": [], "head_sha": target.head_sha, "pushed": False}

    def spy_consensus(*args, **kwargs):
        consensus_calls.append(args)
        return real_decide(*args, **kwargs)

    _patch_loop_env(monkeypatch, commit="moved", git_stdout="moved\n")
    monkeypatch.setattr(loop_iteration, "decide_returned_consensus", spy_consensus)
    res = run_review_loop(
        _context(tmp_path, {"head_sha": "stage3-head", "test_pass_rate": 1.0, "exit_code": 0}),
        target=EXEC_TARGET,
        max_iterations=1,
        ensemble_size=1,
        auto_pr=False,
        run_ensemble_fn=FakeEnsemble([objecting_reviewer(1)]),
        run_resolver_fn=fake_resolver,
        clock=fake.clock,
        sleep=fake.sleep,
        github=FakeGitHub(probes=[PENDING], merge=CLEAN_MERGE, head_sha="older-pr-head"),
    )

    assert fake.sleeps == []
    assert consensus_calls[-1][3] is False
    assert res["consensus"]["approved"] is False
    assert res["tests_failed"] is True
    assert res["findings"] == ["FIND-CI-001", "FIND-R1-001-01"]
    assert len(resolver_calls) == 1
    assert [f.id for f in resolver_calls[0]["findings"]] == ["R1-F1", "FIND-CI-001"]
    assert res["ci_checks"]["source"] == "github_cli"
    assert res["ci_checks"]["test_source"] == "review_local"


def test_fallback_else_skips_local_tests_on_infra_error(tmp_path, monkeypatch):
    run = CallRecorder(default=TestMeasurement(None, None, None, None, 127, "uv missing", ""))
    monkeypatch.setattr(local_tests, "run_measurement", run)
    install_fake_reviewers(monkeypatch)
    fake = FakeTime()
    ctx = _context(tmp_path, {"head_sha": "stage3-head", "test_pass_rate": 0.5, "exit_code": 1})
    local_probe = {"source": "local_tests", "total": 1, "passed": 1, "failed": 0, "pending": 0, "all_passed": True}

    def fail_build_request(*_args, **_kwargs):
        raise RuntimeError("diff failed")

    _patch_loop_env(monkeypatch, commit="moved", git_stdout="moved\n")
    monkeypatch.setattr(ensemble_module, "build_review_request", fail_build_request)
    res = run_review_loop(
        ctx,
        target=EXEC_TARGET,
        max_iterations=2,
        ensemble_size=1,
        auto_pr=False,
        run_ensemble_fn=FakeEnsemble([clean_reviewer(1)]),
        clock=fake.clock,
        sleep=fake.sleep,
        github=FakeGitHub(probes=[local_probe], merge=CLEAN_MERGE),
    )

    assert run.call_count == 0
    assert res["consensus"]["status"] == "failed"
    assert res["tests_failed"] is False
    assert "FIND-CI-001" not in res["findings"]
    assert not any("test results not measured" in log for log in ctx.logs)


def test_fallback_else_skips_local_tests_on_missing_ref(tmp_path, monkeypatch):
    run = CallRecorder(default=TestMeasurement(None, None, None, None, 127, "uv missing", ""))
    monkeypatch.setattr(local_tests, "run_measurement", run)
    install_fake_reviewers(monkeypatch)
    fake = FakeTime()
    ctx = _context(tmp_path, {"head_sha": "stage3-head", "test_pass_rate": 0.5, "exit_code": 1})

    checked_git(tmp_path, "init", "-q")
    _patch_loop_env(monkeypatch, commit="moved", git_stdout="moved\n")
    res = run_review_loop(
        ctx,
        target=EXEC_TARGET,
        max_iterations=2,
        ensemble_size=1,
        auto_pr=False,
        run_ensemble_fn=FakeEnsemble([clean_reviewer(1)]),
        clock=fake.clock,
        sleep=fake.sleep,
        github=FakeGitHub(available=False),
    )

    assert run.call_count == 0
    assert res["consensus"]["status"] == "changes_requested"
    assert res["findings"] == ["FIND-REF-001"]
    assert res["tests_failed"] is False
    assert not any("test results not measured" in log for log in ctx.logs)


def test_objecting_fast_path_skips_local_tests_on_infra_error(tmp_path, monkeypatch):
    run = CallRecorder(default=TestMeasurement(None, None, None, None, 127, "uv missing", ""))
    monkeypatch.setattr(local_tests, "run_measurement", run)
    install_fake_reviewers(monkeypatch)
    fake = FakeTime()
    ctx = _context(tmp_path, {"head_sha": "stage3-head", "test_pass_rate": 0.5, "exit_code": 1})
    local_probe = {"source": "local_tests", "total": 1, "passed": 1, "failed": 0, "pending": 0, "all_passed": True}

    _patch_loop_env(monkeypatch, commit="moved", git_stdout="moved\n")
    monkeypatch.setattr(loop_module, "harness_detection_disabled", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(loop_iteration, "harness_detection_disabled", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        loop_iteration,
        "_dispatch_review_ensemble",
        lambda *_args, **_kwargs: ([objecting_reviewer(1), *failed_reviewers(2)], None, "partial ensemble error"),
    )
    res = run_review_loop(
        ctx,
        target=EXEC_TARGET,
        max_iterations=2,
        ensemble_size=2,
        auto_pr=False,
        clock=fake.clock,
        sleep=fake.sleep,
        github=FakeGitHub(probes=[local_probe], merge=CLEAN_MERGE),
    )

    assert run.call_count == 0
    assert res["consensus"]["status"] == "failed"
    assert res["tests_failed"] is False
    assert "FIND-R1-001-01" in res["findings"]
    assert "FIND-CI-001" not in res["findings"]
    assert not any("test results not measured" in log for log in ctx.logs)


@pytest.mark.parametrize("reviewer", [objecting_reviewer(1), *failed_reviewers(1)], ids=["objecting", "failed"])
def test_objecting_fast_path_skips_local_tests_on_missing_ref(tmp_path, monkeypatch, reviewer):
    run = CallRecorder(default=TestMeasurement(None, None, None, None, 127, "uv missing", ""))
    monkeypatch.setattr(local_tests, "run_measurement", run)
    install_fake_reviewers(monkeypatch)
    fake = FakeTime()
    ctx = _context(tmp_path, {"head_sha": "stage3-head", "test_pass_rate": 0.5, "exit_code": 1})

    checked_git(tmp_path, "init", "-q")
    _patch_loop_env(monkeypatch, commit="moved", git_stdout="moved\n")
    res = run_review_loop(
        ctx,
        target=EXEC_TARGET,
        max_iterations=2,
        ensemble_size=1,
        auto_pr=False,
        run_ensemble_fn=FakeEnsemble([reviewer]),
        clock=fake.clock,
        sleep=fake.sleep,
        github=FakeGitHub(available=False),
    )

    assert run.call_count == 0
    assert res["tests_failed"] is False
    assert "FIND-REF-001" in res["findings"]
    assert "FIND-CI-001" not in res["findings"]
    assert not any("test results not measured" in log for log in ctx.logs)


def test_review_loop_fails_early_on_failed_check_while_others_pending(tmp_path, monkeypatch):
    fake = FakeTime()
    mixed = _probe(("lint", "fail"), ("macos-tests", "pending"))
    res = _run_loop(tmp_path, monkeypatch, [PENDING, mixed, PASSED], fake, ci_wait_budget=600.0)

    assert fake.sleeps == [15.0]
    assert res["consensus"]["approved"] is False
    assert any(finding.startswith("FIND-CI") for finding in res["findings"])
    assert res["ci_checks"]["failed"] == 1
    assert res["ci_checks"]["pending"] == 1


def test_settle_pending_ci_caps_polls_at_15s_and_exits_early_on_failure():
    fake = FakeTime()
    probes = [dict(PENDING), dict(PENDING), dict(PENDING), dict(PASSED)]
    policy = CiWaitPolicy(600.0, clock=fake.clock, sleep=fake.sleep)
    status, waited = settle_pending_ci(RecordingContext(), CallRecorder(*probes), dict(PENDING), policy, spent=False)

    assert status["all_passed"] is True
    assert waited is not None and waited.exhausted is False
    assert fake.sleeps == [15.0, 15.0, 15.0, 15.0]

    fake_early = FakeTime()
    mixed = _probe(("lint", "fail"), ("unit", "pending"))
    probe_early = CallRecorder(default=PASSED)
    policy_early = CiWaitPolicy(600.0, clock=fake_early.clock, sleep=fake_early.sleep)
    status_early, waited_early = settle_pending_ci(RecordingContext(), probe_early, mixed, policy_early, spent=False)

    assert status_early["failed"] == 1
    assert waited_early is not None and waited_early.exhausted is False
    assert fake_early.sleeps == []
    assert probe_early.call_count == 0


def _status(*states: str) -> dict[str, Any]:
    checks = [
        {"name": f"shard-{index}", "bucket": "pass" if state == "SUCCESS" else "pending", "state": state}
        for index, state in enumerate(states, start=1)
    ]
    pending = sum(1 for check in checks if check["bucket"] == "pending")
    return {
        "source": "github_cli",
        "pending": pending,
        "failed": 0,
        "passed": len(checks) - pending,
        "all_passed": pending == 0,
        "total": len(checks),
        "checks": checks,
    }


class _ShardTimeline:
    def __init__(self, fake: FakeTime, queued_until: float, running_until: float) -> None:
        self._fake = fake
        self._queued_until = queued_until
        self._running_until = running_until

    def __call__(self) -> dict[str, Any]:
        if self._fake.now < self._queued_until:
            return _status("QUEUED")
        if self._fake.now < self._running_until:
            return _status("IN_PROGRESS")
        return _status("SUCCESS")


def _wait_through_queue(
    fake: FakeTime, probe: Callable[[], dict[str, Any]], budget: float, allowance: float = 0.0
) -> tuple[dict[str, Any], CiWaitResult, list[str]]:
    context = RecordingContext()
    policy = CiWaitPolicy(
        budget, poll_interval=15.0, clock=fake.clock, sleep=fake.sleep, queued_allowance_seconds=allowance
    )
    status, result = wait_for_pending_ci(context, probe, probe(), policy)
    return status, result, context.lines


def test_queued_then_running_check_settles_inside_budget_plus_queue_credit():
    fake = FakeTime()
    probe = _ShardTimeline(fake, queued_until=300.0, running_until=600.0)
    status, result, lines = _wait_through_queue(fake, probe, 400.0, 400.0)

    assert status["all_passed"] is True
    assert result.exhausted is False
    assert result.waited_seconds == 600.0
    assert any("credited 300s" in line and "(allowance 400s)" in line for line in lines)


def test_running_check_exhausts_the_budget_without_queue_credit():
    _, result, lines = _wait_through_queue(FakeTime(), lambda: _status("IN_PROGRESS"), 300.0, 300.0)

    assert result.exhausted is True
    assert result.waited_seconds == 300.0
    assert not any("credited" in line for line in lines)


def test_queued_check_beside_a_running_check_earns_no_queue_credit():
    _, result, lines = _wait_through_queue(FakeTime(), lambda: _status("QUEUED", "IN_PROGRESS"), 300.0, 300.0)

    assert result.exhausted is True
    assert result.waited_seconds == 300.0
    assert not any("credited" in line for line in lines)


def test_queue_credit_is_capped_by_the_allowance():
    _, result, lines = _wait_through_queue(FakeTime(), lambda: _status("QUEUED"), 300.0, 120.0)

    assert result.exhausted is True
    assert result.waited_seconds == 420.0
    assert any("credited 120s" in line for line in lines)


def test_default_policy_charges_queue_time_and_logs_todays_lines():
    _, result, lines = _wait_through_queue(FakeTime(), lambda: _status("QUEUED"), 300.0)

    assert result.exhausted is True
    assert result.waited_seconds == 300.0
    assert lines == [
        "[Review Loop] Tracking 1 GitHub CI check(s): 1 pending (budget 300s).",
        "[Review Loop] CI wait budget of 300s spent: 1 check(s) still pending (shard-1).",
    ]


def test_settle_pending_ci_grants_a_queue_allowance_equal_to_the_budget():
    fake = FakeTime()
    context = RecordingContext()
    policy = CiWaitPolicy(300.0, clock=fake.clock, sleep=fake.sleep)
    _, result = settle_pending_ci(context, lambda: _status("QUEUED"), _status("QUEUED"), policy, spent=False)

    assert result is not None and result.exhausted is True
    assert result.waited_seconds == 600.0
    assert any("credited 300s" in line and "(allowance 300s)" in line for line in context.lines)
