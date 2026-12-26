from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import cli
from sandbox_executor.orchestration.flow_exit import slot_state_path
from sandbox_executor.orchestration.github_budget import BACKOFF_CAUSE, QUOTA_EXHAUSTED_CAUSE
from sandbox_executor.orchestration.host_limits import HostReading
from sandbox_executor.orchestration.launch_ledger import LaunchLedger
from sandbox_executor.orchestration.slot_card_parking import DEFAULT_CARD_BACKOFF_SECONDS, CardFailure, SlotCardParking
from sandbox_executor.orchestration.slot_gate import close_slots, reopen_slots
from sandbox_executor.orchestration.slot_idle_causes import (
    AWAITING_NEXT_PASS,
    BASE_CI_WAIT,
    ENTRY_SKIPPED,
    FLOW_CAP,
    GITHUB_UNAVAILABLE,
    IDLE_CAUSES,
    LAUNCH_REFUSED,
    OVERLAP_OPEN_PR,
    OVERLAP_RUNNING_FLOW,
    QUOTA_REFUSED,
    READINESS_REFUSED,
    SLOT_CLOSED,
    UNKNOWN_CAUSE,
)
from sandbox_executor.orchestration.slot_idle_time import (
    ALLOWED_GAP_POLL_INTERVALS,
    OBSERVATION_FILE,
    SlotIdleTime,
    SlotPass,
    record_slot_pass,
)
from sandbox_executor.orchestration.slot_keeper import SlotQueueItem, claim_card_lease
from sandbox_executor.orchestration.slot_launch_refusal import LAUNCH_REFUSALS_DIR
from sandbox_executor.orchestration.slot_launcher import LaunchedChild
from sandbox_executor.orchestration.slot_readiness_check import HolonLaunchCheck
from sandbox_executor.orchestration.slot_resume_records import (
    RESUME_PARKED,
    RESUME_QUEUED,
    SLOT_RESUMES_FILE,
    ResumeRecord,
    write_resume_records,
)
from sandbox_executor.orchestration.slot_stage_budgets import METRICS_FILE
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.stage_metrics import StageAttempt, StageMetricsLog
from sandbox_executor.orchestration.work_queue import WorkEntry
from tests.orchestration.slot_rigs import (
    LEDGER_FILE,
    LOOP_POLL_SECONDS,
    LOOP_START,
    SLOT_A,
    TableModeLoop,
    attempt_intervals,
    idle_intervals,
    orchestrator_gaps,
)
from tests.orchestration.test_slot_idle_summary import (
    BASE_CI_BLOCKED_ERROR,
    BASE_CI_REFUSING_TEXT,
    BLOCKED_BASE_CI_REPORT,
    FLOW_CAP_TEXT,
    OVERLAP_TEXT,
    QUOTA_TEXT,
)
from tests.orchestration.test_slot_orchestrator_card_moves import StubLauncher

POLL_SECONDS = 30.0
ALLOWED_GAP_SECONDS = ALLOWED_GAP_POLL_INTERVALS * POLL_SECONDS
SLOT_B = replace(SLOT_A, slot_id="slot-b")
CARD = WorkEntry(entry_id="7", pick_class="ready")
OTHER_CARD = WorkEntry(entry_id="8", pick_class="ready")
QUEUE_EMPTY = {"slot-a": "queue_empty"}
RUNNING_CARD = {"slot-a": CARD}
SECOND_PASS = LOOP_START + LOOP_POLL_SECONDS
LAUNCH_READY_CARD: dict[str, object] = {"entry_id": "42", "files": ["pkg/a.py"], "launch_ready": True}
DRAFT_CARD: dict[str, object] = {"entry_id": "42", "files": [], "needs_draft": True}
UNMET_READINESS_ERROR = "the intent names no acceptance check"
UNMET_READINESS_REPORT = {"ok": False, "errors": [UNMET_READINESS_ERROR], "gates": []}
PARKED = {"slot-a": "all_cards_parked"}
BACKOFF_PASSES = int(DEFAULT_CARD_BACKOFF_SECONDS / LOOP_POLL_SECONDS)
ATTEMPT_PASSES = (0, BACKOFF_PASSES, 2 * BACKOFF_PASSES)
Arrangement = Callable[[TableModeLoop], None]
FLOW_ATTEMPT = StageAttempt("slot-a", "7", "flow", "", "", started_at=70.0, ended_at=130.0, exit_class="ready")


def observed_pass(state_dir: Path, now: float, **pass_fields: Any) -> None:
    fields: dict[str, Any] = {"rows": (SLOT_A,), "running": {}, "idle": {}, "skipped": (), "launched": {}}
    fields.update(pass_fields)
    pass_ended_at = fields.pop("pass_ended_at", now)
    # why: a new recorder per pass means every sequence of passes here also crosses a restart
    idle_time = SlotIdleTime(state_dir, POLL_SECONDS, lambda: pass_ended_at)
    record_slot_pass(LaunchLedger(state_dir / LEDGER_FILE), idle_time, SlotPass(**fields), now)


