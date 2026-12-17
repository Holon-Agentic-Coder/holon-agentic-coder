from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.entrypoint.test_failure_loop import LoopOutcome
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.review.local_test_excerpt import (
    attach_local_test_excerpt,
    failing_test_node_ids,
    local_test_excerpt,
    measured_failure_excerpt,
)
from sandbox_executor.review_report import ci_failure_finding

from tests.flow.github.test_ci import TestUnmeasuredTestsStopEarly as _Harness

HARNESS = _Harness()
HEAD = "head-under-review"
FAILING_ID = "tests/test_x.py::test_y"
FAILURE_OUTPUT = f"FAILED {FAILING_ID} - assert 1 == 2"
EXPECTED_EXCERPT = f"failing: {FAILING_ID}; {FAILURE_OUTPUT}"
CI_FAILURE_RECOMMENDATION = "Run linters and tests locally, apply fixes, and commit the changes."


class _ScriptedFailureLoop:
    def __init__(self, outcome: LoopOutcome) -> None:
        self._outcome = outcome

    def run(self, measurement: TestMeasurement, _output: str) -> LoopOutcome:
        return self._outcome


def _failing_measurement() -> TestMeasurement:
    return TestMeasurement(0.5, 1, 1, 0, 1, None, FAILURE_OUTPUT)


def _scripted_outcome(measurement: TestMeasurement) -> LoopOutcome:
    return LoopOutcome(
        status="fixable", measurement=measurement, classification="regression", failing_ids=(FAILING_ID,)
    )


def _install_measured_failure(monkeypatch: pytest.MonkeyPatch, measurement: TestMeasurement) -> None:
    monkeypatch.setattr(local_tests, "run_git", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=f"{HEAD}\n"))
    monkeypatch.setattr(local_tests, "run_measurement", lambda _repo_dir: measurement)
    monkeypatch.setattr(
        local_tests,
        "_review_failure_loop",
        lambda _repo_dir, _context: _ScriptedFailureLoop(_scripted_outcome(measurement)),
    )


def _gate_context(tmp_path: Path) -> FlowContext:
    return FlowContext(
        repo_dir=str(tmp_path),
        plan_branch="I-1-x/P-2-a-b/_",
        execution_branch="I-1-x/P-2-a-b/E-3-a-b/_",
    )


def test_measured_failure_excerpt_prefers_the_full_output() -> None:
    measurement = SimpleNamespace(full_output="full text", output_excerpt="excerpt")

    assert measured_failure_excerpt(measurement) == "full text"


def test_measured_failure_excerpt_falls_back_to_the_output_excerpt() -> None:
    measurement = SimpleNamespace(full_output="", output_excerpt="excerpt")

    assert measured_failure_excerpt(measurement) == "excerpt"


def test_measured_failure_excerpt_is_empty_when_both_fields_are_blank() -> None:
    measurement = SimpleNamespace(full_output="", output_excerpt="  ")

    assert measured_failure_excerpt(measurement) == ""


def test_measured_failure_excerpt_keeps_only_the_bounded_tail() -> None:
    measurement = SimpleNamespace(full_output="x" * 5000, output_excerpt="")

    assert measured_failure_excerpt(measurement) == "x" * 2000


def test_measured_failure_excerpt_redacts_token_shaped_secrets_in_the_full_output() -> None:
    secret = "sk_live_abcdefgh12345678"
    measurement = SimpleNamespace(full_output=f"boom {secret} here", output_excerpt="")

    excerpt = measured_failure_excerpt(measurement)

    assert secret not in excerpt
    assert "*******" in excerpt


def test_measured_failure_excerpt_redacts_token_shaped_secrets_in_the_output_excerpt() -> None:
    secret = "ghp_abcdefgh12345678"
    measurement = SimpleNamespace(full_output="", output_excerpt=f"boom {secret} here")

    assert secret not in measured_failure_excerpt(measurement)


def test_failing_test_node_ids_normalises_the_recorded_ids() -> None:
    ci_status = {"test_failure": {"failing_ids": [FAILING_ID, "", "  ", 7, "tests/b.py::test_b"]}}

    assert failing_test_node_ids(ci_status) == (FAILING_ID, "tests/b.py::test_b")


