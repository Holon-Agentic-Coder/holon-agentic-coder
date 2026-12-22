from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review import local_tests, loop_resolver_step
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs, inspect_ci
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.resolver_normalize import ResolverOutcome
from sandbox_executor.flow.review.resolver_test_head import (
    _resolver_measured_note,
    _resolver_reuse_note,
    _resolver_verified_head,
)
from sandbox_executor.review_target import ReviewTarget

GREEN = {"all_passed": True, "passed": 1, "failed": 0, "pending": 0, "total": 1, "source": "github_cli"}


class _CountingGate:
    def __init__(self, tests_failed: bool = False) -> None:
        self.tests_failed = tests_failed
        self.evidence_calls = 0

    def evidence(self, ci_status: dict[str, Any], dry_run: bool = False) -> tuple[float, bool]:
        del ci_status, dry_run
        self.evidence_calls += 1
        return (0.0 if self.tests_failed else 1.0), self.tests_failed

    def needs_ci_registration(self) -> bool:
        return False


class _CallRecorder:
    def __init__(self, return_value: Any = None) -> None:
        self.return_value = return_value
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        return self.return_value


def _measurement(rate: float | None, exit_code: int = 0, error: str | None = None) -> TestMeasurement:
    passed = None if rate is None else int(rate * 10)
    failed = None if rate is None else 10 - passed
    return TestMeasurement(rate, passed, failed, 0 if rate is not None else None, exit_code, error, "")


def _inputs(ci: dict[str, Any], **kwargs: Any) -> CiInspectionInputs:
    base: dict[str, Any] = {
        "repo_dir": "/repo",
        "review_target": "feature",
        "proxy_env": {},
        "github": SimpleNamespace(available=False),
        "test_gate": _CountingGate(),
        "ci_policy": CiWaitPolicy(60.0, 1.0, clock=lambda: 0.0, sleep=lambda _s: None),
        "probe_ci": lambda: dict(ci),
        "wait_registration": _CallRecorder(),
        "pr_allowed": False,
        "ci_registration_timeout": 30.0,
        "ci_poll_interval": 1.0,
        "clock": lambda: 0.0,
        "sleep": lambda _s: None,
    }
    return CiInspectionInputs(**{**base, **kwargs})


@pytest.fixture(autouse=True)
def no_failure_loop(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(local_tests, "_review_failure_loop", lambda *_: None)


def _patch_git_head(monkeypatch: pytest.MonkeyPatch, head: str) -> list[str]:
    current = [head]
    monkeypatch.setattr(
        local_tests, "run_git", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=f"{current[0]}\n")
    )
    return current


def _gate(tmp_path: Path, payload: dict[str, Any] | None = None) -> local_tests._ReviewTestGate:
    ctx = FlowContext(repo_dir=str(tmp_path), token_reduce=False)
    if payload is not None:
        ctx.stage_results["execute"] = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload=payload)
    return local_tests._ReviewTestGate(ctx, str(tmp_path))


def test_the_deferred_container_skips_local_tests_on_the_fast_probe(tmp_path):
    gate = _CountingGate(tests_failed=True)
    result = inspect_ci(
        _inputs(GREEN, reviewer_objected=True, defer_ci_settle=True, test_gate=gate),
        FlowContext(repo_dir=str(tmp_path), token_reduce=False),
    )

    assert gate.evidence_calls == 0
    assert (result.tests_failed, result.ci_green, result.ci_finding, result.decides) == (False, None, False, True)


def test_the_deferred_container_skips_local_tests_after_the_review(tmp_path):
    gate = _CountingGate(tests_failed=True)
    result = inspect_ci(
        _inputs(GREEN, defer_ci_settle=True, test_gate=gate), FlowContext(repo_dir=str(tmp_path), token_reduce=False)
    )

    assert gate.evidence_calls == 0
    assert (result.tests_failed, result.ci_green, result.ci_finding, result.decides) == (False, True, False, True)


def test_the_deferred_container_skips_local_tests_on_the_fallback_probe(tmp_path):
    gate = _CountingGate(tests_failed=True)
    result = inspect_ci(
        _inputs(GREEN, is_dirty=True, defer_ci_settle=True, test_gate=gate),
        FlowContext(repo_dir=str(tmp_path), token_reduce=False),
    )

    assert gate.evidence_calls == 0
    assert (result.tests_failed, result.ci_green, result.ci_finding, result.decides) == (False, True, False, True)


