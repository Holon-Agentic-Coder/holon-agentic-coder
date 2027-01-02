from __future__ import annotations

import functools
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from sandbox_executor.orchestration.card_moves import EVENT_LAUNCH, CardMover
from sandbox_executor.orchestration.flow_exit import classify_flow_exit, read_flow_state
from sandbox_executor.orchestration.github_budget import GitHubRequestBudget
from sandbox_executor.orchestration.host_limits import HostReading, admissible_runner_classes, stdlib_host_reading
from sandbox_executor.orchestration.launch_ledger import FAILED_OUTCOME, LAUNCH_ROW, LAUNCHED_OUTCOME, LaunchLedger
from sandbox_executor.orchestration.slot_card_flows import CardFlowFinder
from sandbox_executor.orchestration.slot_card_launcher import (
    CardLauncher,
    exit_unsettled,
    start_child,
    survived_launch,
)
from sandbox_executor.orchestration.slot_card_moves import SlotCardMoves, card_id_for_entry
from sandbox_executor.orchestration.slot_card_parking import CAUSE_ALL_CARDS_PARKED as CAUSE_ALL_CARDS_PARKED
from sandbox_executor.orchestration.slot_card_parking import (
    CardAttempt,
    CardFailure,
    SlotCardParking,
    card_input_fingerprint,
)
from sandbox_executor.orchestration.slot_drafting import DRAFTING_PICK_CLASS, DraftDispatcher
from sandbox_executor.orchestration.slot_exit_actions import FinishedFlow, SlotExitActions
from sandbox_executor.orchestration.slot_exit_settlement import resolve_exit_state
from sandbox_executor.orchestration.slot_gate import open_rows
from sandbox_executor.orchestration.slot_idle_time import SlotIdleTime, SlotPass, record_slot_pass
from sandbox_executor.orchestration.slot_keeper import (
    SlotQueueItem,
    active_leases,
    claim_card_lease,
    release_card_lease,
)
from sandbox_executor.orchestration.slot_launch_env import child_env as _child_env
from sandbox_executor.orchestration.slot_launch_refusal import SlotLaunchRefusals
from sandbox_executor.orchestration.slot_launcher import FlowLauncher as FlowLauncher
from sandbox_executor.orchestration.slot_launcher import LaunchedChild as LaunchedChild
from sandbox_executor.orchestration.slot_launcher import SubprocessLauncher as SubprocessLauncher
from sandbox_executor.orchestration.slot_post_merge import PostMergeRunner
from sandbox_executor.orchestration.slot_redraft import IntentReadiness
from sandbox_executor.orchestration.slot_resume import SlotResumes
from sandbox_executor.orchestration.slot_stage_budgets import SlotStageBudgets
from sandbox_executor.orchestration.slot_stage_runner import (
    STAGE_LOG_FILE,
    CardStages,
    SlotStageRunner,
    StageLog,
    stage_wiring,
)
from sandbox_executor.orchestration.slot_stage_runner import launch_record as _launch_record
from sandbox_executor.orchestration.slot_status import build_status_payload
from sandbox_executor.orchestration.slot_status_view import draining_slots, status_queue, status_slots
from sandbox_executor.orchestration.slot_table import SlotRow, load_slot_table
from sandbox_executor.orchestration.work_queue import WorkEntry, build_work_entries, pick_ready

DEFAULT_GRACE_SECONDS = 30.0
CAUSE_HOST_LIMIT = "host_limit"
CAUSE_QUEUE_EMPTY = "queue_empty"
CAUSE_ENTRY_SKIPPED = "entry_skipped"
CAUSE_SLOT_LEASED = "slot_leased"
CAUSE_NO_DRAFTER = "no_drafter"
CAUSE_DRAFT_FAILED = "draft_failed"
CAUSE_READINESS_REFUSED = "readiness_refused"
_LAUNCH_OWNER = "slot-orchestrator"


@dataclass(frozen=True)
class OrchestratorSeams:
    launcher: FlowLauncher = field(default_factory=SubprocessLauncher)
    now: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    host_probe: Callable[[], HostReading] = stdlib_host_reading
    # why: an uninjected reader reports nothing rather than guessing data, so an empty run never fabricates work
    read_open_pr_files: Callable[[], frozenset[str] | None] = lambda: None
    read_intent_cards: Callable[[], Iterable[dict[str, object]]] = lambda: ()
    read_finished_flows: Callable[[], Iterable[dict[str, object]]] = lambda: ()
    slot_free: Callable[[bool], None] = lambda free: None
    board_changed: Callable[[], None] = lambda: None
    card_read_idle_cause: Callable[[], str | None] = lambda: None
    budget: GitHubRequestBudget | None = None
    card_mover: CardMover | None = None
    drafter: DraftDispatcher | None = None
    stage_runner: SlotStageRunner | None = None
    readiness: IntentReadiness | None = None
    post_merge: PostMergeRunner | None = None
    # why: a ruff PLR0913 cap of 5 constructor parameters puts the flow state directory beside the other seams
    flow_state_dir: Path | None = None
    idle_time: SlotIdleTime | None = None
    monotonic: Callable[[], float] | None = None