def test_the_first_pass_writes_the_observation_and_no_row(tmp_path: Path) -> None:
    observed_pass(tmp_path, 100.0, idle=QUEUE_EMPTY)
    assert (tmp_path / OBSERVATION_FILE).is_file()
    assert StageMetricsLog(tmp_path / METRICS_FILE).rows() == []


def test_an_idle_interval_takes_the_cause_of_the_pass_that_opened_it(tmp_path: Path) -> None:
    observed_pass(tmp_path, 100.0, idle=QUEUE_EMPTY)
    observed_pass(tmp_path, 130.0, idle={"slot-a": "all_cards_parked"})
    observed_pass(tmp_path, 160.0, idle=QUEUE_EMPTY)
    assert idle_intervals(tmp_path) == [
        ("slot-a", 100.0, 130.0, "queue_empty"),
        ("slot-a", 130.0, 160.0, "all_cards_parked"),
    ]
    assert [row["idle_seconds"] for row in StageMetricsLog(tmp_path / METRICS_FILE).rows()] == [30.0, 30.0]
    assert orchestrator_gaps(tmp_path) == []


def test_a_launch_closes_the_idle_interval_and_a_running_slot_writes_no_row(tmp_path: Path) -> None:
    observed_pass(tmp_path, 100.0, idle=QUEUE_EMPTY)
    observed_pass(tmp_path, 130.0, running=RUNNING_CARD, launched={"slot-a": "7"})
    observed_pass(tmp_path, 160.0, running=RUNNING_CARD)
    observed_pass(tmp_path, 190.0, running=RUNNING_CARD)
    assert idle_intervals(tmp_path) == [("slot-a", 100.0, 130.0, "queue_empty")]


@pytest.mark.parametrize(
    "settling_pass",
    [{"idle": QUEUE_EMPTY}, {}, {"running": {"slot-a": OTHER_CARD}, "launched": {"slot-a": "8"}}],
    ids=["found idle", "found free without a cause", "refilled in the same pass"],
)
def test_the_interval_of_a_flow_exit_that_no_attempt_row_counts_is_awaiting_the_next_pass(
    tmp_path: Path, settling_pass: dict[str, Any]
) -> None:
    observed_pass(tmp_path, 100.0, running=RUNNING_CARD)
    observed_pass(tmp_path, 130.0, **settling_pass)
    assert idle_intervals(tmp_path) == [("slot-a", 100.0, 130.0, AWAITING_NEXT_PASS)]


@pytest.mark.parametrize(
    ("attempt", "waiting_from"),
    [
        pytest.param(FLOW_ATTEMPT, None, id="counted up to the settling pass"),
        pytest.param(replace(FLOW_ATTEMPT, ended_at=115.0), 115.0, id="settled by a pass that crashed before its end"),
        pytest.param(replace(FLOW_ATTEMPT, started_at=130.0), 100.0, id="launch time lost over a restart"),
        pytest.param(replace(FLOW_ATTEMPT, started_at=40.0, ended_at=70.0), 100.0, id="earlier flow of the slot"),
        pytest.param(replace(FLOW_ATTEMPT, slot_id="slot-b"), 100.0, id="flow of another slot"),
    ],
)
@pytest.mark.parametrize(
    "settling_pass",
    [{"idle": QUEUE_EMPTY}, {"running": {"slot-a": OTHER_CARD}, "launched": {"slot-a": "8"}}],
    ids=["found idle", "refilled in the same pass"],
)
def test_the_interval_of_a_flow_exit_is_awaiting_the_next_pass_only_after_the_seconds_its_attempt_row_counts(
    tmp_path: Path, attempt: StageAttempt, waiting_from: float | None, settling_pass: dict[str, Any]
) -> None:
    observed_pass(tmp_path, 100.0, running=RUNNING_CARD)
    StageMetricsLog(tmp_path / METRICS_FILE).record(attempt)
    observed_pass(tmp_path, 130.0, **settling_pass)
    waiting = [] if waiting_from is None else [("slot-a", waiting_from, 130.0, AWAITING_NEXT_PASS)]
    assert idle_intervals(tmp_path) == waiting


def test_a_pause_of_exactly_the_allowed_gap_still_counts_as_slot_idle(tmp_path: Path) -> None:
    observed_pass(tmp_path, 100.0, idle=QUEUE_EMPTY, pass_ended_at=105.0)
    observed_pass(tmp_path, 105.0 + ALLOWED_GAP_SECONDS, idle=QUEUE_EMPTY)
    assert idle_intervals(tmp_path) == [("slot-a", 100.0, 105.0 + ALLOWED_GAP_SECONDS, "queue_empty")]
    assert orchestrator_gaps(tmp_path) == []


