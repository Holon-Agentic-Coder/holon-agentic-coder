from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.budgets import StageTimer
from sandbox_executor.entrypoint.targeted_test_mode import NOT_MEASURED
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.ci import CI_REGISTRATION_TIMEOUT_ENV_VAR
from sandbox_executor.flow.github.ci_policy import summarise_ci_checks
from sandbox_executor.flow.github.ci_unit_step import (
    _CHILD_WITHOUT_UNIT_JOB_NOTE,
    _await_child_unit_job,
    _targets_plan_branch,
    _UnitJobRule,
    _UnitJobWait,
)
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review import ci_inspection, local_tests
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs, inspect_ci
from sandbox_executor.flow.review.head_test_evidence import TEST_SOURCE_REVIEW_LOCAL, TEST_SOURCE_STAGE_3
from sandbox_executor.review_accounting import accounting_of

from tests.cli.test_flow_terminal_gate import FakeClock
from tests.flow.github.test_ci_unit_step import (
    FULL_SUITE,
    LINT_PASSED,
    _assert_every_gate_goes_on,
    _assert_no_gate_goes_on,
    _flow_context,
    _GateDoubles,
    _GateOutcomes,
    _init_repo,
    _install_fake_gh,
    _jobs_payload,
    _PassedLocalTestGate,
    _run_review_inspection,
    _run_three_gates,
    _unit_check,
)
from tests.flow.helpers import unreduced_agent_context

GREEN = {"all_passed": True, "passed": 1, "failed": 0, "pending": 0, "total": 1, "source": "github_cli"}
RED = {"all_passed": False, "passed": 0, "failed": 1, "pending": 0, "total": 1, "source": "github_cli"}
PENDING = {"all_passed": False, "passed": 0, "failed": 0, "pending": 1, "total": 1, "source": "github_cli"}


class _TestGate:
    def __init__(self, tests_failed: bool = False, needs_registration: bool = False) -> None:
        self.tests_failed = tests_failed
        self.needs_registration = needs_registration

    def evidence(self, ci_status: dict[str, Any], dry_run: bool = False) -> tuple[float, bool]:
        del ci_status, dry_run
        return (0.0 if self.tests_failed else 1.0), self.tests_failed

    def needs_ci_registration(self) -> bool:
        return self.needs_registration


class _CallRecorder:
    def __init__(self, return_value: Any = None) -> None:
        self.return_value = return_value
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        return self.return_value


class _FakeIterationTimer:
    def __init__(self) -> None:
        self.credits: list[float] = []
        self.credit = self.credits.append

    def remaining_capped(self, *_args: Any, **_kwargs: Any) -> float:
        return 7.0


def _inputs(ci: dict[str, Any], **kwargs: Any) -> CiInspectionInputs:
    base: dict[str, Any] = {
        "repo_dir": "/repo",
        "review_target": "feature",
        "proxy_env": {},
        "github": SimpleNamespace(available=True),
        "test_gate": _TestGate(),
        "ci_policy": CiWaitPolicy(60.0, 1.0, clock=lambda: 0.0, sleep=lambda _s: None),
        "probe_ci": lambda: dict(ci),
        "wait_registration": _CallRecorder(),
        "pr_allowed": True,
        "ci_registration_timeout": 30.0,
        "ci_poll_interval": 1.0,
        "clock": lambda: 0.0,
        "sleep": lambda _s: None,
        "iteration_timer": _FakeIterationTimer(),
    }
    return CiInspectionInputs(**{**base, **kwargs})


def test_reviewer_objected_probes_once_and_reports_only_a_failure(tmp_path):
    stale = object()
    pending = inspect_ci(
        _inputs(PENDING, reviewer_objected=True, ci_wait=stale), unreduced_agent_context(repo_dir=str(tmp_path))
    )
    assert (pending.ci_green, pending.ci_finding, pending.decides, pending.ci_wait) == (None, False, True, stale)

    red = inspect_ci(
        _inputs(RED, reviewer_objected=True, ci_wait=stale), unreduced_agent_context(repo_dir=str(tmp_path))
    )
    assert (red.ci_green, red.ci_finding, red.ci_wait, red.tests_not_measured) == (False, True, None, False)


