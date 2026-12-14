from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.decomposition_rule import DECISION_EXECUTE, DecompositionDecision
from sandbox_executor.entrypoint import planner_helpers, review_loop_prepare
from sandbox_executor.entrypoint.execution_args import ExecutionArgs
from sandbox_executor.entrypoint.executor import run as executor_run
from sandbox_executor.entrypoint.executor import sub_intents
from sandbox_executor.entrypoint.planner_helpers import PlanContext
from sandbox_executor.flow import admission, admission_state
from sandbox_executor.flow.context import FlowContext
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
from sandbox_executor.flow.review.resolver_normalize import ResolverOutcome
from sandbox_executor.flow.stages import integration, plan_decision, sync_conflict, touch_set_guard
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.knowledge import ledger_sync
from sandbox_executor.knowledge import records as knowledge_records
from sandbox_executor.knowledge.records import Verdict
from sandbox_executor.ledger.order import parse_created_at
from sandbox_executor.resolver_evidence import OPEN
from sandbox_executor.review_report_dispositions import FindingDisposition

from tests.test_intent_creator import _run_intent_creator


def _assert_z_stamp(value: str) -> None:
    assert value.endswith("Z")
    parsed = parse_created_at(value)
    assert parsed is not None
    assert parsed.utcoffset() == timedelta(0)


def test_integration_superseding_row_stamps_z() -> None:
    row = integration._superseding_row({"ledger_revision": 1}, {"children_progress": [], "plan_branch": "I-1/P-1/_"})
    _assert_z_stamp(row["created_at"])


def test_sync_conflict_success_row_stamps_z() -> None:
    row = sync_conflict._superseding_success_row({"ledger_revision": 1}, "exec-1", ["a.py"])
    _assert_z_stamp(row["created_at"])


def test_touch_set_guard_failure_row_stamps_z() -> None:
    row = touch_set_guard.superseding_failure_row({"ledger_revision": 1}, "failed", "reason", "summary")
    _assert_z_stamp(row["created_at"])


def test_plan_decision_backfill_row_stamps_z(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, object]] = []

    def fake_append(context: FlowContext, branch: str, file_name: str, row: dict[str, object], message: str) -> None:
        captured.append(row)
        return None

    monkeypatch.setattr(plan_decision, "_append_ledger_row", fake_append)
    context = FlowContext(plan_branch="I-1/P-1/_")
    decision = DecompositionDecision(DECISION_EXECUTE)
    plan_decision._backfill_plan_row(context, {"plan_id": "P-1", "ledger_revision": 1}, decision)
    _assert_z_stamp(str(captured[0]["created_at"]))


def test_ledger_sync_index_row_fallback_stamps_z() -> None:
    indexed = ledger_sync.index_row(0, "{}", {})
    _assert_z_stamp(indexed.created_at)


def test_reconciliation_event_stamps_z() -> None:
    event = knowledge_records._reconciliation_event("act-1", Verdict.SUCCESS, None, datetime.now(UTC))
    _assert_z_stamp(event["created_at"])


def test_ttl_expiration_event_stamps_z() -> None:
    event = knowledge_records._ttl_expiration_event("act-1", 14, datetime.now(UTC))
    _assert_z_stamp(event["created_at"])


def test_carry_over_record_stamps_z() -> None:
    record = approval_carry_over.carry_over_record("1/2#3", CarryOver("head-a", "head-b", "fp-1"))
    _assert_z_stamp(record["created_at"])


def test_ci_failure_routing_row_stamps_z() -> None:
    context = FlowContext(execution_branch="I-1/P-1/_")
    row = ci_failure_routing._routing_row(context, {"head_sha": "abc", "classification": "test", "decision": "fix"})
    _assert_z_stamp(row["created_at"])


def test_conflict_gate_record_stamps_z() -> None:
    row = conflict_gate._gate_record("1/2#3", SimpleNamespace(blocked_reason="conflicts with main"))
    _assert_z_stamp(row["created_at"])


