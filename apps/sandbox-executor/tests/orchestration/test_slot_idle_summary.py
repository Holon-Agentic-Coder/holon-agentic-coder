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
from sandbox_executor.orchestration.metrics_summary import summarise
from sandbox_executor.orchestration.slot_idle_causes import (
    ALL_CARDS_PARKED,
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
from sandbox_executor.orchestration.stage_metrics import (
    NOT_MEASURED,
    OrchestratorGap,
    SlotIdleInterval,
    StageAttempt,
)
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
BRANCH_REFUSAL_AFTER_THE_GATE = (
    f"{BASE_CI_PROCEEDING_TEXT}; the worktree is on 'a', not 'b'; refusing to switch branches"
)
PUSH_REFUSAL_AFTER_THE_GATE = f"{BASE_CI_PROCEEDING_TEXT}; refusing to push: the source is not a refs/heads/ ref"
QUOTA_TEXT = "Quota exhausted: agent codex model gpt-5; no reset time was named."
RUNNING_FLOW = FlowRecord("flow-a", "owner/repo#7", 4_321, "host-1", "/work/a", "intent.json", ("pkg/a.py",), 1.0)
OVERLAP_TEXT = RecordOverlap(RUNNING_FLOW, ("pkg/a.py",)).describe
BASE_CI_BLOCKED_ERROR = "gate base_ci blocked: base main 1234567 is failed: lint"
BLOCKED_BASE_CI_REPORT = {
    "ok": False,
    "errors": [BASE_CI_BLOCKED_ERROR],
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
    ({"raw_cause": ENTRY_SKIPPED, "skip_reasons": ("blocked_by", OVERLAP_OPEN_PR)}, OVERLAP_OPEN_PR),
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
    ({"refusal_text": BRANCH_REFUSAL_AFTER_THE_GATE}, LAUNCH_REFUSED),
    ({"refusal_text": PUSH_REFUSAL_AFTER_THE_GATE}, LAUNCH_REFUSED),
    ({"raw_cause": READINESS_REFUSED, "refusal_text": BRANCH_REFUSAL_AFTER_THE_GATE}, READINESS_REFUSED),
    ({"refusal_text": f"{BASE_CI_REFUSING_TEXT}; the worktree has uncommitted changes"}, BASE_CI_WAIT),
    ({"refusal_text": f"{BASE_CI_PROCEEDING_TEXT}; {BASE_CI_REFUSING_TEXT}"}, BASE_CI_WAIT),
    ({"refusal_text": QUOTA_TEXT}, QUOTA_REFUSED),
    ({"refusal_text": "Pre-flight check for codex failed: QUOTA_EXHAUSTED"}, QUOTA_REFUSED),
    ({"refusal_text": "codex / gpt-5 is out of quota; resume after 12:00"}, QUOTA_REFUSED),
    ({"refusal_text": "The provider reports exhausted quota or a rate limit."}, QUOTA_REFUSED),
    ({"refusal_text": f"{BASE_CI_PROCEEDING_TEXT}; {FLOW_CAP_TEXT}"}, FLOW_CAP),
    ({"raw_cause": ALL_CARDS_PARKED}, ALL_CARDS_PARKED),
    ({"raw_cause": ALL_CARDS_PARKED, "parked_details": ("", "the worktree has uncommitted changes")}, ALL_CARDS_PARKED),
    ({"raw_cause": ALL_CARDS_PARKED, "parked_details": (BRANCH_REFUSAL_AFTER_THE_GATE,)}, ALL_CARDS_PARKED),
    ({"raw_cause": ALL_CARDS_PARKED, "parked_details": (FLOW_CAP_TEXT,)}, FLOW_CAP),
    ({"raw_cause": ALL_CARDS_PARKED, "parked_details": (QUOTA_TEXT,)}, QUOTA_REFUSED),
    ({"raw_cause": ALL_CARDS_PARKED, "parked_details": (BASE_CI_REFUSING_TEXT,)}, BASE_CI_WAIT),
    ({"raw_cause": ALL_CARDS_PARKED, "parked_details": (BASE_CI_BLOCKED_ERROR,)}, BASE_CI_WAIT),
    (
        {"raw_cause": ALL_CARDS_PARKED, "parked_details": ("no acceptance check", QUOTA_TEXT, FLOW_CAP_TEXT)},
        FLOW_CAP,
    ),
    ({"closed": True, "raw_cause": ALL_CARDS_PARKED, "parked_details": (FLOW_CAP_TEXT,)}, SLOT_CLOSED),
    ({"raw_cause": "queue_empty", "parked_details": (FLOW_CAP_TEXT,)}, "queue_empty"),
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


EXISTING_TOTAL_KEYS = ("window", "orchestrator_tokens", "per_slot", "per_agent_model", "per_card")
ATTEMPT_ROWS = [
    StageAttempt("slot-1", "card-x", "launch", "codex", "gpt-5", 0.0, 10.0, "ok", tokens_in=100).to_row(),
    StageAttempt("slot-2", "card-y", "review", "claude", "opus", 20.0, 25.0, "ready", idle_seconds=2.0).to_row(),
]
NO_IDLE_TIME = {"per_slot": {}, "no_orchestrator_seconds": 0.0}


def idle_row(started_at: float, ended_at: float, cause: str = "queue_empty", slot_id: str = "slot-1") -> dict[str, Any]:
    row = SlotIdleInterval(slot_id, started_at, ended_at, cause).to_row()
    assert row["idle_seconds"] == ended_at - started_at
    return row


def idle_summary(rows: list[dict[str, Any]], **window: float) -> Any:
    payload = summarise(rows, **window)
    assert payload["window"] == {"since": window.get("since"), "until": window.get("until")}
    return payload["slot_idle"]


def test_the_summary_gives_the_idle_seconds_and_the_seconds_per_cause_of_every_slot() -> None:
    rows = [
        idle_row(0.0, 60.0, "queue_empty"),
        idle_row(60.0, 120.0, FLOW_CAP),
        idle_row(120.0, 180.0, "queue_empty"),
        idle_row(0.0, 60.0, BASE_CI_WAIT, slot_id="slot-2"),
    ]
    assert idle_summary(rows) == {
        "per_slot": {
            "slot-1": {"idle_seconds": 180.0, "by_cause": {"queue_empty": 120.0, FLOW_CAP: 60.0}},
            "slot-2": {"idle_seconds": 60.0, "by_cause": {BASE_CI_WAIT: 60.0}},
        },
        "no_orchestrator_seconds": 0.0,
    }


def test_the_causes_of_a_slot_come_in_the_order_of_the_documented_tuple() -> None:
    rows = [idle_row(0.0, 10.0, SLOT_CLOSED), idle_row(10.0, 20.0, FLOW_CAP), idle_row(20.0, 30.0, "queue_empty")]
    assert list(idle_summary(rows)["per_slot"]["slot-1"]["by_cause"]) == ["queue_empty", FLOW_CAP, SLOT_CLOSED]


@pytest.mark.parametrize(
    ("started_at", "ended_at", "window", "seconds_inside"),
    [
        pytest.param(40.0, 130.0, {"since": 100.0, "until": 200.0}, 30.0, id="crosses since"),
        pytest.param(170.0, 260.0, {"since": 100.0, "until": 200.0}, 30.0, id="crosses until"),
        pytest.param(0.0, 300.0, {"since": 100.0, "until": 200.0}, 100.0, id="covers the whole window"),
        pytest.param(110.0, 150.0, {"since": 100.0, "until": 200.0}, 40.0, id="lies inside the window"),
        pytest.param(0.0, 100.0, {"since": 100.0, "until": 200.0}, None, id="ends where the window starts"),
        pytest.param(200.0, 300.0, {"since": 100.0, "until": 200.0}, None, id="starts where the window ends"),
        pytest.param(40.0, 130.0, {"since": 100.0}, 30.0, id="crosses since with no until"),
        pytest.param(170.0, 260.0, {"until": 200.0}, 30.0, id="crosses until with no since"),
        pytest.param(170.0, 260.0, {"since": 100.0}, 90.0, id="an open until does not clip"),
        pytest.param(40.0, 130.0, {"until": 200.0}, 90.0, id="an open since does not clip"),
    ],
)
def test_an_idle_interval_counts_only_the_part_inside_the_window(
    started_at: float, ended_at: float, window: dict[str, float], seconds_inside: float | None
) -> None:
    per_slot = idle_summary([idle_row(started_at, ended_at, FLOW_CAP)], **window)["per_slot"]
    expected_slot = {"idle_seconds": seconds_inside, "by_cause": {FLOW_CAP: seconds_inside}}
    assert per_slot == ({} if seconds_inside is None else {"slot-1": expected_slot})


def test_repeated_and_overlapping_rows_of_a_slot_count_every_second_once() -> None:
    rows = [
        idle_row(30.0, 90.0, FLOW_CAP),
        idle_row(0.0, 60.0, "queue_empty"),
        idle_row(10.0, 20.0, "host_limit"),
        idle_row(0.0, 60.0, "queue_empty"),
        idle_row(0.0, 60.0, "queue_empty", slot_id="slot-2"),
    ]
    assert idle_summary(rows)["per_slot"] == {
        "slot-1": {"idle_seconds": 90.0, "by_cause": {"queue_empty": 60.0, FLOW_CAP: 30.0}},
        "slot-2": {"idle_seconds": 60.0, "by_cause": {"queue_empty": 60.0}},
    }


def test_the_time_with_no_orchestrator_is_reported_apart_and_never_added_to_slot_idle() -> None:
    gap = OrchestratorGap(60.0, 400.0).to_row()
    assert gap["gap_seconds"] == 340.0
    rows = [idle_row(0.0, 60.0), gap, gap, OrchestratorGap(300.0, 400.0).to_row(), idle_row(400.0, 460.0)]
    assert idle_summary(rows) == {
        "per_slot": {"slot-1": {"idle_seconds": 120.0, "by_cause": {"queue_empty": 120.0}}},
        "no_orchestrator_seconds": 340.0,
    }
    assert idle_summary(rows, since=100.0, until=430.0) == {
        "per_slot": {"slot-1": {"idle_seconds": 30.0, "by_cause": {"queue_empty": 30.0}}},
        "no_orchestrator_seconds": 300.0,
    }


def test_a_log_without_the_idle_row_kinds_gives_empty_idle_data() -> None:
    assert idle_summary(ATTEMPT_ROWS) == NO_IDLE_TIME
    assert idle_summary([]) == NO_IDLE_TIME


def test_the_idle_rows_leave_the_per_slot_per_agent_and_per_card_totals_unchanged() -> None:
    idle_rows = [
        idle_row(0.0, 60.0),
        idle_row(0.0, 60.0, FLOW_CAP, slot_id="slot-2"),
        OrchestratorGap(60.0, 400.0).to_row(),
    ]
    with_idle_rows = summarise([idle_rows[0], ATTEMPT_ROWS[0], idle_rows[1], ATTEMPT_ROWS[1], idle_rows[2]])
    without_idle_rows = summarise(ATTEMPT_ROWS)
    assert with_idle_rows["slot_idle"] != NO_IDLE_TIME
    assert [with_idle_rows[key] for key in EXISTING_TOTAL_KEYS] == [
        without_idle_rows[key] for key in EXISTING_TOTAL_KEYS
    ]
    assert set(with_idle_rows) == {*EXISTING_TOTAL_KEYS, "slot_idle", "slot_time"}


def test_a_cause_name_outside_the_documented_tuple_is_summed_under_the_unknown_cause() -> None:
    rows = [idle_row(0.0, 60.0, "a_cause_added_later"), idle_row(60.0, 90.0, NOT_MEASURED), idle_row(90.0, 100.0)]
    assert idle_summary(rows)["per_slot"]["slot-1"]["by_cause"] == {"queue_empty": 10.0, UNKNOWN_CAUSE: 90.0}


@pytest.mark.parametrize(
    "unusable_times",
    [{"started_at": NOT_MEASURED}, {"ended_at": "70.0"}, {"ended_at": None}, {"started_at": 80.0, "ended_at": 70.0}],
)
def test_an_idle_or_gap_row_without_a_usable_interval_counts_nothing(unusable_times: dict[str, Any]) -> None:
    rows = [{**idle_row(0.0, 60.0), **unusable_times}, {**OrchestratorGap(60.0, 400.0).to_row(), **unusable_times}]
    assert idle_summary(rows) == NO_IDLE_TIME