def test_a_longer_pause_is_one_gap_row_and_the_idle_row_ends_where_the_last_pass_ended(tmp_path: Path) -> None:
    observed_pass(
        tmp_path, 100.0, rows=(SLOT_A, SLOT_B), idle=QUEUE_EMPTY, running={"slot-b": CARD}, pass_ended_at=105.0
    )
    resumed_at = 106.0 + ALLOWED_GAP_SECONDS
    observed_pass(tmp_path, resumed_at, rows=(SLOT_A, SLOT_B), idle={"slot-a": "queue_empty", "slot-b": "queue_empty"})
    observed_pass(tmp_path, resumed_at + POLL_SECONDS, rows=(SLOT_A, SLOT_B), idle=QUEUE_EMPTY)
    assert orchestrator_gaps(tmp_path) == [(105.0, resumed_at)]
    assert idle_intervals(tmp_path) == [
        ("slot-a", 100.0, 105.0, "queue_empty"),
        ("slot-a", resumed_at, resumed_at + POLL_SECONDS, "queue_empty"),
        ("slot-b", resumed_at, resumed_at + POLL_SECONDS, "queue_empty"),
    ]


def test_a_parked_slot_takes_the_cause_of_a_refusal_only_while_its_record_holds_a_card_of_the_pass(
    tmp_path: Path,
) -> None:
    failure = CardFailure("launch_refused", QUOTA_TEXT, "fingerprint")
    held_until = 145.0
    SlotCardParking(tmp_path / LAUNCH_REFUSALS_DIR).record_failure(
        "7", failure, held_until - DEFAULT_CARD_BACKOFF_SECONDS
    )
    observed_pass(tmp_path, 100.0, idle=PARKED, held_cards=("8",))
    observed_pass(tmp_path, 130.0, idle=PARKED, held_cards=("8", "7"))
    observed_pass(tmp_path, 160.0, idle=PARKED, held_cards=("8", "7"))
    observed_pass(tmp_path, 190.0, idle=QUEUE_EMPTY)
    assert idle_intervals(tmp_path) == [
        ("slot-a", 100.0, 130.0, "all_cards_parked"),
        ("slot-a", 130.0, 160.0, QUOTA_REFUSED),
        ("slot-a", 160.0, 190.0, "all_cards_parked"),
    ]


def test_a_parked_slot_takes_the_cause_of_a_resume_reason_only_from_the_parked_record_of_a_card_of_the_pass(
    tmp_path: Path,
) -> None:
    resumes_path = tmp_path / SLOT_RESUMES_FILE
    parked = ResumeRecord("slot-a", (), 1, "tests failed", RESUME_PARKED, QUOTA_TEXT)
    write_resume_records(resumes_path, {"7": parked})
    observed_pass(tmp_path, 100.0, idle=PARKED, held_cards=("8",))
    observed_pass(tmp_path, 130.0, idle=PARKED, held_cards=("8", "7"))
    write_resume_records(resumes_path, {"7": replace(parked, state=RESUME_QUEUED)})
    observed_pass(tmp_path, 160.0, idle=PARKED, held_cards=("8", "7"))
    resumes_path.write_text('{"7": "damaged"}', encoding="utf-8")
    observed_pass(tmp_path, 190.0, idle=PARKED, held_cards=("8", "7"))
    observed_pass(tmp_path, 220.0, idle=QUEUE_EMPTY)
    assert idle_intervals(tmp_path) == [
        ("slot-a", 100.0, 130.0, "all_cards_parked"),
        ("slot-a", 130.0, 160.0, QUOTA_REFUSED),
        ("slot-a", 160.0, 190.0, "all_cards_parked"),
        ("slot-a", 190.0, 220.0, "all_cards_parked"),
    ]


def test_a_pass_on_an_unchanged_clock_writes_no_row(tmp_path: Path) -> None:
    observed_pass(tmp_path, 100.0, idle=QUEUE_EMPTY)
    observed_pass(tmp_path, 100.0, idle=QUEUE_EMPTY)
    assert StageMetricsLog(tmp_path / METRICS_FILE).rows() == []


def test_a_disabled_slot_and_a_slot_new_to_the_table_get_no_row(tmp_path: Path) -> None:
    disabled = replace(SLOT_B, enabled=False)
    both_idle = {"slot-a": "queue_empty", "slot-b": "queue_empty"}
    observed_pass(tmp_path, 100.0, rows=(SLOT_A, disabled), idle=both_idle)
    observed_pass(tmp_path, 130.0, rows=(SLOT_A, SLOT_B), idle=both_idle)
    observed_pass(tmp_path, 160.0, rows=(SLOT_A, disabled), idle=both_idle)
    assert idle_intervals(tmp_path) == [
        ("slot-a", 100.0, 130.0, "queue_empty"),
        ("slot-a", 130.0, 160.0, "queue_empty"),
    ]


def test_an_unreadable_observation_starts_a_new_measurement(tmp_path: Path) -> None:
    observed_pass(tmp_path, 100.0, idle=QUEUE_EMPTY)
    (tmp_path / OBSERVATION_FILE).write_text('{"pass_time": "soon"', encoding="utf-8")
    observed_pass(tmp_path, 130.0, idle=QUEUE_EMPTY)
    (tmp_path / OBSERVATION_FILE).write_text(
        '{"pass_time": 130.0, "pass_ended_at": 130.0, "idle": []}', encoding="utf-8"
    )
    observed_pass(tmp_path, 160.0, idle=QUEUE_EMPTY)
    observed_pass(tmp_path, 190.0, idle=QUEUE_EMPTY)
    assert idle_intervals(tmp_path) == [("slot-a", 160.0, 190.0, "queue_empty")]


