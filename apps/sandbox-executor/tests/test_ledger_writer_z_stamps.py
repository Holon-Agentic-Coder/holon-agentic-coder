from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from sandbox_executor.entrypoint import review_loop
from sandbox_executor.flow import FlowContext, admission
from sandbox_executor.flow.admission_decision import AdmissionDecision
from sandbox_executor.flow.review import (
    approval_carry_over,
    ci_failure_routing,
    conflict_gate,
    consensus_withdrawal,
    loop_finalize,
    loop_resolver_step,
    loop_runtime,
    posting,
    rejected_attempt_record,
    resolver,
)
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.posting import PostRequest
from sandbox_executor.flow.review.records import _review_row
from sandbox_executor.flow.review.resolver_normalize import ResolverOutcome
from sandbox_executor.flow.stages import integration, plan_decision, sync_conflict, touch_set_guard
from sandbox_executor.knowledge import ledger_sync
from sandbox_executor.knowledge.records import Verdict, _reconciliation_event, _ttl_expiration_event
from sandbox_executor.ledger.order import parse_created_at
from sandbox_executor.resolver_evidence import REJECTED
from sandbox_executor.review_report_dispositions import FindingDisposition


def _assert_z_utc(created_at: object) -> None:
    assert isinstance(created_at, str)
    assert created_at.endswith("Z")
    instant = parse_created_at(created_at)
    assert instant is not None
    assert instant.utcoffset() == timedelta(0)


def _ledger_row(ledger_file: Path) -> dict:
    return json.loads(ledger_file.read_text().strip())


def test_review_loop_preparation_failure_created_at_is_z(tmp_path: Path) -> None:
    ledger_file = tmp_path / "executions.jsonl"
    review_loop._record_preparation_failure(str(tmp_path), "pr#1", "validate", "boom", ledger_file=str(ledger_file))
    _assert_z_utc(_ledger_row(ledger_file)["created_at"])


def test_admission_override_created_at_is_z(tmp_path: Path, monkeypatch) -> None:
    captured: dict[str, dict] = {}
    monkeypatch.setattr(
        admission,
        "_append_ledger_row",
        lambda context, branch, name, row, message: captured.update({"row": row}) or None,
    )
    context = FlowContext(repo_dir=str(tmp_path), plan_branch="I-1-x/P-1-A/_", agent="a", model="m")
    admission._record_admission_override(context, AdmissionDecision(admitted=True, reason="overlap"))
    _assert_z_utc(captured["row"]["created_at"])


def test_approval_carry_over_created_at_is_z() -> None:
    carry = approval_carry_over.CarryOver(approved_head="a" * 40, merged_head="b" * 40, fingerprint="fp")
    _assert_z_utc(approval_carry_over.carry_over_record("pr#1", carry)["created_at"])


def test_ci_failure_routing_created_at_is_z(tmp_path: Path) -> None:
    context = FlowContext(repo_dir=str(tmp_path), agent="a", model="m")
    last = {"head_sha": "a" * 40, "classification": "flaky", "decision": "rerun"}
    _assert_z_utc(ci_failure_routing._routing_row(context, last)["created_at"])


def test_conflict_gate_created_at_is_z() -> None:
    gate = conflict_gate._ConflictGateResult(conflicting=True, blocked_reason="conflict")
    _assert_z_utc(conflict_gate._gate_record("pr#1", gate)["created_at"])


def test_consensus_withdrawal_created_at_is_z(tmp_path: Path) -> None:
    context = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1-x/P-1-A/E-1-A/_", agent="a", model="m")
    record = {"head_sha": "b" * 40, "runs": []}
    _assert_z_utc(consensus_withdrawal._withdrawal_row(context, "a" * 40, record, False, "rerun")["created_at"])


def test_loop_finalize_summary_created_at_is_z(tmp_path: Path) -> None:
    ledger_file = tmp_path / "executions.jsonl"
    (tmp_path / "holon-knowledge" / ".index").mkdir(parents=True)
    context = FlowContext(repo_dir=str(tmp_path), agent="a", model="m")
    runtime = SimpleNamespace(
        context=context,
        review_target="pr#1",
        exec_file=str(ledger_file),
        repo_dir=str(tmp_path),
        effective_dry_run=False,
    )
    state = _ReviewLoopState(first_label=1, last_label=1, budget=1, iteration=1)
    loop_finalize._record_final_ledger_rows(runtime, state, [], None)
    summary_rows = [
        json.loads(line)
        for line in ledger_file.read_text().splitlines()
        if json.loads(line).get("entry_type") == "summary"
    ]
    assert summary_rows
    _assert_z_utc(summary_rows[0]["created_at"])


