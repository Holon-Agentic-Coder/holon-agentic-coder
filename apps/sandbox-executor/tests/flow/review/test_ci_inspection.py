from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review import ci_inspection
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs, inspect_ci
from sandbox_executor.review_accounting import accounting_of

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