def test_a_cause_off_the_documented_list_is_stored_and_read_as_the_unknown_cause(tmp_path: Path) -> None:
    observed_pass(tmp_path, 100.0, idle={"slot-a": "a_cause_added_later"})
    stored = (tmp_path / OBSERVATION_FILE).read_text(encoding="utf-8")
    (tmp_path / OBSERVATION_FILE).write_text(stored.replace(UNKNOWN_CAUSE, "edited by hand"), encoding="utf-8")
    observed_pass(tmp_path, 130.0, idle=QUEUE_EMPTY)
    assert UNKNOWN_CAUSE in stored
    assert idle_intervals(tmp_path) == [("slot-a", 100.0, 130.0, UNKNOWN_CAUSE)]


def test_the_ledger_rows_of_a_pass_are_the_same_with_and_without_the_recorder(tmp_path: Path) -> None:
    slot_pass = SlotPass((SLOT_A, SLOT_B), {"slot-b": CARD}, QUEUE_EMPTY, (), {})
    measured = LaunchLedger(tmp_path / "measured" / LEDGER_FILE)
    unmeasured = LaunchLedger(tmp_path / "unmeasured" / LEDGER_FILE)
    record_slot_pass(measured, SlotIdleTime(tmp_path / "measured", POLL_SECONDS, lambda: 100.0), slot_pass, 100.0)
    record_slot_pass(unmeasured, None, slot_pass, 100.0)
    assert measured.rows() == unmeasured.rows()
    assert unmeasured.rows() == [
        {"kind": "idle", "slot_id": "slot-a", "cause": "queue_empty", "timestamp": 100.0},
        {"kind": "busy", "slot_id": "slot-b", "entry_id": "7", "timestamp": 100.0},
    ]
    assert not (tmp_path / "unmeasured" / OBSERVATION_FILE).exists()


@pytest.fixture
def loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TableModeLoop]:
    table_loop = TableModeLoop(tmp_path, monkeypatch, StubLauncher())
    yield table_loop
    assert {cause for *_interval, cause in idle_intervals(table_loop.state_dir)} <= set(IDLE_CAUSES)


def test_two_passes_over_an_empty_queue_write_one_idle_row_per_enabled_slot(loop: TableModeLoop) -> None:
    loop.use_slots({"slot_id": "slot-1"}, {"slot_id": "slot-2"}, {"slot_id": "slot-3", "enabled": False})
    loop.run(2)
    assert idle_intervals(loop.state_dir) == [
        ("slot-1", LOOP_START, SECOND_PASS, "queue_empty"),
        ("slot-2", LOOP_START, SECOND_PASS, "queue_empty"),
    ]
    assert orchestrator_gaps(loop.state_dir) == []


class FreshStateLauncher(StubLauncher):
    def __init__(self, flow_state_dir: Path) -> None:
        super().__init__()
        self._flow_state_dir = flow_state_dir

    def launch(self, row: SlotRow, child_env: dict[str, str]) -> LaunchedChild:
        # why: a real flow replaces the state of the flow before it, and the stub would be settled by that old state
        slot_state_path(self._flow_state_dir, row.slot_id).unlink(missing_ok=True)
        return super().launch(row, child_env)


def test_idle_seconds_plus_attempt_seconds_of_three_flows_equal_the_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launcher = FreshStateLauncher(tmp_path / "state")
    loop = TableModeLoop(tmp_path, monkeypatch, launcher)

    def flow_ends_and_the_queue_holds(*cards: dict[str, object]) -> Callable[[], None]:
        def flow_ends() -> None:
            loop.cards[:] = cards
            launcher.exit_codes["slot-1"] = 0

        return flow_ends

    def nothing_changes() -> None:
        return None

    loop.between_passes = [
        lambda: loop.cards.append(LAUNCH_READY_CARD),
        nothing_changes,
        flow_ends_and_the_queue_holds({**LAUNCH_READY_CARD, "entry_id": "43"}),
        flow_ends_and_the_queue_holds(),
        lambda: loop.cards.append({**LAUNCH_READY_CARD, "entry_id": "44"}),
        nothing_changes,
        nothing_changes,
        flow_ends_and_the_queue_holds(),
    ]
    loop.run(11)
    passes = [LOOP_START + count * LOOP_POLL_SECONDS for count in range(11)]
    attempts = attempt_intervals(loop.state_dir)
    intervals = idle_intervals(loop.state_dir)
    assert attempts == [("42", passes[1], passes[3]), ("43", passes[3], passes[4]), ("44", passes[5], passes[8])]
    assert intervals == [
        ("slot-1", passes[0], passes[1], "queue_empty"),
        ("slot-1", passes[4], passes[5], "queue_empty"),
        ("slot-1", passes[8], passes[9], "queue_empty"),
        ("slot-1", passes[9], passes[10], "queue_empty"),
    ]
    attempt_seconds = sum(ended_at - started_at for _card_id, started_at, ended_at in attempts)
    idle_seconds = sum(ended_at - started_at for _slot_id, started_at, ended_at, _cause in intervals)
    assert attempt_seconds + idle_seconds == loop.now - LOOP_START == 10 * LOOP_POLL_SECONDS