def test_failing_test_node_ids_are_empty_for_a_missing_or_malformed_key() -> None:
    assert failing_test_node_ids({}) == ()
    assert failing_test_node_ids({"test_failure": {"failing_ids": "tests/a.py"}}) == ()


def test_attach_local_test_excerpt_writes_the_key_only_for_a_non_empty_excerpt() -> None:
    with_key: dict[str, Any] = {}
    attach_local_test_excerpt(with_key, "boom")
    assert with_key["local_test_excerpt"] == "boom"

    untouched: dict[str, Any] = {}
    attach_local_test_excerpt(untouched, "  ")
    assert untouched == {}


def test_local_test_excerpt_is_empty_without_failing_ids_and_output() -> None:
    assert local_test_excerpt({}) == ""
    assert local_test_excerpt({"test_failure": {"failing_ids": [FAILING_ID]}}) == f"failing: {FAILING_ID}"


def test_a_failed_local_run_evidence_names_the_failing_tests_and_carries_the_excerpt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    measurement = _failing_measurement()
    _install_measured_failure(monkeypatch, measurement)
    context = _gate_context(tmp_path)
    gate = local_tests._ReviewTestGate(context, str(tmp_path))

    ci_status: dict[str, Any] = {}
    rate, failed = gate.evidence(ci_status)

    assert (rate, failed) == (0.5, True)
    assert ci_status["local_test_excerpt"] == EXPECTED_EXCERPT
    log = "\n".join(context.logs)
    assert FAILING_ID in log
    assert FAILURE_OUTPUT in log


def test_a_passing_local_run_attaches_no_excerpt_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    measurement = TestMeasurement(1.0, 2, 0, 0, 0, None, "2 passed in 0.1s")
    monkeypatch.setattr(local_tests, "run_git", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=f"{HEAD}\n"))
    monkeypatch.setattr(local_tests, "run_measurement", lambda _repo_dir: measurement)
    gate = local_tests._ReviewTestGate(_gate_context(tmp_path), str(tmp_path))

    ci_status: dict[str, Any] = {}
    rate, failed = gate.evidence(ci_status)

    assert (rate, failed) == (1.0, False)
    assert "local_test_excerpt" not in ci_status


def test_a_token_shaped_secret_in_full_output_never_reaches_the_attached_excerpt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "sk_live_abcdefgh12345678"
    measurement = TestMeasurement(0.5, 1, 1, 0, 1, None, f"FAILED {FAILING_ID} - {secret}")
    _install_measured_failure(monkeypatch, measurement)
    context = _gate_context(tmp_path)
    gate = local_tests._ReviewTestGate(context, str(tmp_path))

    ci_status: dict[str, Any] = {}
    gate.evidence(ci_status)

    assert secret not in ci_status["local_test_excerpt"]
    assert secret not in "\n".join(context.logs)


def test_the_finalized_ci_checks_record_carries_the_excerpt_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    measurement = _failing_measurement()
    _install_measured_failure(monkeypatch, measurement)
    ctx = HARNESS._ctx(tmp_path, {"exit_code": 0, "test_pass_rate": None})
    res, _probe, _sleep = HARNESS._loop(ctx, dict(HARNESS.LOCAL), gh=None, gh_available=True, ci_registration_timeout=0)

    assert res["ci_checks"]["test_source"] == "review_local"
    assert res["ci_checks"]["local_test_excerpt"] == EXPECTED_EXCERPT


def test_ci_failure_finding_without_an_excerpt_keeps_its_current_text() -> None:
    row = ci_failure_finding(2, ("local_tests",))

    assert row.id == "FIND-CI-002"
    assert row.summary == "CI checks failed in iteration 2: local_tests."
    assert row.recommendation == CI_FAILURE_RECOMMENDATION


def test_ci_failure_finding_with_an_excerpt_appends_it_to_the_recommendation() -> None:
    row = ci_failure_finding(2, (), excerpt=EXPECTED_EXCERPT)

    assert row.summary == "CI checks failed in iteration 2."
    assert row.recommendation == f"{CI_FAILURE_RECOMMENDATION} Measured failure evidence: {EXPECTED_EXCERPT}"