@pytest.mark.parametrize("probe_kwargs", [{}, {"reviewer_objected": True}, {"is_dirty": True}])
def test_an_undeferred_run_still_gates_on_local_tests(probe_kwargs):
    gate = _CountingGate(tests_failed=True)
    result = inspect_ci(
        _inputs(GREEN, test_gate=gate, **probe_kwargs), FlowContext(repo_dir="/unused-gateless", token_reduce=False)
    )

    assert gate.evidence_calls == 1
    assert result.tests_failed is True


def test_a_deferred_run_still_reports_red_ci_as_a_finding(tmp_path):
    gate = _CountingGate(tests_failed=False)
    red = {**GREEN, "all_passed": False, "failed": 1}
    result = inspect_ci(
        _inputs(red, defer_ci_settle=True, test_gate=gate), FlowContext(repo_dir=str(tmp_path), token_reduce=False)
    )

    assert gate.evidence_calls == 0
    assert (result.ci_green, result.ci_finding) == (False, True)


@pytest.mark.parametrize(
    ("pushed", "tests_passed", "new_head", "expected"),
    [
        (True, True, "abcdef1234567", "abcdef1234567"),
        (True, True, "  abcdef1  ", "abcdef1"),
        (False, True, "abcdef1234567", ""),
        (True, False, "abcdef1234567", ""),
        (False, False, "abcdef1234567", ""),
        (True, True, "", ""),
        (True, True, "   ", ""),
    ],
)
def test_only_a_pushed_tests_passed_head_verifies(pushed, tests_passed, new_head, expected):
    assert _resolver_verified_head(pushed, tests_passed, new_head) == expected


def test_the_reuse_note_names_the_short_sha():
    assert "abcdef1" in _resolver_reuse_note("abcdef1234567")
    assert "pytest" in _resolver_reuse_note("abcdef1234567")


def test_the_measured_note_names_the_short_sha_and_the_measured_run():
    assert "abcdef1" in _resolver_measured_note("abcdef1234567")
    assert "already passed the local pytest suite" in _resolver_measured_note("abcdef1234567")


def test_a_recorded_resolver_head_still_gates_locally_until_the_ledger_commit(tmp_path, monkeypatch):
    run = _CallRecorder(return_value=_measurement(1.0, 0))
    monkeypatch.setattr(local_tests, "run_measurement", run)
    _patch_git_head(monkeypatch, "resolverhead1")
    gate = _gate(tmp_path)

    gate.record_resolver_passed_head("resolverhead1", pushed=True, tests_passed=True)
    probe = {"source": "local_tests"}
    rate, failed = gate.evidence(probe)

    assert len(run.calls) == 1
    assert (rate, failed) == (1.0, False)
    assert probe["test_source"] == "review_local"


def test_an_empty_or_unpushed_head_is_never_recorded(tmp_path):
    gate = _gate(tmp_path)
    gate.record_resolver_passed_head("", pushed=True, tests_passed=True)
    gate.record_resolver_passed_head("code-sha", pushed=False, tests_passed=True)
    gate.record_resolver_passed_head("code-sha", pushed=True, tests_passed=False)

    assert gate._resolver_passed_heads == set()


def _drive_resolver_push(
    monkeypatch: pytest.MonkeyPatch, gate: local_tests._ReviewTestGate, summary: str | None
) -> None:
    state = _ReviewLoopState.create(1, 5, False)
    state.resolved_target = ReviewTarget(raw="feat/pr", head_sha="base-sha", base_branch="main", head_branch="feat/pr")
    rt = SimpleNamespace(
        effective_dry_run=True,
        ci_seams={},
        run_resolver_fn=None,
        context=FlowContext(repo_dir="/unused-rt", token_reduce=False),
        recorder=SimpleNamespace(record=lambda _iteration, _dispositions: 0),
        test_gate=gate,
    )
    outcome = ResolverOutcome(head_sha="pushed-sha", pushed=True, tests_passed=True, test_summary=summary)
    monkeypatch.setattr(loop_resolver_step, "_invoke_resolver_pass", lambda *_a, **_k: outcome)

    loop_resolver_step._dispatch_and_apply(rt, state, [])


@pytest.mark.parametrize("summary", [None, "", "   "])
def test_a_pushed_head_without_a_test_summary_is_never_recorded(tmp_path, monkeypatch, summary):
    gate = _gate(tmp_path)

    _drive_resolver_push(monkeypatch, gate, summary)

    assert gate._resolver_passed_heads == set()


def test_a_pushed_head_with_a_test_summary_is_recorded(tmp_path, monkeypatch):
    gate = _gate(tmp_path)

    _drive_resolver_push(monkeypatch, gate, "4 passed")

    assert gate._resolver_passed_heads == {"pushed-sha"}


