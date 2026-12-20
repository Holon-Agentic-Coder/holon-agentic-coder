from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

from sandbox_executor.orchestration.card_moves import EVENT_LAUNCH, EVENT_PARK, CardMover
from sandbox_executor.orchestration.flow_exit import (
    FlowExitClassification,
    classify_flow_exit,
    flow_state_path,
    read_flow_state,
)
from sandbox_executor.orchestration.github_budget import GitHubRequestBudget
from sandbox_executor.orchestration.host_limits import HostReading, admissible_runner_classes, stdlib_host_reading
from sandbox_executor.orchestration.launch_ledger import (
    FAILED_OUTCOME,
    LAUNCH_ROW,
    LAUNCHED_OUTCOME,
    LaunchLedger,
)
from sandbox_executor.orchestration.slot_card_moves import SlotCardMoves
from sandbox_executor.orchestration.slot_drafting import DRAFTING_PICK_CLASS, DraftDispatcher
from sandbox_executor.orchestration.slot_gate import closed_slot_ids, is_all_closed, open_rows
from sandbox_executor.orchestration.slot_keeper import SlotQueueItem, claim_card_lease, release_card_lease
from sandbox_executor.orchestration.slot_launch_env import child_env as _child_env
from sandbox_executor.orchestration.slot_launch_env import state_mtime_ns as _state_mtime_ns
from sandbox_executor.orchestration.slot_launch_survival import launch_survived
from sandbox_executor.orchestration.slot_launcher import FlowLauncher as FlowLauncher
from sandbox_executor.orchestration.slot_launcher import LaunchedChild as LaunchedChild
from sandbox_executor.orchestration.slot_launcher import SubprocessLauncher as SubprocessLauncher
from sandbox_executor.orchestration.slot_stage_budgets import SlotStageBudgets
from sandbox_executor.orchestration.slot_stage_runner import SlotStageRunner, acceptance_verified, stage_wiring
from sandbox_executor.orchestration.slot_stage_runner import launch_record as _launch_record
from sandbox_executor.orchestration.slot_status import (
    STATE_CLOSED,
    STATE_DRAINING,
    STATE_OPEN,
    STATE_RUNNING,
    SlotStateRow,
    WaitingEntry,
    build_status_payload,
)
from sandbox_executor.orchestration.slot_table import SlotRow, enabled_rows, load_slot_table
from sandbox_executor.orchestration.work_queue import (
    WorkEntry,
    build_running_context,
    build_work_entries,
    pick_ready,
)

DEFAULT_GRACE_SECONDS = 30.0
CAUSE_HOST_LIMIT = "host_limit"
CAUSE_QUEUE_EMPTY = "queue_empty"
CAUSE_ENTRY_SKIPPED = "entry_skipped"
CAUSE_SLOT_LEASED = "slot_leased"
CAUSE_NO_DRAFTER = "no_drafter"
CAUSE_DRAFT_FAILED = "draft_failed"
_REASON_WAITING = "waiting"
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
    budget: GitHubRequestBudget | None = None
    card_mover: CardMover | None = None
    drafter: DraftDispatcher | None = None
    stage_runner: SlotStageRunner | None = None


@dataclass
class _PassState:
    idle: dict[str, str] = field(default_factory=dict)
    launched: dict[str, str] = field(default_factory=dict)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    remaining: list[WorkEntry] = field(default_factory=list)


