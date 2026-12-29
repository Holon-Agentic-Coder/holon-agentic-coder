from __future__ import annotations

from typing import Any

from sandbox_executor.flow.review.head_test_evidence import TEST_SOURCE_CI_HEAD


def _mark_local_tests_unmeasured(ci_status: dict[str, Any]) -> None:
    ci_status.update(all_passed=False, passed=0, failed=0, skipped=1, measured=False)
    ci_status["checks"] = [{"name": "local_tests", "bucket": "skipping", "state": "NOT_MEASURED"}]


def apply_local_test_evidence(
    ci_status: dict[str, Any],
    tests_failed: bool,
    test_pass_rate: float | None,
    dry_run: bool,
    unmeasured_blocks: bool,
) -> bool:
    if ci_status.get("source") != "local_tests":
        return False
    unmeasured = test_pass_rate is None or ci_status.get("test_mode") == "targeted"
    if tests_failed:
        ci_status.update(all_passed=False, passed=0, failed=1)
        ci_status["checks"] = [{"name": "local_tests", "bucket": "fail", "state": "FAILURE"}]
    elif unmeasured and dry_run:
        ci_status["measured"] = False
    elif unmeasured and unmeasured_blocks:
        _mark_local_tests_unmeasured(ci_status)
        return True
    return False


class _HeadTestGate:
    def __init__(self, test_gate: Any, *, ci_ran_no_unit_job: bool) -> None:
        self._test_gate = test_gate
        self._ci_ran_no_unit_job = ci_ran_no_unit_job
        self.read_no_rate = False

    def evidence(self, ci_status: dict[str, Any], *, dry_run: bool = False) -> tuple[float | None, bool]:
        gate_rate, tests_failed = self._test_gate.evidence(ci_status, dry_run=dry_run)
        if self._ci_ran_no_unit_job and ci_status.get("test_source") == TEST_SOURCE_CI_HEAD:
            # why: green checks without a unit job tested nothing, so the Stage 3 or local result decides; the first
            # why: read has already matched the checks to this head, and hiding the pass makes the gate look past them.
            judged = {**ci_status, "all_passed": False}
            gate_rate, tests_failed = self._test_gate.evidence(judged, dry_run=dry_run)
            ci_status.update(judged, all_passed=not tests_failed)
        self.read_no_rate = gate_rate is None
        return gate_rate, tests_failed


def _apply_guarded_test_evidence(
    test_gate: Any,
    ci_status: dict[str, Any],
    dry_run: bool,
    blocked: bool,
    unmeasured_blocks: bool,
) -> tuple[bool, bool]:
    if not dry_run and blocked:
        return False, False
    gate_rate, tests_failed = test_gate.evidence(ci_status, dry_run=dry_run)
    not_measured = apply_local_test_evidence(ci_status, tests_failed, gate_rate, dry_run, unmeasured_blocks)
    return tests_failed, not_measured