def test_loop_runtime_iteration_record_created_at_is_z() -> None:
    state = _ReviewLoopState(first_label=1, last_label=1, budget=1, iteration=1)
    row = loop_runtime._build_iteration_action_record(state, "pr#1", "", "ACT-1", "REV-1-1")
    _assert_z_utc(row["created_at"])


def test_rejected_attempt_created_at_is_z(tmp_path: Path) -> None:
    ledger_file = tmp_path / "executions.jsonl"
    context = FlowContext(repo_dir=str(tmp_path), agent="a", model="m")
    outcome = ResolverOutcome(test_summary="1 failed", failed_tests=("tests/x.py::test_a",))
    rejected_attempt_record._record_rejected_attempt(context, str(ledger_file), "pr#1", 1, outcome)
    _assert_z_utc(_ledger_row(ledger_file)["created_at"])


def test_resolver_disposition_row_created_at_is_z() -> None:
    disposition = FindingDisposition(
        id="F-1",
        severity="important",
        path="x.py",
        line=1,
        summary="s",
        disposition=REJECTED,
        rejection_reason="no convergence",
    )
    row = resolver._build_disposition_action_row("pr#1", 1, disposition, "ACT-1")
    _assert_z_utc(row["created_at"])


def test_integration_superseding_row_created_at_is_z() -> None:
    payload = {"plan_branch": "I-1-x/P-1-A/_", "children_progress": []}
    row = integration._superseding_row({}, payload)
    _assert_z_utc(row["created_at"])


def test_plan_decision_backfill_created_at_is_z(tmp_path: Path, monkeypatch) -> None:
    captured: dict[str, dict] = {}
    monkeypatch.setattr(
        plan_decision,
        "_append_ledger_row",
        lambda context, branch, name, row, message: captured.update({"row": row}) or None,
    )
    context = FlowContext(repo_dir=str(tmp_path), plan_branch="I-1-x/P-1-A/_", agent="a", model="m")
    plan_decision._backfill_plan_row(context, {"plan_id": "P-1"}, plan_decision.DecompositionDecision(decision="keep"))
    _assert_z_utc(captured["row"]["created_at"])


def test_sync_conflict_superseding_row_created_at_is_z() -> None:
    row = sync_conflict._superseding_success_row({}, "E-1-A", ["x.py"])
    _assert_z_utc(row["created_at"])


def test_touch_set_guard_failure_row_created_at_is_z() -> None:
    row = touch_set_guard.superseding_failure_row({}, "failed", "reason", "summary")
    _assert_z_utc(row["created_at"])


def test_ledger_sync_index_row_fallback_created_at_is_z() -> None:
    indexed = ledger_sync.index_row(0, "{}", {"action_id": "ACT-1"})
    _assert_z_utc(indexed.created_at)


def test_ledger_sync_index_row_keeps_supplied_created_at() -> None:
    indexed = ledger_sync.index_row(0, "{}", {"action_id": "ACT-1", "created_at": "2024-01-01T00:00:00.000Z"})
    assert indexed.created_at == "2024-01-01T00:00:00.000Z"


def test_knowledge_reconciliation_event_created_at_is_z() -> None:
    event = _reconciliation_event("ACT-1", Verdict.SUCCESS, "done")
    _assert_z_utc(event["created_at"])


def test_knowledge_ttl_expiration_event_created_at_is_z() -> None:
    event = _ttl_expiration_event("ACT-2", 14)
    _assert_z_utc(event["created_at"])


def test_posting_action_record_created_at_is_z(tmp_path: Path) -> None:
    request = PostRequest(
        repo_dir=str(tmp_path),
        review_target="pr#1",
        consensus_data={},
        proxy_env=None,
        reviewers=[],
        title="t",
        iteration=1,
    )
    record, posted = posting._posting_action_record(request, {"error": "boom"})
    assert not posted
    _assert_z_utc(record["created_at"])


def test_review_row_created_at_is_z() -> None:
    row = _review_row(
        "ACT-FIND",
        "pr#1",
        1,
        "action",
        "failure",
        severity="important",
        finding_ids=None,
        labels=["review"],
        error_context=None,
    )
    _assert_z_utc(row["created_at"])


def test_widen_touch_set_row_created_at_is_z(monkeypatch) -> None:
    captured: dict[str, str] = {}

    def capture_created_at(plan_rows, effective, decision, request, created_at):
        captured["created_at"] = created_at
        return None

    monkeypatch.setattr(loop_resolver_step, "widened_plan_row", capture_created_at)
    facts = SimpleNamespace(rows=[], effective=None)
    outcome = loop_resolver_step._widen_touch_set(
        SimpleNamespace(), SimpleNamespace(), SimpleNamespace(), SimpleNamespace(), facts
    )
    assert outcome
    _assert_z_utc(captured["created_at"])