@dataclass(frozen=True)
class _FillPlan:
    admissible: frozenset[str]
    quota_cause: str | None
    open_pr_files: frozenset[str] | None
    remaining: list[WorkEntry]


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
        self._ledger = LaunchLedger(self._state_dir / "launch-ledger.jsonl")
        self._drafter, self._exit_hooks = stage_wiring(
            self._seams.drafter, self._seams.stage_runner, self._state_dir, self._seams.now
        )
        self._budget = (
            seams.budget
            if seams is not None and seams.budget is not None
            else GitHubRequestBudget(read_json=lambda key: None, remaining_calls=lambda: 10_000)
        )
        self._card_moves = SlotCardMoves(
            mover=seams.card_mover if seams is not None else None, budget=self._budget, ledger=self._ledger
        )
        self._stage_budgets = SlotStageBudgets(self._state_dir, self._ledger, self._card_moves)
        self._pending: list[WorkEntry] = []
        self._running: dict[str, WorkEntry] = {}
        self._draining: set[str] = set()

    def run_pass(self) -> dict[str, object]:
        exit_codes = self._seams.launcher.reap()
        rows = load_slot_table(self._slot_table_path)
        now = self._seams.now()
        running = self._running_slots()
        self._apply_exit_actions(running, exit_codes, {row.slot_id: row for row in rows}, now)
        self._mark_draining(rows)
        state = _PassState(remaining=self._queued_entries())
        self._fill_open_slots(rows, state, now)
        self._retain_pending(state)
        self._record_idle(state, now)
        return build_status_payload(slots=self._status_slots(rows), queue=self._status_queue(state))

    def _queued_entries(self) -> list[WorkEntry]:
        entries = build_work_entries(self._seams.read_intent_cards(), self._seams.read_finished_flows())
        return self._stage_budgets.unparked([*entries, *self._pending])

    def _running_slots(self) -> dict[str, WorkEntry]:
        running = dict(self._running)
        for row in self._ledger.rows():
            # why: a draft row records a finished job with no flow child, so it never marks a slot running
            if row.get("entry_class") == DRAFTING_PICK_CLASS:
                continue
            if row.get("kind") == LAUNCH_ROW and row.get("outcome") == LAUNCHED_OUTCOME:
                slot_id = str(row["slot_id"])
                if self._flow_is_alive(slot_id):
                    running.setdefault(
                        slot_id,
                        WorkEntry(
                            entry_id=str(row["entry_id"]),
                            pick_class=str(row.get("entry_class", "")),
                            files=tuple(str(entry) for entry in row.get("files", [])),
                        ),
                    )
        self._running.update({slot: entry for slot, entry in running.items() if slot not in self._running})
        return running

    def _flow_is_alive(self, slot_id: str) -> bool:
        return read_flow_state(self._state_dir, slot_id) is None

    def _apply_exit_actions(
        self, running: dict[str, WorkEntry], exit_codes: Mapping[str, int], rows: Mapping[str, SlotRow], now: float
    ) -> None:
        for slot_id in list(running):
            state = read_flow_state(self._state_dir, slot_id)
            if state is None:
                continue
            if not self._stage_budgets.settle_exit(slot_id, running.get(slot_id), state, now):
                classification = classify_flow_exit(state, exit_codes.get(slot_id, 0))
                record = None
                if self._exit_hooks is not None and slot_id in rows:
                    record = self._exit_hooks.flow_exited(rows[slot_id], classification, running.get(slot_id), state)
                self._take_exit_action(classification, slot_id, now, verified=acceptance_verified(record))
            release_card_lease(self._lease_dir, slot_id)
            self._running.pop(slot_id, None)
            running.pop(slot_id, None)

    def _take_exit_action(
        self, classification: FlowExitClassification, slot_id: str, now: float, *, verified: bool = False
    ) -> None:
        action = classification.action
        if action == "request_acceptance_check":
            if not verified:
                self._pending.append(WorkEntry(entry_id=f"acceptance:{slot_id}", pick_class="unmet_acceptance"))
        elif action == "requeue_resume":
            self._pending.append(WorkEntry(entry_id=f"resume:{slot_id}", pick_class="resumable_halted"))
        else:
            if slot_id not in self._ledger.park_notified_slot_ids():
                self._ledger.record_park_notification(slot_id=slot_id, entry_id=f"park:{slot_id}", timestamp=now)
            running_entry = self._running.get(slot_id)
            # why: notify rows never clear, so a relaunched slot parks again; the card move dedupes on the launch
            # why: the fallback park id names a slot, not a card, so card_id_for_entry gives it no card by construction
            if not self._card_moves.park_recorded_since_launch(slot_id):
                self._card_moves.record(
                    EVENT_PARK, running_entry.entry_id if running_entry else f"park:{slot_id}", slot_id, now
                )

    def _mark_draining(self, rows: tuple[SlotRow, ...]) -> None:
        enabled = {row.slot_id for row in enabled_rows(rows)}
        # why: a removed or disabled slot keeps its flow running until it ends on its own; the slot only closes then
        self._draining = {slot_id for slot_id in self._running if slot_id not in enabled}

    def _fill_open_slots(self, rows: tuple[SlotRow, ...], state: _PassState, now: float) -> None:
        self._budget.refresh()
        plan = _FillPlan(
            admissible=admissible_runner_classes(rows, self._seams.host_probe()),
            quota_cause=self._budget.idle_cause,
            open_pr_files=self._seams.read_open_pr_files(),
            remaining=state.remaining,
        )
        for row in open_rows(rows, self._state_dir):
            if row.slot_id in self._running:
                continue
            self._slot_pass(row, plan, state, now)

    def _slot_pass(self, row: SlotRow, plan: _FillPlan, state: _PassState, now: float) -> None:
        if row.runner_class not in plan.admissible:
            state.idle[row.slot_id] = CAUSE_HOST_LIMIT
            return
        if plan.quota_cause is not None:
            state.idle[row.slot_id] = plan.quota_cause
            return
        result = pick_ready(plan.remaining, build_running_context(self._running, plan.open_pr_files))
        state.skipped.extend((skip.entry_id, skip.reason) for skip in result.skipped)
        if result.entry is None:
            if result.skipped:
                state.idle[row.slot_id] = CAUSE_ENTRY_SKIPPED
            elif not plan.remaining:
                state.idle[row.slot_id] = CAUSE_QUEUE_EMPTY
            return
        plan.remaining.remove(result.entry)
        self._launch_and_refill(row, result.entry, plan, state, now)

    def _launch_and_refill(
        self, row: SlotRow, entry: WorkEntry, plan: _FillPlan, state: _PassState, now: float
    ) -> None:
        if self._launch(row, entry, state, now) is not None:
            return
        refill = pick_ready(plan.remaining, build_running_context(self._running, plan.open_pr_files))
        if refill.entry is not None:
            plan.remaining.remove(refill.entry)
            self._launch(row, refill.entry, state, now)

    def _launch(self, row: SlotRow, entry: WorkEntry, state: _PassState, now: float) -> str | None:
        if entry.pick_class == DRAFTING_PICK_CLASS:
            return self._draft(row, entry, state, now)
        if not self._ledger.entry_needs_relaunch(entry.entry_id, still_alive=self._flow_is_alive(row.slot_id)):
            state.idle[row.slot_id] = CAUSE_SLOT_LEASED
            return None
        lease = claim_card_lease(self._lease_dir, SlotQueueItem(row.slot_id, entry.files), _LAUNCH_OWNER, now=now)
        if lease is None:
            state.idle[row.slot_id] = CAUSE_SLOT_LEASED
            return None
        child_env = _child_env(row.env_var_names)
        state_path = flow_state_path(self._state_dir, row.slot_id)
        stamp_before = _state_mtime_ns(state_path)
        child = self._seams.launcher.launch(row, child_env)
        self._seams.sleep(self._grace_seconds)
        exit_code = child.poll()
        flow_state = read_flow_state(self._state_dir, row.slot_id)
        # why: an unchanged stamp means a stale terminal state from an earlier run of this slot, not the new flow's own
        freshly_written = flow_state is not None and _state_mtime_ns(state_path) != stamp_before
        alive = launch_survived(exit_code, flow_state, freshly_written)
        self._ledger.record_launch(_launch_record(row, entry, LAUNCHED_OUTCOME if alive else FAILED_OUTCOME, now))
        if not alive:
            release_card_lease(self._lease_dir, row.slot_id)
            return None
        self._card_moves.record(EVENT_LAUNCH, entry.entry_id, row.slot_id, now)
        self._stage_budgets.launched(row.slot_id, now)
        self._running[row.slot_id] = entry
        # why: a refill launch clears the earlier idle cause so the ledger never shows idle time for a running slot
        state.idle.pop(row.slot_id, None)
        state.launched[row.slot_id] = entry.entry_id
        return entry.entry_id

    def _draft(self, row: SlotRow, entry: WorkEntry, state: _PassState, now: float) -> str | None:
        if self._drafter is None:
            state.idle[row.slot_id] = CAUSE_NO_DRAFTER
            state.remaining.append(entry)
            return None
        written = self._drafter.draft(row, entry)
        # why: the card's own entry id stays free so the ledger never mistakes its later flow launch for a duplicate
        draft_entry = replace(entry, entry_id=f"draft:{entry.entry_id}")
        self._ledger.record_launch(
            _launch_record(row, draft_entry, LAUNCHED_OUTCOME if written else FAILED_OUTCOME, now)
        )
        if not written:
            state.idle[row.slot_id] = CAUSE_DRAFT_FAILED
            return None
        state.idle.pop(row.slot_id, None)
        return draft_entry.entry_id

    def _retain_pending(self, state: _PassState) -> None:
        # why: these entries exist only here, so they survive the pass unless launched; a lost lease must not drop them
        launched_ids = set(state.launched.values())
        self._pending = [entry for entry in self._pending if entry.entry_id not in launched_ids]

    def _record_idle(self, state: _PassState, now: float) -> None:
        for slot_id, cause in state.idle.items():
            self._ledger.record_idle(slot_id=slot_id, cause=cause, timestamp=now)

    def _status_slots(self, rows: tuple[SlotRow, ...]) -> tuple[SlotStateRow, ...]:
        closed = self._closed_slot_ids(enabled_rows(rows))
        table_rows = [
            SlotStateRow(
                slot_id=row.slot_id,
                state=self._slot_state(row.slot_id, closed),
                entry_id=self._running[row.slot_id].entry_id if row.slot_id in self._running else "",
                runner_class=row.runner_class,
            )
            for row in enabled_rows(rows)
        ]
        draining_rows = [
            SlotStateRow(slot_id=slot_id, state=STATE_DRAINING, entry_id=self._running[slot_id].entry_id)
            for slot_id in sorted(self._draining)
        ]
        return tuple(table_rows) + tuple(draining_rows)

    def _closed_slot_ids(self, table_rows: tuple[SlotRow, ...]) -> frozenset[str]:
        if is_all_closed(self._state_dir):
            return frozenset(row.slot_id for row in table_rows)
        return closed_slot_ids(self._state_dir)

    def _slot_state(self, slot_id: str, closed: frozenset[str]) -> str:
        if slot_id in self._running:
            return STATE_DRAINING if slot_id in self._draining or slot_id in closed else STATE_RUNNING
        return STATE_CLOSED if slot_id in closed else STATE_OPEN

    def _status_queue(self, state: _PassState) -> tuple[WaitingEntry, ...]:
        skipped = dict(state.skipped)
        rows = [
            WaitingEntry(
                entry_id=entry.entry_id,
                pick_class=entry.pick_class,
                reason=skipped.get(entry.entry_id, _REASON_WAITING),
            )
            for entry in state.remaining
        ]
        return tuple(rows)