def test_a_status_run_writes_no_observation_and_no_row(loop: TableModeLoop) -> None:
    observation = loop.state_dir / OBSERVATION_FILE
    loop.run(1, "--status")
    assert not observation.exists()
    loop.run(1, "--once")
    stored = observation.read_text(encoding="utf-8")
    loop.now += LOOP_POLL_SECONDS
    loop.run(1, "--status")
    assert observation.read_text(encoding="utf-8") == stored
    assert idle_intervals(loop.state_dir) == []


def queued(card: dict[str, object], **seams: Any) -> Arrangement:
    def arrange(loop: TableModeLoop) -> None:
        loop.cards.append(card)
        loop.seams.update(seams)

    return arrange


def overloaded_host(loop: TableModeLoop) -> None:
    loop.cards.append(LAUNCH_READY_CARD)
    loop.use_slots({"slot_id": "slot-1", "max_cpu_load": 2.0})
    loop.seams["host_probe"] = lambda: HostReading(cpu_load=9.0, free_memory_mb=8_192.0)


def lease_held_by_another_launch(loop: TableModeLoop) -> None:
    loop.cards.append(LAUNCH_READY_CARD)
    assert claim_card_lease(loop.lease_dir, SlotQueueItem("slot-1"), "another-launch", now=LOOP_START) is not None


def closed_slot(loop: TableModeLoop) -> None:
    loop.cards.append(LAUNCH_READY_CARD)
    close_slots(loop.state_dir, ["slot-1"])


def plain_launch_that_exits_at_once(loop: TableModeLoop) -> None:
    loop.cards.append(LAUNCH_READY_CARD)
    loop.launcher = StubLauncher(exit_code=1)


def refused_launch(stderr_text: str) -> Arrangement:
    def arrange(loop: TableModeLoop) -> None:
        loop.cards.append(LAUNCH_READY_CARD)
        loop.refuse_card_launches(stderr_text)

    return arrange


def refused_readiness(report: dict[str, Any]) -> Arrangement:
    completed = subprocess.CompletedProcess(["holon"], 1, stdout=json.dumps(report), stderr="")
    check = HolonLaunchCheck(
        lambda argv: completed, "/work", lambda entry: ("intent.json", "coverage.md"), repo="owner/repo"
    )
    return queued(LAUNCH_READY_CARD, readiness=check)


BLOCKED_CARD = queued({**LAUNCH_READY_CARD, "blocked_by": ["I-9"]})
OPEN_PR_ON_THE_CARD_FILE = queued(LAUNCH_READY_CARD, read_open_pr_files=lambda: frozenset({"pkg/a.py"}))
UNREADABLE_OPEN_PRS = queued(LAUNCH_READY_CARD, read_open_pr_files=lambda: None)
FAILING_DRAFT = queued(DRAFT_CARD, drafter=SimpleNamespace(draft=lambda row, entry: False))
EXHAUSTED_GITHUB_QUOTA = queued(LAUNCH_READY_CARD, card_read_idle_cause=lambda: QUOTA_EXHAUSTED_CAUSE)
GITHUB_BACKOFF = queued(LAUNCH_READY_CARD, card_read_idle_cause=lambda: BACKOFF_CAUSE)
CAUSE_ADDED_LATER = queued(LAUNCH_READY_CARD, card_read_idle_cause=lambda: "a_cause_added_later")
CAUSE_CASES = [
    pytest.param(lambda loop: None, "queue_empty", ["queue_empty"], id="queue_empty"),
    pytest.param(BLOCKED_CARD, ENTRY_SKIPPED, [ENTRY_SKIPPED], id="entry_skipped"),
    pytest.param(OPEN_PR_ON_THE_CARD_FILE, OVERLAP_OPEN_PR, [ENTRY_SKIPPED], id="overlap_open_pr"),
    pytest.param(UNREADABLE_OPEN_PRS, GITHUB_UNAVAILABLE, [ENTRY_SKIPPED], id="github_unavailable"),
    pytest.param(refused_launch(FLOW_CAP_TEXT), FLOW_CAP, [], id="flow_cap"),
    pytest.param(refused_launch(QUOTA_TEXT), QUOTA_REFUSED, [], id="quota_refused"),
    pytest.param(refused_launch(BASE_CI_REFUSING_TEXT), BASE_CI_WAIT, [], id="base_ci_wait from the launch"),
    pytest.param(refused_launch(OVERLAP_TEXT), OVERLAP_RUNNING_FLOW, [], id="overlap_running_flow from the launch"),
    pytest.param(refused_launch("the worktree has uncommitted changes"), LAUNCH_REFUSED, [], id="launch_refused"),
    pytest.param(plain_launch_that_exits_at_once, LAUNCH_REFUSED, [], id="launch_refused without a text"),
    pytest.param(
        refused_readiness(UNMET_READINESS_REPORT), READINESS_REFUSED, [READINESS_REFUSED], id="readiness_refused"
    ),
    pytest.param(
        refused_readiness(BLOCKED_BASE_CI_REPORT), BASE_CI_WAIT, [READINESS_REFUSED], id="base_ci_wait from readiness"
    ),
    pytest.param(EXHAUSTED_GITHUB_QUOTA, QUOTA_EXHAUSTED_CAUSE, [QUOTA_EXHAUSTED_CAUSE], id="github_quota_exhausted"),
    pytest.param(GITHUB_BACKOFF, BACKOFF_CAUSE, [BACKOFF_CAUSE], id="github_backoff"),
    pytest.param(CAUSE_ADDED_LATER, UNKNOWN_CAUSE, ["a_cause_added_later"], id="unknown_cause"),
    pytest.param(overloaded_host, "host_limit", ["host_limit"], id="host_limit"),
    pytest.param(lease_held_by_another_launch, "slot_leased", ["slot_leased"], id="slot_leased"),
    pytest.param(queued(DRAFT_CARD), "no_drafter", ["no_drafter"], id="no_drafter"),
    pytest.param(FAILING_DRAFT, "draft_failed", ["draft_failed"], id="draft_failed"),
    pytest.param(closed_slot, SLOT_CLOSED, [], id="slot_closed"),
]