def test_post_review_gate_waits_for_registration_and_credits_the_settle_wait(tmp_path, monkeypatch: pytest.MonkeyPatch):
    waited = SimpleNamespace(waited_seconds=12.0, exhausted=True)
    inputs = _inputs(PENDING, test_gate=_TestGate(needs_registration=True))
    settle = _CallRecorder((dict(GREEN), waited))
    monkeypatch.setattr(ci_inspection, "settle_pending_ci", settle)
    result = inspect_ci(inputs, unreduced_agent_context(repo_dir=str(tmp_path)))

    assert len(inputs.wait_registration.calls) == 1
    assert inputs.wait_registration.calls[0][0][4] == 7.0
    assert len(settle.calls) == 1
    assert inputs.iteration_timer.credits == [12.0]
    assert (result.ci_green, result.ci_finding, result.ci_wait, result.decides) == (True, False, waited, True)


def test_post_review_gate_without_a_wait_credits_nothing_and_drops_a_stale_wait(tmp_path):
    inputs = _inputs(RED, ci_wait=object())
    result = inspect_ci(inputs, unreduced_agent_context(repo_dir=str(tmp_path)))

    assert inputs.wait_registration.calls == []
    assert inputs.iteration_timer.credits == [0.0]
    assert (result.ci_green, result.ci_finding, result.ci_wait) == (False, True, None)


def test_a_deferred_gate_probes_pending_ci_once_without_settling_it(tmp_path, monkeypatch: pytest.MonkeyPatch):
    inputs = _inputs(PENDING, defer_ci_settle=True, ci_wait=object())
    settle = _CallRecorder()
    monkeypatch.setattr(ci_inspection, "settle_pending_ci", settle)
    result = inspect_ci(inputs, unreduced_agent_context(repo_dir=str(tmp_path)))

    assert settle.calls == []
    assert inputs.wait_registration.calls == []
    assert inputs.iteration_timer.credits == []
    assert (result.ci_green, result.ci_finding, result.decides) == (None, False, True)
    assert result.ci_status["pending"] == 1
    assert result.ci_wait is inputs.ci_wait


def test_a_deferred_gate_skips_the_registration_wait(tmp_path, monkeypatch: pytest.MonkeyPatch):
    inputs = _inputs(PENDING, defer_ci_settle=True, test_gate=_TestGate(needs_registration=True))
    settle = _CallRecorder()
    monkeypatch.setattr(ci_inspection, "settle_pending_ci", settle)
    result = inspect_ci(inputs, unreduced_agent_context(repo_dir=str(tmp_path)))

    assert settle.calls == []
    assert inputs.wait_registration.calls == []
    assert result.ci_wait is None


def test_an_undeferred_gate_still_settles_pending_ci(tmp_path, monkeypatch: pytest.MonkeyPatch):
    inputs = _inputs(PENDING)
    settle = _CallRecorder((dict(GREEN), None))
    monkeypatch.setattr(ci_inspection, "settle_pending_ci", settle)
    result = inspect_ci(inputs, unreduced_agent_context(repo_dir=str(tmp_path)))

    assert len(settle.calls) == 1
    assert (result.ci_green, result.ci_finding) == (True, False)


def test_a_deferred_gate_still_reports_red_ci_as_a_finding(tmp_path):
    result = inspect_ci(_inputs(RED, defer_ci_settle=True), unreduced_agent_context(repo_dir=str(tmp_path)))
    assert (result.ci_green, result.ci_finding, result.decides) == (False, True, True)


def test_fallback_under_dry_run_decides_nothing(tmp_path):
    result = inspect_ci(_inputs(GREEN, effective_dry_run=True), unreduced_agent_context(repo_dir=str(tmp_path)))
    assert result.decides is False
    assert result.ci_finding is False