def test_a_locally_measured_resolver_head_reports_the_measured_result(tmp_path, monkeypatch):
    run = _CallRecorder(return_value=_measurement(1.0, 0))
    monkeypatch.setattr(local_tests, "run_measurement", run)
    _patch_git_head(monkeypatch, "resolverhead1")
    gate = _gate(tmp_path)
    disp = [{"id": "FIND-CI-001", "disposition": "rejected", "evidence": "tests/test_app.py::test_ok passed"}]

    gate.accept_resolver_evidence("resolverhead1", disp)
    probe = {"source": "local_tests"}
    rate, failed = gate.evidence(probe)

    assert (rate, failed) == (1.0, False)
    assert probe["test_source"] == "resolver_evidence"
    assert any("already passed the local pytest suite" in log for log in gate._context.logs)


def test_a_recorded_resolver_head_is_carried_across_a_ledger_commit(tmp_path, monkeypatch):
    run = _CallRecorder(return_value=_measurement(0.5, 1))
    monkeypatch.setattr(local_tests, "run_measurement", run)
    head = _patch_git_head(monkeypatch, "code-sha")
    gate = _gate(tmp_path)

    gate.record_resolver_passed_head("code-sha", pushed=True, tests_passed=True)
    gate.advance_ledger_head("code-sha", "ledger-sha")
    head[0] = "ledger-sha"
    probe = {"source": "local_tests"}
    rate, failed = gate.evidence(probe)

    assert run.calls == []
    assert (rate, failed) == (1.0, False)
    assert probe["test_source"] == "resolver_evidence"
    assert probe["test_head_sha"] == "ledger-sha"
    assert any("resolver_evidence" in log and "ledger-" in log for log in gate._context.logs)


def test_a_new_unverified_code_commit_reruns_local_tests(tmp_path, monkeypatch):
    run = _CallRecorder(return_value=_measurement(1.0, 0))
    monkeypatch.setattr(local_tests, "run_measurement", run)
    head = _patch_git_head(monkeypatch, "code-sha")
    gate = _gate(tmp_path)

    gate.record_resolver_passed_head("code-sha", pushed=True, tests_passed=True)
    gate.advance_ledger_head("code-sha", "ledger-sha")
    head[0] = "unverifiedsha"
    probe = {"source": "local_tests"}
    rate, failed = gate.evidence(probe)

    assert len(run.calls) == 1
    assert (rate, failed) == (1.0, False)
    assert probe["test_source"] == "review_local"


def test_stage_3_evidence_is_reused_on_its_head_without_a_local_run(tmp_path, monkeypatch):
    run = _CallRecorder(return_value=_measurement(0.5, 1))
    monkeypatch.setattr(local_tests, "run_measurement", run)
    _patch_git_head(monkeypatch, "stage3sha")
    payload = {"head_sha": "stage3sha", "test_pass_rate": 1.0, "exit_code": 0, "tests_passed": 4}
    gate = _gate(tmp_path, payload)

    probe = {"source": "local_tests"}
    rate, failed = gate.evidence(probe)

    assert run.calls == []
    assert (rate, failed) == (1.0, False)
    assert probe["test_source"] == "stage_3"


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {"head_sha": "other-sha", "test_pass_rate": 1.0, "test_exit_code": 0},
    ],
)
def test_missing_stage_3_evidence_falls_back_to_a_local_run(tmp_path, monkeypatch, payload):
    run = _CallRecorder(return_value=_measurement(1.0, 0))
    monkeypatch.setattr(local_tests, "run_measurement", run)
    _patch_git_head(monkeypatch, "stage3sha")
    gate = _gate(tmp_path, payload)

    probe = {"source": "local_tests"}
    rate, failed = gate.evidence(probe)

    assert len(run.calls) == 1
    assert (rate, failed) == (1.0, False)
    assert probe["test_source"] == "review_local"


def test_failed_stage_3_evidence_on_its_head_still_fails_the_gate(tmp_path, monkeypatch):
    run = _CallRecorder(return_value=_measurement(1.0, 0))
    monkeypatch.setattr(local_tests, "run_measurement", run)
    _patch_git_head(monkeypatch, "stage3sha")
    payload = {"head_sha": "stage3sha", "test_pass_rate": 0.5, "tests_failed": 5, "test_exit_code": 1}
    gate = _gate(tmp_path, payload)

    probe = {"source": "local_tests"}
    rate, failed = gate.evidence(probe)

    assert run.calls == []
    assert (rate, failed) == (0.5, True)
    assert probe["test_source"] == "stage_3"