@dataclass
class _PassState:
    idle: dict[str, str] = field(default_factory=dict)
    launched: dict[str, str] = field(default_factory=dict)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    remaining: list[WorkEntry] = field(default_factory=list)
    cards_by_id: dict[str, Mapping[str, object]] = field(default_factory=dict)
    parked_any: bool = False
    refused: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class _FillPlan:
    admissible: frozenset[str]
    quota_cause: str | None
    open_pr_files: frozenset[str] | None
    remaining: list[WorkEntry]
    parked_any: bool = False


class SlotOrchestrator:
    def __init__(
        self,
        *,
        slot_table_path: str | Path,
        state_dir: str | Path,
        lease_dir: str | Path,
        grace_seconds: float = DEFAULT_GRACE_SECONDS,
        seams: OrchestratorSeams | None = None,
    ) -> None:
        self._slot_table_path = Path(slot_table_path)
        self._state_dir = Path(state_dir)
        self._lease_dir = Path(lease_dir)
        self._grace_seconds = grace_seconds
        self._seams = seams if seams is not None else OrchestratorSeams()
        self._flow_state_dir = self._seams.flow_state_dir or self._state_dir
        self._ledger = LaunchLedger(self._state_dir / "launch-ledger.jsonl")
        self._drafter, exit_hooks = stage_wiring(
            self._seams.drafter, self._seams.stage_runner, self._state_dir, self._seams.now
        )
        self._budget = self._seams.budget or GitHubRequestBudget(
            read_json=lambda key: None, remaining_calls=lambda: 10_000
        )
        self._card_moves = SlotCardMoves(mover=self._seams.card_mover, budget=self._budget, ledger=self._ledger)
        self._card_stages = CardStages(StageLog(self._state_dir / STAGE_LOG_FILE), self._ledger, self._card_moves)
        flows = self._seams.launcher if isinstance(self._seams.launcher, CardFlowFinder) else None
        wired = isinstance(self._seams.launcher, CardLauncher)
        self._resumes = SlotResumes(
            self._state_dir, self._card_stages, wired, flow_state_dir=self._flow_state_dir, flows=flows
        )
        budgets = SlotStageBudgets(self._state_dir, self._ledger, self._card_moves)
        refusals = SlotLaunchRefusals(self._state_dir, self._card_stages, self._seams.readiness, resumes=self._resumes)
        self._stage_budgets, self._launch_refusals = budgets, refusals
        self._card_parking = SlotCardParking(self._state_dir, stage_log=self._card_stages.log)
        self._exit_actions = SlotExitActions(
            exit_hooks, self._seams.post_merge, self._ledger, self._card_moves, self._resumes, budgets, refusals
        )
        self._pending: list[WorkEntry] = []
        self._running: dict[str, WorkEntry] = {}
        self._draining: set[str] = set()

    def run_pass(self) -> dict[str, object]:
        exit_codes = self._seams.launcher.reap()
        if self._seams.post_merge is not None:
            self._seams.post_merge.check_awaiting()
        rows = load_slot_table(self._slot_table_path)
        now = self._seams.now()
        self._launch_refusals.begin_pass()
        if self._seams.idle_time is not None:
            self._seams.idle_time.begin_pass()
        self._apply_exit_actions(self._running_slots(), exit_codes, {row.slot_id: row for row in rows}, now)
        self._draining = draining_slots(rows, self._running)
        # why: one gate read serves the signal and the fill, so a slot opened mid-pass waits for the next board sync
        free_rows = tuple(row for row in open_rows(rows, self._state_dir) if row.slot_id not in self._running)
        self._seams.slot_free(bool(free_rows))
        raw_cards = tuple(self._seams.read_intent_cards())
        entries = [*build_work_entries(raw_cards, self._seams.read_finished_flows()), *self._pending]
        queue, budget_parked = self._stage_budgets.split_parked(entries)
        open_q, cards_by_id, parked_any = self._card_parking.prepare_pass(queue, raw_cards, self._seams.readiness, now)
        launchable, held = self._launch_refusals.split_held(open_q, cards_by_id, now)
        unheld = self._resumes.split_held(launchable, cards_by_id, self._running, persist=True)
        parked_any = parked_any or bool(budget_parked) or bool(held) or bool(unheld.held)
        held_cards = tuple(entry.entry_id for entry in (*queue, *budget_parked) if entry not in unheld.launchable)
        state = _PassState(remaining=unheld.launchable, cards_by_id=cards_by_id, parked_any=parked_any)
        self._fill_free_slots(rows, free_rows, state, now)
        self._retain_pending(state)
        slot_pass = SlotPass(rows, self._running, state.idle, state.skipped, state.launched, state.refused, held_cards)
        record_slot_pass(self._ledger, self._seams.idle_time, slot_pass, now)
        return build_status_payload(
            slots=status_slots(rows, self._running, self._draining, self._state_dir, self._flow_state_dir),
            queue=(*status_queue(state.remaining, state.skipped), *self._resumes.waiting_rows()),
            launch_refusals=self._launch_refusals.pass_refusals(open_q, cards_by_id, now),
        )

    def _queued_entries(self, raw_cards: Iterable[dict[str, object]]) -> list[WorkEntry]:
        entries = build_work_entries(raw_cards, self._seams.read_finished_flows())
        return self._stage_budgets.unparked([*entries, *self._pending])

    def _running_slots(self) -> dict[str, WorkEntry]:
        running = dict(self._running)
        held = {lease.slot_id for lease in active_leases(self._lease_dir, now=self._seams.now())}
        newest: dict[str, dict[str, Any]] = {}
        for row in self._ledger.rows():
            # why: a draft row records a finished job with no flow child, so it never marks a slot running
            if row.get("entry_class") == DRAFTING_PICK_CLASS:
                continue
            if row.get("kind") == LAUNCH_ROW and row.get("outcome") == LAUNCHED_OUTCOME:
                newest[str(row["slot_id"])] = row
        for slot_id, row in newest.items():
            if self._flow_is_alive(slot_id) or exit_unsettled(
                held, self._flow_state_dir, slot_id, float(row["timestamp"])
            ):
                running.setdefault(
                    slot_id,
                    WorkEntry(
                        str(row["entry_id"]),
                        str(row.get("entry_class", "")),
                        tuple(str(entry) for entry in row.get("files", [])),
                    ),
                )
        self._running.update({slot: entry for slot, entry in running.items() if slot not in self._running})
        return running

    def _flow_is_alive(self, slot_id: str) -> bool:
        # why: a slot whose resume is queued or parked holds a finished flow even when its launch record is gone
        return read_flow_state(self._flow_state_dir, slot_id) is None and not self._resumes.holds_finished_flow(slot_id)

    def _apply_exit_actions(
        self, running: dict[str, WorkEntry], exit_codes: Mapping[str, int], rows: Mapping[str, SlotRow], now: float
    ) -> None:
        for slot_id in list(running):
            before = self._launch_refusals.checkpoint_before_ns(slot_id)
            state = resolve_exit_state(self._flow_state_dir, slot_id, exit_codes, checkpoint_before_ns=before)
            if state is None:
                continue
            classification = classify_flow_exit(state, exit_codes.get(slot_id, 0))
            flow = FinishedFlow(slot_id, rows.get(slot_id), running.get(slot_id), classification, state)
            if (follow_up := self._exit_actions.settle(flow, now)) is not None:
                self._pending.append(follow_up)
            release_card_lease(self._lease_dir, slot_id)
            self._running.pop(slot_id, None)
            running.pop(slot_id, None)
            self._seams.board_changed()
        self._resumes.park_unlaunchable(rows, running, now)

    def _fill_free_slots(
        self, rows: tuple[SlotRow, ...], free_rows: tuple[SlotRow, ...], state: _PassState, now: float
    ) -> None:
        self._budget.refresh()
        plan = _FillPlan(
            admissible=admissible_runner_classes(rows, self._seams.host_probe()),
            # why: a card read served with no board sync under a low quota idles the fill even once the quota recovers
            quota_cause=self._seams.card_read_idle_cause() or self._budget.idle_cause,
            open_pr_files=self._seams.read_open_pr_files(),
            remaining=state.remaining,
            parked_any=state.parked_any,
        )
        for row in free_rows:
            self._slot_pass(row, plan, state, now)

    def _slot_pass(self, row: SlotRow, plan: _FillPlan, state: _PassState, now: float) -> None:
        if row.runner_class not in plan.admissible:
            state.idle[row.slot_id] = CAUSE_HOST_LIMIT
            return
        if plan.quota_cause is not None:
            state.idle[row.slot_id] = plan.quota_cause
            return
        if (resume := self._resumes.queued_by_slot().get(row.slot_id)) is not None:
            self._launch(row, resume, state, now)
            return
        result = pick_ready(plan.remaining, self._resumes.running_context(self._running, plan.open_pr_files))
        state.skipped.extend((skip.entry_id, skip.reason) for skip in result.skipped)
        if result.entry is None:
            if result.skipped:
                state.idle[row.slot_id] = CAUSE_ENTRY_SKIPPED
            elif not plan.remaining:
                state.idle[row.slot_id] = CAUSE_ALL_CARDS_PARKED if plan.parked_any else CAUSE_QUEUE_EMPTY
            return
        plan.remaining.remove(result.entry)
        self._launch_and_refill(row, result.entry, plan, state, now)

    def _launch_and_refill(
        self, row: SlotRow, entry: WorkEntry, plan: _FillPlan, state: _PassState, now: float
    ) -> None:
        if self._launch(row, entry, state, now) is not None:
            return
        refill = pick_ready(plan.remaining, self._resumes.running_context(self._running, plan.open_pr_files))
        if refill.entry is not None:
            plan.remaining.remove(refill.entry)
            self._launch(row, refill.entry, state, now)

    def _launch(self, row: SlotRow, entry: WorkEntry, state: _PassState, now: float) -> str | None:
        if entry.pick_class == DRAFTING_PICK_CLASS:
            return self._draft(row, entry, state, now)
        if not self._ledger.entry_needs_relaunch(entry.entry_id, still_alive=self._flow_is_alive(row.slot_id)):
            state.idle[row.slot_id] = CAUSE_SLOT_LEASED
            return None
        attempt = CardAttempt(row, entry, state.cards_by_id.get(entry.entry_id), now)
        if idle_cause := self._card_parking.check_readiness(attempt, self._card_stages, self._seams.readiness):
            state.idle[row.slot_id] = idle_cause
            state.refused[row.slot_id] = entry.entry_id
            return None
        lease = claim_card_lease(self._lease_dir, SlotQueueItem(row.slot_id, entry.files), _LAUNCH_OWNER, now=now)
        if lease is None:
            state.idle[row.slot_id] = CAUSE_SLOT_LEASED
            return None
        launch_env = _child_env(row.env_var_names)
        start = functools.partial(start_child, self._seams.launcher, row, entry, launch_env)
        wait = functools.partial(self._seams.sleep, self._grace_seconds)
        launch = functools.partial(survived_launch, start, self._flow_state_dir, row.slot_id, wait)
        staged = isinstance(self._seams.launcher, CardLauncher) and card_id_for_entry(entry.entry_id) is not None
        if not self._launch_refusals.settled_launch(attempt, launch, staged=staged, child_env=launch_env):
            release_card_lease(self._lease_dir, row.slot_id)
            return None
        self._card_moves.record(EVENT_LAUNCH, entry.entry_id, row.slot_id, now)
        self._stage_budgets.launched(row.slot_id, now)
        self._running[row.slot_id] = entry
        self._seams.board_changed()
        # why: a refill launch clears the earlier idle cause so the ledger never shows idle time for a running slot
        state.idle.pop(row.slot_id, None)
        state.launched[row.slot_id] = entry.entry_id
        return entry.entry_id

    def _draft(self, row: SlotRow, entry: WorkEntry, state: _PassState, now: float) -> str | None:
        if self._drafter is None:
            state.idle[row.slot_id] = CAUSE_NO_DRAFTER
            state.remaining.append(entry)
            return None
        fp = card_input_fingerprint(entry, state.cards_by_id.get(entry.entry_id), self._seams.readiness)
        with self._card_parking.claimed_attempt(entry.entry_id, row.slot_id, fp, now) as claimed:
            if not claimed:
                state.idle[row.slot_id] = CAUSE_ALL_CARDS_PARKED
                return None
            written = self._drafter.draft(row, entry)
            # why: the card entry id stays free so the ledger never mistakes its later launch for a duplicate
            draft_entry = replace(entry, entry_id=f"draft:{entry.entry_id}")
            self._ledger.append_row(
                _launch_record(row, draft_entry, LAUNCHED_OUTCOME if written else FAILED_OUTCOME, now).to_row()
            )
            if not written:
                self._card_parking.record_failure(entry.entry_id, CardFailure(CAUSE_DRAFT_FAILED, "", fp, row), now)
                state.idle[row.slot_id] = CAUSE_DRAFT_FAILED
                return None
            self._card_parking.record_success(entry.entry_id)
            state.idle.pop(row.slot_id, None)
            return draft_entry.entry_id

    def _retain_pending(self, state: _PassState) -> None:
        # why: these entries exist only here, so they survive the pass unless launched; a lost lease must not drop them
        launched_ids = set(state.launched.values())
        self._pending = [entry for entry in self._pending if entry.entry_id not in launched_ids]