@pytest.mark.parametrize(("arrange", "cause", "ledger_causes"), CAUSE_CASES)
def test_the_loop_books_the_idle_interval_under_its_cause_and_the_ledger_keeps_the_raw_cause(
    loop: TableModeLoop, arrange: Arrangement, cause: str, ledger_causes: list[str]
) -> None:
    arrange(loop)
    loop.run(2)
    assert idle_intervals(loop.state_dir) == [("slot-1", LOOP_START, SECOND_PASS, cause)]
    assert [row["cause"] for row in loop.ledger_rows("idle") if row["timestamp"] == LOOP_START] == ledger_causes


def test_a_card_that_shares_a_file_with_a_running_flow_idles_the_other_slot_as_an_overlap(loop: TableModeLoop) -> None:
    loop.use_slots({"slot_id": "slot-1"}, {"slot_id": "slot-2"})
    loop.cards.extend([LAUNCH_READY_CARD, {**LAUNCH_READY_CARD, "entry_id": "43"}])
    loop.run(2)
    assert idle_intervals(loop.state_dir) == [("slot-2", LOOP_START, SECOND_PASS, OVERLAP_RUNNING_FLOW)]
    assert [(row["slot_id"], row["cause"]) for row in loop.ledger_rows("idle")] == [("slot-2", ENTRY_SKIPPED)] * 2


@pytest.mark.parametrize(
    ("arrange", "refused_cause", "held_cause"),
    [
        pytest.param(refused_launch(FLOW_CAP_TEXT), FLOW_CAP, FLOW_CAP, id="flow_cap"),
        pytest.param(refused_launch(QUOTA_TEXT), QUOTA_REFUSED, QUOTA_REFUSED, id="quota_refused"),
        pytest.param(
            refused_launch(BASE_CI_REFUSING_TEXT), BASE_CI_WAIT, BASE_CI_WAIT, id="base_ci_wait from the launch"
        ),
        pytest.param(
            refused_readiness(BLOCKED_BASE_CI_REPORT), BASE_CI_WAIT, BASE_CI_WAIT, id="base_ci_wait from readiness"
        ),
        pytest.param(
            refused_launch("the worktree has uncommitted changes"),
            LAUNCH_REFUSED,
            "all_cards_parked",
            id="launch_refused",
        ),
        pytest.param(
            refused_readiness(UNMET_READINESS_REPORT), READINESS_REFUSED, "all_cards_parked", id="readiness_refused"
        ),
    ],
)
def test_a_card_held_after_a_refusal_idles_the_slot_under_the_cause_of_the_refusal_past_the_backoff_and_the_cap(
    loop: TableModeLoop, arrange: Arrangement, refused_cause: str, held_cause: str
) -> None:
    arrange(loop)
    intervals_after_the_cap = 3
    interval_count = ATTEMPT_PASSES[-1] + intervals_after_the_cap
    loop.run(interval_count + 1)
    assert idle_intervals(loop.state_dir) == [
        (
            "slot-1",
            LOOP_START + passes * LOOP_POLL_SECONDS,
            LOOP_START + (passes + 1) * LOOP_POLL_SECONDS,
            refused_cause if passes in ATTEMPT_PASSES else held_cause,
        )
        for passes in range(interval_count)
    ]
    assert ["cap reached" in row["detail"] for row in loop.stage_rows("park")] == [True]
    parked_passes = [row["timestamp"] for row in loop.ledger_rows("idle") if row["cause"] == "all_cards_parked"]
    assert parked_passes == [
        LOOP_START + passes * LOOP_POLL_SECONDS for passes in range(interval_count + 1) if passes not in ATTEMPT_PASSES
    ]