def test_consensus_withdrawal_row_stamps_z() -> None:
    context = FlowContext(execution_branch="I-1/P-1/_")
    row = consensus_withdrawal._withdrawal_row(context, "sha-a", {"head_sha": "sha-b", "runs": []}, False, "re-run")
    _assert_z_stamp(row["created_at"])


def test_loop_finalize_summary_row_stamps_z(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, object]] = []

    def fake_append_line(file_path: str, entry: dict[str, object], **kwargs: object) -> None:
        captured.append(entry)

    monkeypatch.setattr(loop_finalize, "try_append_ledger_line", fake_append_line)
    monkeypatch.setattr(loop_finalize, "append_action_event", lambda *args, **kwargs: None)
    runtime = SimpleNamespace(
        context=FlowContext(plan_branch="I-1/P-1/_"),
        review_target="I-1/P-1/_",
        effective_dry_run=False,
        exec_file=str(tmp_path / "executions.jsonl"),
        repo_dir=str(tmp_path),
    )
    state = _ReviewLoopState(first_label=1, last_label=2, budget=2, iteration=1)
    loop_finalize._record_final_ledger_rows(runtime, state, [], None)
    _assert_z_stamp(str(captured[0]["created_at"]))


def test_loop_iteration_action_record_stamps_z() -> None:
    state = _ReviewLoopState(first_label=1, last_label=2, budget=2, iteration=1)
    record = loop_runtime._build_iteration_action_record(state, "I-1/P-1/_", "", "ACT-1", "REV-1")
    _assert_z_stamp(record["created_at"])


def test_widen_touch_set_passes_z_stamp(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[str] = []

    def fake_widened_plan_row(rows: object, effective: object, decision: object, request: object, stamp: str) -> None:
        captured.append(stamp)
        return None

    monkeypatch.setattr(loop_resolver_step, "widened_plan_row", fake_widened_plan_row)
    runtime = SimpleNamespace(context=FlowContext(execution_branch="I-1/P-1/_"))
    state = SimpleNamespace(resolved_target=None)
    request = SimpleNamespace(finding_ids=())
    decision = SimpleNamespace()
    facts = SimpleNamespace(rows=[], effective=None)
    loop_resolver_step._widen_touch_set(runtime, state, request, decision, facts)
    _assert_z_stamp(captured[0])


def test_posting_action_record_stamps_z() -> None:
    request = SimpleNamespace(review_target="1/2#3", iteration=1)
    record, posted = posting._posting_action_record(request, {"dual_posted": True})
    assert posted
    _assert_z_stamp(record["created_at"])


def test_review_row_stamps_z() -> None:
    row = records._review_row(
        "ACT-FIND",
        "I-1/P-1/_",
        1,
        "finding",
        "failure",
        severity="critical",
        finding_ids=["F-1"],
        labels=["review"],
        error_context=None,
    )
    _assert_z_stamp(row["created_at"])


def test_rejected_attempt_row_stamps_z(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, object]] = []
    monkeypatch.setattr(rejected_attempt_record, "record_review_action", lambda ctx, path, row: captured.append(row))
    context = FlowContext(repo_dir="/tmp")
    outcome = ResolverOutcome(failed_tests=("tests/test_a.py::test_b",), test_summary="1 failed")
    rejected_attempt_record._record_rejected_attempt(context, "exec.jsonl", "I-1/P-1/_", 1, outcome)
    _assert_z_stamp(str(captured[0]["created_at"]))


def test_disposition_action_row_stamps_z() -> None:
    disposition = FindingDisposition(
        id="F-1", severity="critical", path="a.py", line=None, summary="s", disposition=OPEN
    )
    row = resolver._build_disposition_action_row("I-1/P-1/_", 1, disposition, None)
    _assert_z_stamp(row["created_at"])