def test_fallback_on_a_dirty_merge_still_reports_ci(tmp_path):
    inputs = _inputs(RED, is_dirty=True)
    result = inspect_ci(inputs, unreduced_agent_context(repo_dir=str(tmp_path)))

    assert inputs.iteration_timer.credits == []
    assert (result.ci_green, result.ci_finding, result.decides) == (False, True, True)


def test_fallback_counts_failed_local_tests(tmp_path):
    result = inspect_ci(
        _inputs(GREEN, is_dirty=True, test_gate=_TestGate(tests_failed=True)),
        unreduced_agent_context(repo_dir=str(tmp_path)),
    )
    assert (result.tests_failed, result.ci_green, result.ci_finding) == (True, False, True)


def test_the_noise_rerun_seams_default_to_none_and_change_nothing(tmp_path):
    inputs = _inputs(RED)
    assert inputs.detail_lookup is None and inputs.rerun_failed is None
    seamed = _inputs(RED, detail_lookup=_CallRecorder(), rerun_failed=_CallRecorder())
    assert inspect_ci(seamed, unreduced_agent_context(repo_dir=str(tmp_path))) == inspect_ci(
        inputs, unreduced_agent_context(repo_dir=str(tmp_path))
    )
    assert seamed.detail_lookup.calls == []
    assert seamed.rerun_failed.calls == []


def test_a_settled_pipeline_counts_one_run_per_head_and_run_id(tmp_path):
    context = unreduced_agent_context(repo_dir=str(tmp_path))
    run = {"name": "test", "bucket": "fail", "link": "https://github.com/o/r/actions/runs/42/job/7"}
    red = {**RED, "checks": [run]}
    inspect_ci(_inputs(red, reviewer_objected=True), context)
    inspect_ci(_inputs(red), context)
    inspect_ci(_inputs(GREEN, is_dirty=True), context)
    assert accounting_of(context)["pipeline_runs"] == 2


def test_a_rerun_without_run_ids_that_turns_green_is_no_new_run(tmp_path):
    context = unreduced_agent_context(repo_dir=str(tmp_path))
    inspect_ci(_inputs(RED, is_dirty=True), context)
    inspect_ci(_inputs(GREEN, is_dirty=True), context)
    assert accounting_of(context)["pipeline_runs"] == 1


def test_a_pending_or_local_status_is_no_pipeline_run(tmp_path):
    context = unreduced_agent_context(repo_dir=str(tmp_path))
    inspect_ci(_inputs(PENDING, reviewer_objected=True), context)
    inspect_ci(_inputs({**GREEN, "source": "local_tests"}, is_dirty=True), context)
    assert accounting_of(context) is None


class _UnmeasuredTestGate:
    def evidence(self, ci_status: dict[str, Any], dry_run: bool = False) -> tuple[float | None, bool]:
        del ci_status, dry_run
        return None, False

    def needs_ci_registration(self) -> bool:
        return False


def test_head_without_unit_job_halts_when_local_selection_is_not_measured(tmp_path):
    lint_only = {**GREEN, "checks": [{"name": "lint", "bucket": "pass", "state": "SUCCESS"}]}
    result = inspect_ci(
        _inputs(lint_only, repo_dir=str(tmp_path), test_gate=_UnmeasuredTestGate()),
        unreduced_agent_context(repo_dir=str(tmp_path)),
    )
    assert result.tests_not_measured is True
    assert result.ci_status["all_passed"] is False
    assert result.ci_green is None


@pytest.mark.parametrize(
    ("target_branch", "is_plan_branch"),
    [
        ("I-1/P-2/_", True),
        ("origin/I-1/P-2/_", True),
        ("I-1/P-2/E-3/P-4/_", True),
        ("main", False),
        ("origin/main", False),
        ("master", False),
        ("develop", False),
        ("release/1.2", False),
        ("", False),
        (None, False),
        ("I-1/P-2/E-3/_", False),
    ],
)
def test_only_a_plan_branch_counts_as_the_target_of_a_child_flow(target_branch, is_plan_branch):
    assert _targets_plan_branch(target_branch) is is_plan_branch