@pytest.mark.parametrize(
    ("refusal_text", "refused_cause", "held_cause"),
    [
        pytest.param(FLOW_CAP_TEXT, FLOW_CAP, FLOW_CAP, id="flow_cap"),
        pytest.param(QUOTA_TEXT, QUOTA_REFUSED, QUOTA_REFUSED, id="quota_refused"),
        pytest.param(BASE_CI_REFUSING_TEXT, BASE_CI_WAIT, BASE_CI_WAIT, id="base_ci_wait"),
        pytest.param(
            "flow: checkpoint belongs to another intent", LAUNCH_REFUSED, "all_cards_parked", id="launch_refused"
        ),
    ],
)
def test_a_card_held_after_a_refused_resume_idles_the_slot_under_the_cause_of_the_refusal_on_every_later_pass(
    loop: TableModeLoop, refusal_text: str, refused_cause: str, held_cause: str
) -> None:
    refused_launch(refusal_text)(loop)
    loop.queue_resume("slot-1", "42")
    held_intervals = 3
    loop.run(held_intervals + 2)
    assert idle_intervals(loop.state_dir) == [
        (
            "slot-1",
            LOOP_START + passes * LOOP_POLL_SECONDS,
            LOOP_START + (passes + 1) * LOOP_POLL_SECONDS,
            held_cause if passes else refused_cause,
        )
        for passes in range(held_intervals + 1)
    ]
    assert [(row["timestamp"], row["detail"]) for row in loop.stage_rows("park")] == [(LOOP_START, refusal_text)]
    parked_passes = [row["timestamp"] for row in loop.ledger_rows("idle") if row["cause"] == "all_cards_parked"]
    assert parked_passes == [LOOP_START + passes * LOOP_POLL_SECONDS for passes in range(1, held_intervals + 2)]