def test_preparation_failure_record_stamps_z(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, object]] = []

    def fake_append(file_path: str, record: dict[str, object], **kwargs: object) -> object:
        captured.append(record)
        return record

    monkeypatch.setattr(review_loop_prepare, "try_append_action_record", fake_append)
    review_loop_prepare._record_preparation_failure(
        "/tmp/repo", "I-1/P-1/_", "gate", "detail", ledger_file="/tmp/l.jsonl"
    )
    _assert_z_stamp(str(captured[0]["created_at"]))


def test_intent_creator_writes_z_created_at(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    intent_json_data = {
        **default_assumptions_fields(),
        "branch": "I-999",
        "description": "Test description",
        "goal": "Test goal",
        "slug": "test-slug",
    }
    _run_calls, _start_calls, file_contents = _run_intent_creator(monkeypatch, tmp_path, intent_json_data)
    written_file_path = next(key for key in file_contents if "ledger/pending/intents/" in key)
    written_row = json.loads(file_contents[written_file_path].writes[-1].strip())
    _assert_z_stamp(written_row["created_at"])


def _plan_context(tmp_path: Path) -> PlanContext:
    return PlanContext(
        repo_dir=str(tmp_path),
        intent_branch="I-1/_",
        intent_branch_prefix="I-1",
        plan_id="P-1",
        plan_branch="I-1/P-1/_",
        plan_seq=1,
        agent_name="pi-agent",
        model_name="test-model",
        safe_model="test-model",
        entropy_budget=15.0,
        plan_md_rel="plans/P-1.md",
        plan_md_path=str(tmp_path / "plans" / "P-1.md"),
    )


def test_plan_template_date_stamps_z(tmp_path: Path) -> None:
    values = planner_helpers.build_template_values(_plan_context(tmp_path), "1.0.0", {})
    _assert_z_stamp(values["date"])


def test_plan_entry_stamps_z(tmp_path: Path) -> None:
    metrics = {"p_success": 0.8, "entropy": 5.0, "impact": 50.0, "cost": 10.0, "learning_value": 3.0}
    entry, _ev = planner_helpers.build_plan_entry(_plan_context(tmp_path), "1.0.0", metrics)
    _assert_z_stamp(str(entry["created_at"]))


def test_executor_run_timestamp_str_stamps_z() -> None:
    args = ExecutionArgs(plan_branch="I-1/P-1/_", agent_name="pi-agent", model_name="test-model", partial_branch=None)
    runner = executor_run.ExecutionRun(args)
    _assert_z_stamp(runner.timestamp_str)


class _StubRun:
    def __init__(self, repo_dir: str) -> None:
        self.repo_dir = repo_dir
        self.plan_data = {}
        self.plan_content = ""
        self.intent_data = {}

    @property
    def decision(self) -> DecompositionDecision:
        return self._decision


def test_sub_intent_recorder_restamps_z(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sub_intents, "_recorded_decision", lambda *_args: DecompositionDecision(DECISION_EXECUTE))
    stub_run = _StubRun(str(tmp_path))
    recorder = sub_intents.SubIntentRecorder(stub_run)
    assert recorder.record_decision() is False
    _assert_z_stamp(stub_run.timestamp_str)


def test_admission_state_utc_now_stamps_z() -> None:
    _assert_z_stamp(admission_state.utc_now())


def test_admission_override_row_stamps_z(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, object]] = []

    def fake_append(context: FlowContext, branch: str, file_name: str, row: dict[str, object], message: str) -> None:
        captured.append(row)
        return None

    monkeypatch.setattr(admission, "_append_ledger_row", fake_append)
    context = FlowContext(plan_branch="I-1/P-1/_")
    decision = admission.AdmissionDecision(admitted=False, conflicts=(), reason="overlap")
    admission._record_admission_override(context, decision)
    _assert_z_stamp(str(captured[0]["created_at"]))
