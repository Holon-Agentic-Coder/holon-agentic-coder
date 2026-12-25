from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest
from sandbox_executor.orchestration import (
    github_budget,
    slot_card_parking,
    slot_launch_refusal,
    slot_orchestrator,
    work_queue,
)
from sandbox_executor.orchestration.flow_registry import FlowRecord, RecordOverlap
from sandbox_executor.orchestration.slot_idle_causes import (
    AWAITING_NEXT_PASS,
    BASE_CI_WAIT,
    ENTRY_SKIPPED,
    FLOW_CAP,
    GITHUB_UNAVAILABLE,
    IDLE_CAUSE_DESCRIPTIONS,
    IDLE_CAUSES,
    LAUNCH_REFUSED,
    OVERLAP_OPEN_PR,
    OVERLAP_RUNNING_FLOW,
    QUOTA_REFUSED,
    READINESS_REFUSED,
    SLOT_CLOSED,
    UNKNOWN_CAUSE,
    FreeSlotEvidence,
    documented_cause,
    free_slot_cause,
    refusal_cause,
    skip_cause,
)
from sandbox_executor.orchestration.slot_readiness_check import HolonLaunchCheck
from sandbox_executor.orchestration.stage_metrics import NOT_MEASURED
from sandbox_executor.orchestration.work_queue import WorkEntry

CAUSE_MODULES = (slot_orchestrator, slot_card_parking, slot_launch_refusal)
EXISTING_CAUSES = sorted(
    {value for module in CAUSE_MODULES for name, value in vars(module).items() if name.startswith("CAUSE_")}
    | {github_budget.QUOTA_EXHAUSTED_CAUSE, github_budget.BACKOFF_CAUSE}
)
SKIP_REASONS = [reason for reason, _check in work_queue._SKIP_CHECKS]
REFINED_SKIP_REASONS = (OVERLAP_RUNNING_FLOW, OVERLAP_OPEN_PR, GITHUB_UNAVAILABLE)
FLOW_CAP_TEXT = "flow cap reached: 2 of 2 local flows already running (flow-a, flow-b); wait for one to finish"
BASE_CI_REFUSING_TEXT = "Base CI gate: base main 1234567 is failed: lint; refusing"
BASE_CI_PROCEEDING_TEXT = "Base CI gate: main 1234567 green; proceeding; the worktree has uncommitted changes"
RUNNING_FLOW = FlowRecord("flow-a", "owner/repo#7", 4_321, "host-1", "/work/a", "intent.json", ("pkg/a.py",), 1.0)
OVERLAP_TEXT = RecordOverlap(RUNNING_FLOW, ("pkg/a.py",)).describe
BLOCKED_BASE_CI_REPORT = {
    "ok": False,
    "errors": ["gate base_ci blocked: base main 1234567 is failed: lint"],
    "gates": [{"name": "overlap", "status": "ok"}, {"name": "base_ci", "status": "blocked"}],
}

CLASSIFIER_TABLE: list[tuple[dict[str, Any], str]] = [
    ({"closed": True}, SLOT_CLOSED),
    ({"closed": True, "raw_cause": "queue_empty"}, SLOT_CLOSED),
    ({"raw_cause": "queue_empty"}, "queue_empty"),
    ({"raw_cause": "host_limit"}, "host_limit"),
    ({"raw_cause": ENTRY_SKIPPED, "skip_reasons": (OVERLAP_RUNNING_FLOW, "blocked_by")}, OVERLAP_RUNNING_FLOW),
    ({"raw_cause": ENTRY_SKIPPED, "skip_reasons": (OVERLAP_OPEN_PR,)}, OVERLAP_OPEN_PR),
    ({"raw_cause": ENTRY_SKIPPED, "skip_reasons": (GITHUB_UNAVAILABLE,)}, GITHUB_UNAVAILABLE),
    ({"raw_cause": ENTRY_SKIPPED, "skip_reasons": ("blocked_by", OVERLAP_OPEN_PR)}, ENTRY_SKIPPED),
    ({"raw_cause": ENTRY_SKIPPED, "skip_reasons": ("a_reason_added_later",)}, ENTRY_SKIPPED),
    ({"raw_cause": ENTRY_SKIPPED}, ENTRY_SKIPPED),
    ({"raw_cause": READINESS_REFUSED}, READINESS_REFUSED),
    ({"raw_cause": READINESS_REFUSED, "refusal_text": "the intent names no acceptance check"}, READINESS_REFUSED),
    ({"raw_cause": READINESS_REFUSED, "refusal_text": BASE_CI_REFUSING_TEXT}, BASE_CI_WAIT),
    ({"refusal_text": ""}, LAUNCH_REFUSED),
    ({"refusal_text": "the worktree has uncommitted changes"}, LAUNCH_REFUSED),
    ({"refusal_text": FLOW_CAP_TEXT}, FLOW_CAP),
    ({"refusal_text": OVERLAP_TEXT}, OVERLAP_RUNNING_FLOW),
    ({"refusal_text": BASE_CI_REFUSING_TEXT}, BASE_CI_WAIT),
    ({"refusal_text": BASE_CI_PROCEEDING_TEXT}, LAUNCH_REFUSED),
    ({"refusal_text": "Quota exhausted: agent codex model gpt-5; no reset time was named."}, QUOTA_REFUSED),
    ({"refusal_text": "Pre-flight check for codex failed: QUOTA_EXHAUSTED"}, QUOTA_REFUSED),
    ({"refusal_text": "codex / gpt-5 is out of quota; resume after 12:00"}, QUOTA_REFUSED),
    ({"refusal_text": "The provider reports exhausted quota or a rate limit."}, QUOTA_REFUSED),
    ({"refusal_text": f"{BASE_CI_PROCEEDING_TEXT}; {FLOW_CAP_TEXT}"}, FLOW_CAP),
    ({}, AWAITING_NEXT_PASS),
    ({"raw_cause": "a_cause_added_later"}, UNKNOWN_CAUSE),
    ({"raw_cause": NOT_MEASURED}, UNKNOWN_CAUSE),
]


