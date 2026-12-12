from __future__ import annotations

from datetime import UTC
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.decomposition_rule import DecompositionDecision
from sandbox_executor.flow import FlowContext, admission_state
from sandbox_executor.flow import admission as admission_stage
from sandbox_executor.flow.admission_decision import AdmissionDecision
from sandbox_executor.flow.stages import integration, plan_decision, sync_conflict, touch_set_guard
from sandbox_executor.knowledge.ledger_sync import index_row
from sandbox_executor.ledger.order import parse_created_at

BRANCH = "I-1-demo/P-1-demo/_"


def _assert_zulu_utc(value: Any) -> None:
    assert isinstance(value, str) and value.endswith("Z")
    instant = parse_created_at(value)
    assert instant is not None and instant.tzinfo is UTC


def test_admission_state_stamp_is_zulu_utc() -> None:
    _assert_zulu_utc(admission_state.utc_now())


def test_admission_override_row_stamps_zulu_created_at(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(
        admission_stage, "_append_ledger_row", lambda _ctx, _branch, _file, row, _msg: captured.append(row) or None
    )
    context = FlowContext(repo_dir=str(tmp_path), plan_branch=BRANCH, intent_branch="I-1-demo/_")
    decision = AdmissionDecision(admitted=False, overridden=True, reason="overlap allowed")
    assert admission_stage._record_admission_override(context, decision) is None
    assert len(captured) == 1
    _assert_zulu_utc(captured[0]["created_at"])


def test_integration_superseding_row_stamps_zulu_created_at() -> None:
    summary = {"ledger_revision": 1, "execution_id": "E-1"}
    payload = {"plan_branch": BRANCH, "children_progress": [{"slug": "child"}]}
    row = integration._superseding_row(summary, payload)
    _assert_zulu_utc(row["created_at"])


def test_sync_conflict_superseding_row_stamps_zulu_created_at() -> None:
    row = sync_conflict._superseding_success_row({"ledger_revision": 1}, "E-1", ["src/a.py"])
    _assert_zulu_utc(row["created_at"])


def test_touch_set_guard_superseding_row_stamps_zulu_created_at() -> None:
    row = touch_set_guard.superseding_failure_row({"ledger_revision": 1}, "failed", "guard", "halted")
    _assert_zulu_utc(row["created_at"])


def test_plan_decision_backfill_row_stamps_zulu_created_at(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(
        plan_decision, "_append_ledger_row", lambda _ctx, _branch, _file, row, _msg: captured.append(row) or None
    )
    context = FlowContext(repo_dir=str(tmp_path), plan_branch=BRANCH)
    decision = DecompositionDecision(decision="execute", entropy=1.0, entropy_budget=10.0)
    assert plan_decision._backfill_plan_row(context, {"plan_id": "P-1-demo", "ledger_revision": 1}, decision) is None
    assert len(captured) == 1
    _assert_zulu_utc(captured[0]["created_at"])


def test_ledger_sync_fallback_created_at_is_zulu_utc() -> None:
    row = index_row(0, "{}", {})
    _assert_zulu_utc(row.created_at)


def test_ledger_sync_keeps_an_explicit_created_at() -> None:
    explicit = "2026-01-01T00:00:00.000Z"
    row = index_row(0, "{}", {"created_at": explicit})
    assert row.created_at == explicit