PARENT_INTENT = "I-1-parent"
PLAN_BRANCH_OF_PARENT = "I-1-parent/P-2-plan/_"
UNIT_JOB_WAIT_SECONDS = 30.0
POLLS_OF_ONE_WAIT = [15.0, 15.0]
TRAILERS_PASSED = {**LINT_PASSED, "name": "commit-trailers"}
CHILD_INTENT = {"parent_intent_id": PARENT_INTENT, "target_branch": PLAN_BRANCH_OF_PARENT}
CHILD_TWIN_INTO_MAIN = {**CHILD_INTENT, "target_branch": "main"}


def _flow_of_intent(repo: Path, head_sha: str, intent: dict[str, Any]) -> FlowContext:
    context = _flow_context(repo, head_sha)
    context.intent_data = dict(intent)
    return context


def _serve_check_readings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, readings: list[list[dict[str, Any]]]
) -> None:
    monkeypatch.setenv(CI_REGISTRATION_TIMEOUT_ENV_VAR, str(UNIT_JOB_WAIT_SECONDS))
    answers = [{"code": 0, "out": json.dumps(checks)} for checks in readings]
    unit_step_passed = {"9001": {"code": 0, "out": _jobs_payload("success")}}
    _install_fake_gh(tmp_path, monkeypatch, {"pr_checks": answers, "run_view": unit_step_passed})


def _locally_tested_doubles(pending_budget: float = 0.0) -> _GateDoubles:
    doubles = _GateDoubles(test_gate=_PassedLocalTestGate(), registration_timeout=UNIT_JOB_WAIT_SECONDS)
    doubles.pending_budget = pending_budget
    return doubles


def _exemption_notes(context: FlowContext) -> int:
    notes = [line for line in context.logs if line.endswith(_CHILD_WITHOUT_UNIT_JOB_NOTE)]
    return len(notes)


def _gate_verdicts(outcomes: _GateOutcomes) -> tuple[Any, ...]:
    inspection, final_head, terminal = outcomes
    return (
        inspection.ci_green,
        inspection.ci_finding,
        inspection.tests_not_measured,
        inspection.ci_status["all_passed"],
        final_head["state"],
        terminal.ready,
        terminal.reason,
    )


def test_child_flow_into_a_plan_branch_without_unit_job_goes_on_and_logs_once_per_gate_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    _serve_check_readings(tmp_path, monkeypatch, [[LINT_PASSED]])
    context = _flow_of_intent(repo, head, CHILD_INTENT)
    doubles = _locally_tested_doubles()

    outcomes = _run_three_gates(repo, head, context, doubles)

    _assert_every_gate_goes_on(outcomes)
    assert _exemption_notes(context) == 3
    assert "pull request of the parent into main" in _CHILD_WITHOUT_UNIT_JOB_NOTE
    assert doubles.clock.slept == POLLS_OF_ONE_WAIT * 3


@pytest.mark.parametrize(
    "intent",
    [
        pytest.param({"parent_intent_id": PARENT_INTENT, "target_branch": "main"}, id="into-main"),
        pytest.param({"parent_intent_id": PARENT_INTENT, "target_branch": "origin/main"}, id="into-origin-main"),
        pytest.param({"parent_intent_id": PARENT_INTENT, "target_branch": "develop"}, id="into-develop"),
        pytest.param({"parent_intent_id": PARENT_INTENT, "target_branch": "release/1.2"}, id="into-release-branch"),
        pytest.param(
            {"parent_intent_id": PARENT_INTENT, "target_branch": "I-1-parent/P-2-plan/E-3-run/_"},
            id="into-execution-branch",
        ),
        pytest.param({"parent_intent_id": PARENT_INTENT}, id="without-target-branch"),
        pytest.param({"target_branch": PLAN_BRANCH_OF_PARENT}, id="plan-branch-without-parent-intent"),
        pytest.param({"parent_intent_id": "NONE", "target_branch": PLAN_BRANCH_OF_PARENT}, id="parent-intent-none"),
    ],
)
def test_only_a_child_flow_into_a_plan_branch_is_exempt_from_the_missing_unit_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, intent: dict[str, Any]
) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    _serve_check_readings(tmp_path, monkeypatch, [[LINT_PASSED]])
    context = _flow_of_intent(repo, head, intent)
    doubles = _locally_tested_doubles()

    outcomes = _run_three_gates(repo, head, context, doubles)

    _assert_no_gate_goes_on(outcomes)
    assert _exemption_notes(context) == 0
    assert doubles.clock.slept == []