def free_slot(evidence: dict[str, Any]) -> FreeSlotEvidence:
    fields: dict[str, Any] = {"closed": False, "raw_cause": None, "skip_reasons": (), "refusal_text": None}
    fields.update(evidence)
    return FreeSlotEvidence(**fields)


def test_the_scan_finds_the_cause_constants_of_the_package() -> None:
    assert {"queue_empty", "all_cards_parked", "launch_refused", "github_backoff"} <= set(EXISTING_CAUSES)
    assert set(REFINED_SKIP_REASONS) <= set(SKIP_REASONS)


@pytest.mark.parametrize("cause", EXISTING_CAUSES)
def test_every_existing_cause_constant_is_a_documented_cause(cause: str) -> None:
    classified = free_slot_cause(free_slot({"raw_cause": cause}))
    assert classified in IDLE_CAUSES
    assert classified != UNKNOWN_CAUSE


@pytest.mark.parametrize("reason", SKIP_REASONS)
def test_every_skip_reason_of_the_work_queue_maps_to_a_documented_cause(reason: str) -> None:
    classified = skip_cause([reason])
    assert classified in IDLE_CAUSES
    assert classified == (reason if reason in REFINED_SKIP_REASONS else ENTRY_SKIPPED)


def test_the_documented_tuple_is_the_key_order_of_the_descriptions_and_never_holds_not_measured() -> None:
    assert tuple(IDLE_CAUSE_DESCRIPTIONS) == IDLE_CAUSES
    assert NOT_MEASURED not in IDLE_CAUSES
    assert len(set(IDLE_CAUSES)) == len(IDLE_CAUSES)
    assert all(description.strip() for description in IDLE_CAUSE_DESCRIPTIONS.values())


@pytest.mark.parametrize(("evidence", "cause"), CLASSIFIER_TABLE)
def test_a_free_slot_gets_exactly_one_documented_cause(evidence: dict[str, Any], cause: str) -> None:
    assert free_slot_cause(free_slot(evidence)) == cause
    assert cause in IDLE_CAUSES


def test_a_launch_check_report_with_a_blocked_base_ci_gate_reads_as_base_ci_wait() -> None:
    completed = subprocess.CompletedProcess(["holon"], 1, stdout=json.dumps(BLOCKED_BASE_CI_REPORT), stderr="")
    check = HolonLaunchCheck(lambda argv: completed, "/work", lambda entry: ("intent.json", "cov.md"), repo="o/r")
    refusal = check.refusal(WorkEntry(entry_id="7", pick_class="ready", files=()))
    assert refusal is not None
    assert refusal_cause(refusal, READINESS_REFUSED) == BASE_CI_WAIT


def test_a_name_outside_the_documented_tuple_reads_as_the_unknown_cause() -> None:
    assert [documented_cause(name) for name in ("queue_empty", "free text", NOT_MEASURED)] == [
        "queue_empty",
        UNKNOWN_CAUSE,
        UNKNOWN_CAUSE,
    ]
