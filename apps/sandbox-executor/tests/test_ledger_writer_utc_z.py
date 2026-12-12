from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from sandbox_executor.decomposition_rule import DecompositionDecision
from sandbox_executor.entrypoint import review_loop
from sandbox_executor.flow import admission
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
    records,
    rejected_attempt_record,
    resolver,
)
from sandbox_executor.flow.review.approval_carry_over import CarryOver
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.posting import PostRequest
from sandbox_executor.flow.review.resolver_normalize import ResolverOutcome
from sandbox_executor.flow.stages import integration, plan_decision, sync_conflict, touch_set_guard
from sandbox_executor.knowledge import ledger_sync
from sandbox_executor.knowledge import records as knowledge_records
from sandbox_executor.review_report import FindingDisposition


def _assert_canonical_z(value: Any) -> None:
    assert isinstance(value, str)
    assert value.endswith("Z")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    assert parsed.utcoffset() == timedelta(0)


def test_review_loop_preparation_failure_created_at_is_canonical_z(tmp_path, monkeypatch) -> None:
    captured: list[dict[str, Any]] = []

    def fake_append(ledger_file: str, record: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        captured.append(record)
        return record

    monkeypatch.setattr(review_loop, "try_append_action_record", fake_append)
    review_loop._record_preparation_failure(str(tmp_path), "PR-1", "validate", "boom", str(tmp_path / "exec.jsonl"))
    _assert_canonical_z(captured[0]["created_at"])


def test_admission_override_row_created_at_is_canonical_z(monkeypatch) -> None:
    captured: list[dict[str, Any]] = []

    def fake_append(context: Any, branch: str, file: str, row: dict[str, Any], message: str) -> str:
        captured.append(row)
        return ""

    monkeypatch.setattr(admission, "_append_ledger_row", fake_append)
    context = SimpleNamespace(plan_branch="holon/I-1/P-1/E-1", intent_branch=None, intent_data={})
    decision = AdmissionDecision(admitted=False, overridden=True, reason="allow overlap")
    admission._record_admission_override(context, decision)
    _assert_canonical_z(captured[0]["created_at"])


def test_carry_over_record_created_at_is_canonical_z() -> None:
    record = approval_carry_over.carry_over_record("PR-1", CarryOver("aaa", "bbb", "fp-1"))
    _assert_canonical_z(record["created_at"])


def test_ci_failure_routing_row_created_at_is_canonical_z() -> None:
    context = SimpleNamespace(execution_branch="holon/I-1/P-1/E-1")
    last = {"head_sha": "abc123", "classification": "flaky", "decision": "RETRY"}
    row = ci_failure_routing._routing_row(context, last)
    _assert_canonical_z(row["created_at"])


def test_conflict_gate_record_created_at_is_canonical_z() -> None:
    gate = conflict_gate._ConflictGateResult(True, blocked_reason="conflicts with main")
    record = conflict_gate._gate_record("PR-1", gate)
    _assert_canonical_z(record["created_at"])


def test_consensus_withdrawal_row_created_at_is_canonical_z(monkeypatch) -> None:
    monkeypatch.setattr(consensus_withdrawal, "approved_fingerprint_of", lambda context: None)
    context = SimpleNamespace(execution_branch="holon/I-1/P-1/E-1")
    record = consensus_withdrawal._withdrawal_row(context, "aaa", {"head_sha": "bbb"}, False, "re-dispatch")
    _assert_canonical_z(record["created_at"])


def test_loop_finalize_summary_row_created_at_is_canonical_z(tmp_path, monkeypatch) -> None:
    captured: list[dict[str, Any]] = []

    def fake_append(line: str, entry: dict[str, Any], **kwargs: Any) -> None:
        captured.append(entry)

    monkeypatch.setattr(loop_finalize, "try_append_ledger_line", fake_append)
    monkeypatch.setattr(loop_finalize, "append_action_event", lambda record, **kwargs: record)
    context = SimpleNamespace(agent="agent", model="m1", plan_branch=None, log=lambda message: None)
    rt = SimpleNamespace(
        context=context,
        review_target="pr-1",
        exec_file=str(tmp_path / "exec.jsonl"),
        effective_dry_run=False,
        repo_dir=str(tmp_path),
    )
    state = _ReviewLoopState(first_label=0, last_label=1, budget=2, iteration=1, review_target="pr-1")
    loop_finalize._record_final_ledger_rows(rt, state, [], None)
    _assert_canonical_z(captured[0]["created_at"])


def test_loop_resolver_step_widening_timestamp_created_at_is_canonical_z(monkeypatch) -> None:
    captured: list[Any] = []

    def fake_widened_plan_row(*args: Any) -> None:
        captured.append(args[4])
        return None

    monkeypatch.setattr(loop_resolver_step, "widened_plan_row", fake_widened_plan_row)
    rt = SimpleNamespace(context=SimpleNamespace(execution_branch="holon/I-1/P-1/E-1"))
    state = _ReviewLoopState(first_label=0, last_label=0, budget=1, iteration=1)
    refusal = loop_resolver_step._widen_touch_set(
        rt,
        state,
        SimpleNamespace(finding_ids=["F-1"]),
        SimpleNamespace(),
        SimpleNamespace(rows=[], effective=None),
    )
    assert refusal is not None
    _assert_canonical_z(captured[0])


def test_loop_runtime_iteration_record_created_at_is_canonical_z() -> None:
    state = _ReviewLoopState(first_label=0, last_label=0, budget=1, iteration=1, review_target="pr-1")
    record = loop_runtime._build_iteration_action_record(state, "pr-1", "", "ACT-1", "REV-1")
    _assert_canonical_z(record["created_at"])


def test_posting_action_record_created_at_is_canonical_z(tmp_path) -> None:
    request = PostRequest(
        repo_dir=tmp_path,
        review_target="pr-1",
        consensus_data={},
        proxy_env=None,
        reviewers=[],
        title="title",
        iteration=1,
    )
    record, posted = posting._posting_action_record(request, {"official_review": {"success": True}})
    assert posted
    _assert_canonical_z(record["created_at"])


def test_review_row_created_at_is_canonical_z() -> None:
    row = records._review_row(
        "ACT-ITR",
        "pr-1",
        1,
        "Review Loop iteration 1 evaluation for pr-1",
        "success",
        severity=None,
        finding_ids=None,
        labels=["review"],
        error_context=None,
    )
    _assert_canonical_z(row["created_at"])


def test_rejected_attempt_record_created_at_is_canonical_z(monkeypatch) -> None:
    captured: list[dict[str, Any]] = []

    def fake_record(context: Any, exec_file: str, row: dict[str, Any]) -> None:
        captured.append(row)

    monkeypatch.setattr(rejected_attempt_record, "record_review_action", fake_record)
    outcome = ResolverOutcome(rejected_patch="patch.diff", failed_tests=("test_x",))
    rejected_attempt_record._record_rejected_attempt(
        SimpleNamespace(repo_dir="/tmp"), "/tmp/exec.jsonl", "pr-1", 1, outcome
    )
    _assert_canonical_z(captured[0]["created_at"])


def test_resolver_disposition_row_created_at_is_canonical_z() -> None:
    disposition = FindingDisposition(id="F-1", severity="important", path="a.py", line=1, summary="summary")
    row = resolver._build_disposition_action_row("pr-1", 1, disposition, None)
    _assert_canonical_z(row["created_at"])


def test_integration_superseding_row_created_at_is_canonical_z() -> None:
    row = integration._superseding_row(
        {"ledger_revision": 1, "entry_type": "summary"},
        {"children_progress": [], "plan_branch": "holon/I-1/P-1"},
    )
    _assert_canonical_z(row["created_at"])


def test_plan_decision_backfill_row_created_at_is_canonical_z(monkeypatch) -> None:
    captured: list[dict[str, Any]] = []

    def fake_append(context: Any, branch: str, file: str, row: dict[str, Any], message: str) -> None:
        captured.append(row)
        return None

    monkeypatch.setattr(plan_decision, "_append_ledger_row", fake_append)
    context = SimpleNamespace(plan_branch="holon/I-1/P-1", log=lambda message: None)
    decision = DecompositionDecision(decision="keep", entropy=1.0)
    plan_decision._backfill_plan_row(context, {"plan_id": "P-1", "ledger_revision": 2}, decision)
    _assert_canonical_z(captured[0]["created_at"])


def test_sync_conflict_superseding_row_created_at_is_canonical_z() -> None:
    row = sync_conflict._superseding_success_row({"ledger_revision": 1, "entry_type": "summary"}, "E-1", "main")
    _assert_canonical_z(row["created_at"])


def test_touch_set_guard_superseding_row_created_at_is_canonical_z() -> None:
    row = touch_set_guard.superseding_failure_row(
        {"ledger_revision": 1, "entry_type": "summary"}, "failed", "conflict", "pre-push sync conflict"
    )
    _assert_canonical_z(row["created_at"])


def test_ledger_sync_index_row_created_at_is_canonical_z() -> None:
    indexed = ledger_sync.index_row(0, "{}", {"action_id": "ACT-1", "outcome": "success"})
    _assert_canonical_z(indexed.created_at)


def test_knowledge_reconciliation_events_created_at_are_canonical_z(tmp_path) -> None:
    ledger_file = tmp_path / "executions.jsonl"
    stale = (datetime.now(UTC) - timedelta(days=30)).isoformat()
    ledger_file.write_text(
        json.dumps(
            {
                "action_id": "ACT-OLD",
                "verdict": "unknown",
                "outcome": "failure",
                "created_at": stale,
            }
        )
        + "\n"
    )
    result = knowledge_records.reconcile_records(
        ledger_path=str(ledger_file),
        max_age_days=14,
        target_action_id="ACT-OLD",
        verdict="success",
        reason="reconciled",
        db_path=str(tmp_path / "index.db"),
    )
    assert result == {"reconciled": 1, "expired": 1, "total_scanned": 1}
    events = [json.loads(line) for line in ledger_file.read_text().splitlines() if line.strip()]
    emitted = events[1:]
    assert {event["event_type"] for event in emitted} == {"reconciliation", "ttl_expiration"}
    for event in emitted:
        _assert_canonical_z(event["created_at"])