@pytest.mark.parametrize(
    "unit_check",
    [
        pytest.param(_unit_check("fail", "FAILURE"), id="unit-job-failed"),
        pytest.param(_unit_check("skipping", "SKIPPED"), id="unit-job-skipped"),
        pytest.param(_unit_check("cancel", "CANCELLED"), id="unit-job-cancelled"),
        pytest.param(_unit_check("pending", "IN_PROGRESS"), id="unit-job-pending"),
        pytest.param(_unit_check("pass", "SUCCESS", "unit (macos-latest)"), id="only-macos-unit-passed"),
        pytest.param(_unit_check("pass", "SUCCESS", "Unit shard 2"), id="only-a-unit-shard-passed"),
    ],
)
def test_child_flow_with_a_unit_job_present_is_judged_exactly_as_its_twin_into_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unit_check: dict[str, Any]
) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    _serve_check_readings(tmp_path, monkeypatch, [[LINT_PASSED, unit_check]])
    child = _flow_of_intent(repo, head, CHILD_INTENT)
    child_doubles = _locally_tested_doubles()

    child_outcomes = _run_three_gates(repo, head, child, child_doubles)
    twin_outcomes = _run_three_gates(
        repo, head, _flow_of_intent(repo, head, CHILD_TWIN_INTO_MAIN), _locally_tested_doubles()
    )

    _assert_no_gate_goes_on(child_outcomes)
    assert _gate_verdicts(child_outcomes) == _gate_verdicts(twin_outcomes)
    assert _exemption_notes(child) == 0
    assert child_doubles.clock.slept == []


def test_unit_job_that_registers_during_the_wait_and_then_fails_is_green_in_no_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    unit_pending = [TRAILERS_PASSED, _unit_check("pending", "IN_PROGRESS")]
    unit_failed = [TRAILERS_PASSED, _unit_check("fail", "FAILURE")]
    _serve_check_readings(tmp_path, monkeypatch, [[TRAILERS_PASSED], unit_pending, unit_failed])
    context = _flow_of_intent(repo, head, CHILD_INTENT)

    outcomes = _run_three_gates(repo, head, context, _locally_tested_doubles(pending_budget=60.0))

    _assert_no_gate_goes_on(outcomes)
    assert outcomes.inspection.ci_green is False
    assert outcomes.final_head["state"] == "failed"
    assert _exemption_notes(context) == 0


def test_unit_job_that_registers_only_at_the_last_read_of_the_wait_is_still_judged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    unit_failed = [TRAILERS_PASSED, _unit_check("fail", "FAILURE")]
    _serve_check_readings(tmp_path, monkeypatch, [[TRAILERS_PASSED], [TRAILERS_PASSED], [TRAILERS_PASSED], unit_failed])
    context = _flow_of_intent(repo, head, CHILD_INTENT)

    outcomes = _run_three_gates(repo, head, context, _locally_tested_doubles())

    _assert_no_gate_goes_on(outcomes)
    assert _exemption_notes(context) == 0