def readiness_refusing_each_card(errors: dict[str, str]) -> HolonLaunchCheck:
    def launch_check(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        card_id = argv[argv.index("--issue") + 1].rpartition("#")[2]
        report = {"ok": False, "errors": [errors[card_id]], "gates": []}
        return subprocess.CompletedProcess(argv, 1, stdout=json.dumps(report), stderr="")

    return HolonLaunchCheck(launch_check, "/work", lambda entry: ("intent.json", "coverage.md"), repo="owner/repo")


@pytest.mark.parametrize(
    ("refusal_of_the_other_card", "repeated_refusal", "cause_of_the_other_card", "repeated_cause"),
    [
        pytest.param(BASE_CI_BLOCKED_ERROR, UNMET_READINESS_ERROR, BASE_CI_WAIT, READINESS_REFUSED, id="plain refusal"),
        pytest.param(
            UNMET_READINESS_ERROR, BASE_CI_BLOCKED_ERROR, READINESS_REFUSED, BASE_CI_WAIT, id="base CI refusal"
        ),
    ],
)
def test_a_readiness_refusal_repeated_on_a_second_slot_is_booked_under_the_cause_of_its_own_card(
    loop: TableModeLoop,
    refusal_of_the_other_card: str,
    repeated_refusal: str,
    cause_of_the_other_card: str,
    repeated_cause: str,
) -> None:
    loop.use_slots({"slot_id": "slot-1"}, {"slot_id": "slot-2"})
    loop.seams["readiness"] = readiness_refusing_each_card({"41": refusal_of_the_other_card, "42": repeated_refusal})
    loop.cards.append({**LAUNCH_READY_CARD, "entry_id": "41"})
    close_slots(loop.state_dir, ["slot-1"])

    def only_the_first_slot_takes_the_card(card: dict[str, object]) -> None:
        loop.cards[:] = [card]
        reopen_slots(loop.state_dir, ["slot-1"])
        close_slots(loop.state_dir, ["slot-2"])

    def only_the_second_slot_takes_the_edited_card() -> None:
        loop.cards[:] = [{**LAUNCH_READY_CARD, "body": "edited on the board"}]
        reopen_slots(loop.state_dir, ["slot-2"])
        close_slots(loop.state_dir, ["slot-1"])

    loop.between_passes = [
        lambda: only_the_first_slot_takes_the_card(LAUNCH_READY_CARD),
        only_the_second_slot_takes_the_edited_card,
    ]
    loop.run(4)
    third_pass = SECOND_PASS + LOOP_POLL_SECONDS
    readiness_checks = [(row["slot_id"], row["card_id"], row["timestamp"]) for row in loop.stage_rows("readiness")]
    assert readiness_checks == [("slot-2", "41", LOOP_START), ("slot-1", "42", SECOND_PASS)]
    assert idle_intervals(loop.state_dir) == [
        ("slot-1", LOOP_START, SECOND_PASS, SLOT_CLOSED),
        ("slot-2", LOOP_START, SECOND_PASS, cause_of_the_other_card),
        ("slot-1", SECOND_PASS, third_pass, repeated_cause),
        ("slot-2", SECOND_PASS, third_pass, SLOT_CLOSED),
        ("slot-1", third_pass, third_pass + LOOP_POLL_SECONDS, SLOT_CLOSED),
        ("slot-2", third_pass, third_pass + LOOP_POLL_SECONDS, repeated_cause),
    ]
    assert [(row["slot_id"], row["cause"]) for row in loop.ledger_rows("idle") if row["timestamp"] == third_pass] == [
        ("slot-2", READINESS_REFUSED)
    ]


def test_a_slot_whose_only_card_is_parked_idles_as_all_cards_parked(loop: TableModeLoop) -> None:
    FAILING_DRAFT(loop)
    loop.run(3)
    assert idle_intervals(loop.state_dir) == [
        ("slot-1", LOOP_START, SECOND_PASS, "draft_failed"),
        ("slot-1", SECOND_PASS, SECOND_PASS + LOOP_POLL_SECONDS, "all_cards_parked"),
    ]


def test_a_flow_that_exits_after_a_restart_keeps_its_launch_time_and_running_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launcher = StubLauncher()
    loop = TableModeLoop(tmp_path, monkeypatch, launcher)
    loop.cards.append(LAUNCH_READY_CARD)
    loop.run(1)
    loop.cards.clear()
    launcher.exit_codes["slot-1"] = 0
    loop.now += LOOP_POLL_SECONDS
    loop.run(2)
    assert attempt_intervals(loop.state_dir) == [("42", LOOP_START, SECOND_PASS)]
    assert idle_intervals(loop.state_dir) == [
        ("slot-1", SECOND_PASS, SECOND_PASS + LOOP_POLL_SECONDS, "queue_empty"),
    ]
    assert [row["timestamp"] for row in loop.ledger_rows("idle")] == [SECOND_PASS, SECOND_PASS + LOOP_POLL_SECONDS]


def test_a_restarted_loop_continues_the_intervals_without_an_overlap_or_a_hole(loop: TableModeLoop) -> None:
    loop.run(2)
    loop.now += LOOP_POLL_SECONDS
    loop.run(2)
    intervals = idle_intervals(loop.state_dir)
    assert [(started_at, ended_at) for _slot_id, started_at, ended_at, _cause in intervals] == [
        (LOOP_START + passes * LOOP_POLL_SECONDS, LOOP_START + (passes + 1) * LOOP_POLL_SECONDS) for passes in range(3)
    ]
    assert sum(ended_at - started_at for _slot_id, started_at, ended_at, _cause in intervals) == loop.now - LOOP_START
    assert orchestrator_gaps(loop.state_dir) == []


def test_three_single_pass_runs_one_poll_apart_write_two_adjoining_idle_rows_and_no_gap(loop: TableModeLoop) -> None:
    for _run in range(3):
        loop.run(1, "--once")
        loop.now += LOOP_POLL_SECONDS
    assert idle_intervals(loop.state_dir) == [
        ("slot-1", LOOP_START, SECOND_PASS, "queue_empty"),
        ("slot-1", SECOND_PASS, SECOND_PASS + LOOP_POLL_SECONDS, "queue_empty"),
    ]
    assert orchestrator_gaps(loop.state_dir) == []


def test_time_with_no_orchestrator_running_is_one_gap_row_and_no_slot_idle(loop: TableModeLoop) -> None:
    loop.run(2)
    loop.now += 50 * LOOP_POLL_SECONDS
    resumed_at = loop.now
    loop.run(2)
    assert orchestrator_gaps(loop.state_dir) == [(SECOND_PASS, resumed_at)]
    assert idle_intervals(loop.state_dir) == [
        ("slot-1", LOOP_START, SECOND_PASS, "queue_empty"),
        ("slot-1", resumed_at, resumed_at + LOOP_POLL_SECONDS, "queue_empty"),
    ]


def test_the_longest_wait_of_the_wake_listener_and_the_work_before_the_next_pass_are_no_orchestrator_gap(
    loop: TableModeLoop,
) -> None:
    work_before_the_pass = LOOP_POLL_SECONDS / 2
    next_pass = SECOND_PASS + LOOP_POLL_SECONDS + work_before_the_pass

    def hub_reader_ended_mid_wait() -> None:
        loop.now = next_pass

    loop.between_passes = [hub_reader_ended_mid_wait]
    loop.run(2)
    assert orchestrator_gaps(loop.state_dir) == []
    assert idle_intervals(loop.state_dir) == [("slot-1", LOOP_START, next_pass, "queue_empty")]


def test_slot_metrics_reports_the_idle_seconds_per_cause_and_the_time_with_no_orchestrator_of_a_loop_run(
    loop: TableModeLoop, capsys: pytest.CaptureFixture[str]
) -> None:
    refused_launch(FLOW_CAP_TEXT)(loop)
    loop.run(2)
    loop.now += 50 * LOOP_POLL_SECONDS
    loop.run(1, "--once")
    capsys.readouterr()
    window = ["--since", str(LOOP_START + 15.0), "--until", str(loop.now - 600.0)]
    args = cli.build_parser().parse_args(["slot-metrics", "--log", str(loop.state_dir / METRICS_FILE), *window])
    assert args._run(args) == 0
    assert capsys.readouterr().out.splitlines() == [
        "idle slot slot-1: seconds 45.0, by cause: flow_cap 45.0",
        "no orchestrator running: seconds 2400.0",
        "slot time slot-1: running 0.0, idle 45.0, no_orchestrator 2400.0, missing 0.0",
        "orchestrator tokens: 0",
    ]
