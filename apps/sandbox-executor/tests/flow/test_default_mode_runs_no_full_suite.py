from __future__ import annotations

import functools
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint.targeted_test_mode import NOT_MEASURED
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.ci_unit_step import _UNIT_JOB_NAME, _UNIT_STEP_NAME
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review import local_tests, targeted_local_tests
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs, inspect_ci

HEAD = "targeted-head"
CHANGED = frozenset({"src/pkg/app.py"})


class _Recorder:
    def __init__(self, result: Any = None) -> None:
        self.result = result
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        return self.result


def _measured(rate: float | None, *, mode: str = "targeted", exit_code: int = 0) -> TestMeasurement:
    passed = None if rate is None else int(rate * 10)
    failed = None if rate is None else 10 - passed
    return TestMeasurement(rate, passed, failed, None if rate is None else 0, exit_code, None, "tail", mode=mode)


def _inspection_inputs(
    tmp_path: Path,
    probe: dict[str, Any],
    gate: local_tests._ReviewTestGate,
) -> CiInspectionInputs:
    return CiInspectionInputs(
        repo_dir=str(tmp_path),
        review_target="feature",
        proxy_env={},
        github=SimpleNamespace(available=False),
        test_gate=gate,
        ci_policy=CiWaitPolicy(budget_seconds=0.0, poll_interval=0.0),
        probe_ci=lambda: dict(probe),
        wait_registration=lambda *_a, **_k: None,
        pr_allowed=False,
        ci_registration_timeout=0.0,
        ci_poll_interval=0.0,
        clock=lambda: 0.0,
        sleep=lambda _s: None,
    )


def _bind_review_seams(
    monkeypatch: pytest.MonkeyPatch,
    *,
    measure: _Recorder,
    reader: _Recorder,
) -> None:
    request = functools.partial(targeted_local_tests._review_test_request, changed_paths_since=reader)
    monkeypatch.setattr(local_tests, "run_measurement", measure)
    monkeypatch.setattr(local_tests, "_targeted_request", request)
    monkeypatch.setattr(local_tests, "_review_failure_loop", _Recorder())
    monkeypatch.setattr(local_tests, "run_git", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=f"{HEAD}\n"))


@pytest.mark.parametrize(
    "probe",
    [
        {"source": "local_tests", "total": 1, "passed": 1, "failed": 0, "pending": 0, "all_passed": True},
        {"source": "github_cli", "total": 0, "passed": 0, "failed": 0, "pending": 0, "all_passed": False},
    ],
    ids=["local-tests-without-ci", "github-cli-zero-checks"],
)
def test_passing_targeted_run_without_pr_ci_halts_as_not_measured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe: dict[str, Any]
) -> None:
    measure = _Recorder(_measured(1.0, mode="targeted"))
    reader = _Recorder(CHANGED)
    _bind_review_seams(monkeypatch, measure=measure, reader=reader)
    context = FlowContext(repo_dir=str(tmp_path), targeted_execute_tests=True, targeted_review_tests=True)
    gate = local_tests._ReviewTestGate(context, str(tmp_path), pr_head=lambda _t: None)

    result = inspect_ci(_inspection_inputs(tmp_path, probe, gate), context)

    assert result.tests_failed is False
    assert result.tests_not_measured is True
    assert result.ci_status["source"] == probe["source"]
    assert result.ci_status["measured"] is False
    assert result.ci_status["all_passed"] is False
    assert measure.calls == [((str(tmp_path),), {"targeted": (["src/pkg/app.py"], [])})]


@pytest.mark.parametrize("stage_3_mode", ["targeted", "full"])
def test_targeted_review_waits_for_ci_registration_after_targeted_stage_3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage_3_mode: str
) -> None:
    measure = _Recorder(_measured(1.0, mode="targeted"))
    reader = _Recorder(CHANGED)
    _bind_review_seams(monkeypatch, measure=measure, reader=reader)
    stage_3_targeted = stage_3_mode == "targeted"
    context = FlowContext(repo_dir=str(tmp_path), targeted_execute_tests=stage_3_targeted, targeted_review_tests=True)
    context.stage_results["execute"] = StageResult(
        stage=FlowStage.EXECUTE,
        status=StageStatus.SUCCESS,
        payload={"head_sha": HEAD, "test_pass_rate": 1.0, "test_exit_code": 0, "test_mode": stage_3_mode},
    )
    gate = local_tests._ReviewTestGate(context, str(tmp_path), pr_head=lambda _t: HEAD)
    assert gate.needs_ci_registration() is False
    wait_registration = _Recorder()
    unit_jobs_json = json.dumps(
        {"jobs": [{"name": _UNIT_JOB_NAME, "steps": [{"name": _UNIT_STEP_NAME, "conclusion": "success"}]}]}
    )
    fake_github = SimpleNamespace(
        available=True,
        gh=lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=unit_jobs_json, stderr=""),
    )
    no_checks = {"source": "github_cli", "total": 0, "passed": 0, "failed": 0, "pending": 0, "all_passed": False}
    green_ci = {
        "source": "github_cli",
        "total": 1,
        "passed": 1,
        "failed": 0,
        "pending": 0,
        "all_passed": True,
        "checks": [
            {
                "name": _UNIT_JOB_NAME,
                "bucket": "pass",
                "state": "SUCCESS",
                "link": "https://github.com/org/repo/actions/runs/9001/job/1",
            }
        ],
    }
    inputs = CiInspectionInputs(
        repo_dir=str(tmp_path),
        review_target="feature",
        proxy_env={},
        github=fake_github,
        test_gate=gate,
        ci_policy=CiWaitPolicy(budget_seconds=0.0, poll_interval=0.0),
        probe_ci=lambda: dict(green_ci if wait_registration.calls else no_checks),
        wait_registration=wait_registration,
        pr_allowed=True,
        ci_registration_timeout=30.0,
        ci_poll_interval=1.0,
        clock=lambda: 0.0,
        sleep=lambda _s: None,
    )

    result = inspect_ci(inputs, context)

    assert len(wait_registration.calls) == 1
    assert result.ci_green is True
    assert result.tests_not_measured is False
    assert measure.calls == []