@pytest.mark.parametrize("dirty", [False, True], ids=["post-review-gate", "fallback-probe"])
@pytest.mark.parametrize(
    ("last_reading", "slept"),
    [
        pytest.param([LINT_PASSED], POLLS_OF_ONE_WAIT, id="no-unit-job"),
        pytest.param([LINT_PASSED, _unit_check("fail", "FAILURE")], POLLS_OF_ONE_WAIT[:1], id="unit-job-registered"),
    ],
)
def test_the_wait_for_a_child_unit_job_is_not_charged_to_the_review_iteration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, last_reading: list[dict[str, Any]], slept: list[float], dirty: bool
) -> None:
    monkeypatch.setenv(CI_REGISTRATION_TIMEOUT_ENV_VAR, str(UNIT_JOB_WAIT_SECONDS))
    clock = FakeClock()
    timer = StageTimer("review", 100.0, clock)
    time_left_at_reads: list[float | None] = []

    def read_checks() -> dict[str, Any]:
        time_left_at_reads.append(timer.remaining())
        return summarise_ci_checks(last_reading if clock.slept else [LINT_PASSED])

    inputs = _inputs(
        {},
        repo_dir=str(tmp_path),
        probe_ci=read_checks,
        ci_poll_interval=15.0,
        clock=clock,
        sleep=clock.sleep,
        iteration_timer=timer,
        is_dirty=dirty,
    )

    inspect_ci(inputs, _flow_of_intent(tmp_path, "child-head", CHILD_INTENT))

    assert clock.slept == slept
    assert timer.credited_seconds == sum(slept)
    assert timer.elapsed() == 0.0
    assert set(time_left_at_reads) == {100.0}


def test_child_flow_with_an_empty_or_unmeasured_local_selection_still_halts_the_review_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    _serve_check_readings(tmp_path, monkeypatch, [[LINT_PASSED]])
    unmeasured = _GateDoubles(registration_timeout=UNIT_JOB_WAIT_SECONDS)

    inspection = _run_review_inspection(
        repo, head, GitHubAdapter(str(repo)), _flow_of_intent(repo, head, CHILD_INTENT), unmeasured
    )

    assert inspection.tests_not_measured is True
    assert inspection.ci_status["all_passed"] is False
    assert inspection.ci_green is None


LOCAL_PASS = TestMeasurement(1.0, 2, 0, 0, 0, None, "", mode="targeted")
LOCAL_FAILURE = TestMeasurement(0.5, 1, 1, 0, 1, None, "", mode="targeted")


def _child_flow_with_real_test_gate(
    repo: Path, head: str, monkeypatch: pytest.MonkeyPatch, measured: TestMeasurement, stage_3: dict[str, Any]
) -> tuple[FlowContext, _GateDoubles, _CallRecorder]:
    measure = _CallRecorder(measured)
    monkeypatch.setattr(local_tests, "run_measurement", measure)
    monkeypatch.setattr(local_tests, "_review_failure_loop", lambda *_args: None)
    monkeypatch.setattr(local_tests, "run_git", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=f"{head}\n"))
    context = _flow_of_intent(repo, head, CHILD_INTENT)
    context.stage_results["execute"] = StageResult(stage=FlowStage.EXECUTE, payload=stage_3)
    gate = local_tests._ReviewTestGate(context, str(repo), pr_head=lambda _target: head, target="42")
    return context, _GateDoubles(test_gate=gate, registration_timeout=UNIT_JOB_WAIT_SECONDS), measure


def _targeted_stage_3(head: str, rate: float) -> dict[str, Any]:
    return {"head_sha": head, "test_pass_rate": rate, "test_exit_code": int(rate < 1.0), "test_mode": "targeted"}


