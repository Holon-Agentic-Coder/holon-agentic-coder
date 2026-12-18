from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.calibration import ActualMetrics, PredictedMetrics, parse_actual_metrics
from sandbox_executor.calibration_outcome import record_exit_code

PREDICTED = PredictedMetrics(p_success=0.95, entropy=1.0, impact=50.0, cost=4.0, learning_value=2.0, ev=46.0)
PLAN_BRANCH = "I-t/P-t/_"


def _completed_process(returncode: int = 0, stdout: str = "", stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _fake_diff_subprocess(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
    if "diff" in cmd:
        return _completed_process(0, "1 file changed, 10 insertions(+), 2 deletions(-)\n")
    return _completed_process(0)


def _summary_row(**extra: Any) -> dict[str, Any]:
    return {
        "entry_type": "summary",
        "execution_id": "E-parity-1",
        "plan_branch": PLAN_BRANCH,
        "ledger_revision": 1,
        "created_at": "2026-12-18T01:00:00Z",
        **extra,
    }


def _parse_ledger(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any]) -> tuple[ActualMetrics, dict[str, Any]]:
    ledger = json.dumps(row) + "\n"
    monkeypatch.setattr("sandbox_executor.calibration.actual_evidence.read_git_file", lambda *_args, **_kwargs: ledger)
    monkeypatch.setattr("subprocess.run", _fake_diff_subprocess)
    return parse_actual_metrics("E-parity-1", PLAN_BRANCH, PREDICTED)


DECOMPOSED_MARKERS: list[dict] = [{"status": "decomposed"}, {"status": "decomposed", "integrated": False}]


@pytest.mark.parametrize("marker", DECOMPOSED_MARKERS)
def test_non_integrated_decomposed_row_reports_zero_exit_code_with_parity(
    monkeypatch: pytest.MonkeyPatch, marker: dict
) -> None:
    row = _summary_row(**marker)
    actual, _meta = _parse_ledger(monkeypatch, row)
    assert actual.exit_code == record_exit_code(row)
    assert actual.exit_code == 0
    assert actual.p_success == 0.0


def test_integrated_decomposed_row_reports_converged_success_with_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    row = _summary_row(status="decomposed", integrated=True)
    actual, _meta = _parse_ledger(monkeypatch, row)
    assert actual.exit_code == record_exit_code(row)
    assert actual.exit_code == 0
    assert actual.p_success == 1.0


def test_failed_row_without_exit_code_reports_one_with_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    row = _summary_row(status="failed")
    actual, _meta = _parse_ledger(monkeypatch, row)
    assert actual.exit_code == record_exit_code(row)
    assert actual.exit_code == 1


def test_failed_row_keeps_its_explicit_exit_code_with_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    row = _summary_row(status="failed", exit_code=3)
    actual, _meta = _parse_ledger(monkeypatch, row)
    assert actual.exit_code == record_exit_code(row)
    assert actual.exit_code == 3