def test_empty_selection_halts_as_not_measured_and_never_runs_full_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    measure = _Recorder(NOT_MEASURED)
    reader = _Recorder(frozenset())
    _bind_review_seams(monkeypatch, measure=measure, reader=reader)
    context = FlowContext(repo_dir=str(tmp_path), targeted_execute_tests=True, targeted_review_tests=True)
    gate = local_tests._ReviewTestGate(context, str(tmp_path), pr_head=lambda _t: None)
    probe = {"source": "local_tests", "total": 1, "passed": 1, "failed": 0, "pending": 0, "all_passed": True}

    result = inspect_ci(_inspection_inputs(tmp_path, probe, gate), context)

    assert result.tests_not_measured is True
    assert result.ci_status["measured"] is False
    assert result.ci_status["all_passed"] is False
    assert measure.calls == [((str(tmp_path),), {"targeted": ([], [])})]


def test_failed_changed_path_lookup_ends_as_not_measured_without_full_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    measure = _Recorder(NOT_MEASURED)
    reader = _Recorder(None)
    _bind_review_seams(monkeypatch, measure=measure, reader=reader)
    context = FlowContext(repo_dir=str(tmp_path), targeted_execute_tests=True, targeted_review_tests=True)
    gate = local_tests._ReviewTestGate(context, str(tmp_path), pr_head=lambda _t: None)
    probe = {"source": "local_tests", "total": 1, "passed": 1, "failed": 0, "pending": 0, "all_passed": True}

    result = inspect_ci(_inspection_inputs(tmp_path, probe, gate), context)

    assert result.tests_not_measured is True
    assert measure.calls == [((str(tmp_path),), {"targeted": ([], [])})]


def test_deferred_background_suite_under_targeted_review_never_starts_full_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    measure = _Recorder(NOT_MEASURED)
    reader = _Recorder(CHANGED)
    _bind_review_seams(monkeypatch, measure=measure, reader=reader)
    monkeypatch.setattr(targeted_local_tests, "background_suite_deferred", lambda _ctx: True)
    context = FlowContext(repo_dir=str(tmp_path), targeted_execute_tests=True, targeted_review_tests=True)
    gate = local_tests._ReviewTestGate(context, str(tmp_path), pr_head=lambda _t: None)
    probe = {"source": "local_tests", "total": 1, "passed": 1, "failed": 0, "pending": 0, "all_passed": True}

    result = inspect_ci(_inspection_inputs(tmp_path, probe, gate), context)

    assert result.tests_not_measured is True
    assert measure.calls == [((str(tmp_path),), {"targeted": ([], [])})]
    assert reader.calls == []


def test_explicit_full_review_mode_routes_to_full_suite_seam(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    measure = _Recorder(_measured(1.0, mode="full"))
    reader = _Recorder(CHANGED)
    _bind_review_seams(monkeypatch, measure=measure, reader=reader)
    context = FlowContext(repo_dir=str(tmp_path), targeted_execute_tests=False, targeted_review_tests=False)
    gate = local_tests._ReviewTestGate(context, str(tmp_path), pr_head=lambda _t: None)
    probe = {"source": "local_tests", "total": 1, "passed": 1, "failed": 0, "pending": 0, "all_passed": True}

    result = inspect_ci(_inspection_inputs(tmp_path, probe, gate), context)

    assert result.tests_failed is False
    assert result.tests_not_measured is False
    assert result.ci_status["all_passed"] is True
    assert measure.calls == [((str(tmp_path),), {})]
    assert reader.calls == []