@pytest.mark.parametrize("dirty", [False, True], ids=["post-review-gate", "fallback-probe"])
@pytest.mark.parametrize(
    ("measured", "verdict"),
    [
        pytest.param(NOT_MEASURED, (False, True), id="empty-selection"),
        pytest.param(TestMeasurement(None, None, None, None, 0, "timed out", ""), (False, True), id="unmeasured"),
        pytest.param(LOCAL_FAILURE, (True, False), id="failed"),
        pytest.param(LOCAL_PASS, (False, False), id="passed"),
    ],
)
def test_real_test_gate_judges_an_exempt_child_head_by_its_local_result_and_not_by_the_other_green_checks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    measured: TestMeasurement,
    verdict: tuple[bool, bool],
    dirty: bool,
) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    _serve_check_readings(tmp_path, monkeypatch, [[LINT_PASSED]])
    context, doubles, measure = _child_flow_with_real_test_gate(repo, head, monkeypatch, measured, {})
    doubles.is_dirty = dirty

    inspection = _run_review_inspection(repo, head, GitHubAdapter(str(repo)), context, doubles)

    goes_on = not any(verdict)
    assert (inspection.tests_failed, inspection.tests_not_measured) == verdict
    assert inspection.ci_status["all_passed"] is goes_on
    assert (inspection.ci_green is True) is goes_on
    assert inspection.ci_status["test_source"] == TEST_SOURCE_REVIEW_LOCAL
    assert _exemption_notes(context) == 1
    assert len(measure.calls) == 1


@pytest.mark.parametrize("rate", [1.0, 0.5])
def test_real_test_gate_judges_an_exempt_child_head_by_its_stage_3_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rate: float
) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    _serve_check_readings(tmp_path, monkeypatch, [[LINT_PASSED]])
    stage_3 = _targeted_stage_3(head, rate)
    context, doubles, measure = _child_flow_with_real_test_gate(repo, head, monkeypatch, NOT_MEASURED, stage_3)

    inspection = _run_review_inspection(repo, head, GitHubAdapter(str(repo)), context, doubles)

    assert inspection.tests_failed is (rate < 1.0)
    assert inspection.tests_not_measured is False
    assert inspection.ci_green is (rate == 1.0)
    assert inspection.ci_status["test_source"] == TEST_SOURCE_STAGE_3
    assert measure.calls == []


def test_checks_of_another_head_do_not_let_an_exempt_child_go_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, first, head = _init_repo(tmp_path, "src/other.py")
    _serve_check_readings(tmp_path, monkeypatch, [[LINT_PASSED]])
    context, doubles, _measure = _child_flow_with_real_test_gate(repo, head, monkeypatch, LOCAL_PASS, {})
    doubles.test_gate = local_tests._ReviewTestGate(context, str(repo), pr_head=lambda _target: first, target="42")

    inspection = _run_review_inspection(repo, head, GitHubAdapter(str(repo)), context, doubles)

    assert inspection.tests_not_measured is True
    assert inspection.ci_status["all_passed"] is False


@pytest.mark.parametrize(
    ("last_reading", "exempt", "notes"),
    [
        pytest.param([LINT_PASSED], True, [_CHILD_WITHOUT_UNIT_JOB_NOTE], id="still-no-unit-job"),
        pytest.param([LINT_PASSED, _unit_check("pending", "QUEUED")], False, [], id="unit-job-registered"),
        pytest.param(None, False, [], id="checks-cannot-be-read"),
    ],
)
def test_a_wait_of_zero_seconds_reads_the_checks_once_more_and_never_sleeps(
    last_reading: list[dict[str, Any]] | None, exempt: bool, notes: list[str]
) -> None:
    clock = FakeClock()
    written: list[str] = []
    reads: list[float] = []

    def read_checks() -> dict[str, Any] | None:
        reads.append(clock.now)
        return summarise_ci_checks(last_reading) if last_reading is not None else None

    rule = _UnitJobRule(required=True, child_of_plan_branch=True, log=written.append)
    wait = _UnitJobWait(read_checks, clock, clock.sleep, timeout_seconds=0.0, poll_seconds=15.0)

    _status, is_exempt = _await_child_unit_job(rule, summarise_ci_checks([LINT_PASSED]), wait)

    assert (is_exempt, written) == (exempt, notes)
    assert reads == [0.0]
    assert clock.slept == []


SHARDS = 3
SHARDS_PASSED = [
    _unit_check("pass", "SUCCESS", f"unit-shard (ubuntu-latest, shard {shard} of {SHARDS})")
    for shard in range(1, SHARDS + 1)
]
LAST_SHARD_RUNNING = [*SHARDS_PASSED[:-1], {**SHARDS_PASSED[-1], "bucket": "pending", "state": "IN_PROGRESS"}]
ROLLUP_PENDING = [*SHARDS_PASSED, _unit_check("pending", "QUEUED")]
ROLLUP_PASSED = [*SHARDS_PASSED, _unit_check("pass", "SUCCESS")]
ROLLUP_FAILED = [*SHARDS_PASSED, _unit_check("fail", "FAILURE")]


@pytest.mark.parametrize(
    "readings",
    [
        pytest.param([SHARDS_PASSED, SHARDS_PASSED, ROLLUP_PENDING, ROLLUP_PASSED], id="first-reading-in-the-gap"),
        pytest.param([LAST_SHARD_RUNNING, SHARDS_PASSED, ROLLUP_PENDING, ROLLUP_PASSED], id="gap-after-pending-shards"),
        pytest.param([SHARDS_PASSED, ROLLUP_PASSED], id="roll-up-ends-before-the-next-reading"),
    ],
)
def test_every_gate_waits_for_the_unit_roll_up_that_registers_after_its_shards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, readings: list[list[dict[str, Any]]]
) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    _serve_check_readings(tmp_path, monkeypatch, readings)

    outcomes = _run_three_gates(repo, head, _flow_context(repo, head), _locally_tested_doubles(pending_budget=60.0))

    _assert_every_gate_goes_on(outcomes)


def test_unit_roll_up_that_fails_after_its_shards_passed_is_green_in_no_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    _serve_check_readings(tmp_path, monkeypatch, [SHARDS_PASSED, ROLLUP_PENDING, ROLLUP_FAILED])

    outcomes = _run_three_gates(repo, head, _flow_context(repo, head), _locally_tested_doubles(pending_budget=60.0))

    _assert_no_gate_goes_on(outcomes)
    assert outcomes.inspection.ci_green is False
    assert outcomes.final_head["state"] == "failed"
    assert outcomes.terminal.reason == "checks_failed"


def test_unit_roll_up_that_never_registers_is_not_measured_after_one_wait_per_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    _serve_check_readings(tmp_path, monkeypatch, [SHARDS_PASSED])
    doubles = _locally_tested_doubles(pending_budget=60.0)

    outcomes = _run_three_gates(repo, head, _flow_context(repo, head), doubles)

    _assert_no_gate_goes_on(outcomes)
    assert outcomes.inspection.tests_not_measured is True
    assert outcomes.terminal.reason == "checks_not_measured"
    assert doubles.clock.slept == POLLS_OF_ONE_WAIT * 3


def test_both_full_suite_switches_do_not_wait_for_the_unit_roll_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _first, head = _init_repo(tmp_path, "src/other.py")
    _serve_check_readings(tmp_path, monkeypatch, [SHARDS_PASSED])
    doubles = _locally_tested_doubles()

    outcomes = _run_three_gates(repo, head, _flow_context(repo, head, FULL_SUITE), doubles)

    _assert_every_gate_goes_on(outcomes)
    assert doubles.clock.slept == []


@pytest.mark.parametrize("dirty", [False, True], ids=["post-review-gate", "fallback-probe"])
def test_the_wait_for_the_unit_roll_up_is_not_charged_to_the_review_iteration(tmp_path: Path, dirty: bool) -> None:
    clock = FakeClock()
    timer = StageTimer("review", 100.0, clock)
    inputs = _inputs(
        {},
        repo_dir=str(tmp_path),
        probe_ci=lambda: summarise_ci_checks(ROLLUP_FAILED if clock.slept else SHARDS_PASSED),
        ci_poll_interval=15.0,
        clock=clock,
        sleep=clock.sleep,
        iteration_timer=timer,
        is_dirty=dirty,
    )

    inspection = inspect_ci(inputs, _flow_context(tmp_path, "head"))

    assert inspection.ci_green is False
    assert clock.slept == POLLS_OF_ONE_WAIT[:1]
    assert timer.credited_seconds == sum(clock.slept)
    assert timer.elapsed() == 0.0
