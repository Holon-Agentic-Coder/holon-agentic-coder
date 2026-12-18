from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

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
    LaunchRecord,
)
from sandbox_executor.orchestration.slot_keeper import SlotQueueItem, claim_card_lease, release_card_lease
from sandbox_executor.orchestration.slot_status import (
    STATE_DRAINING,
    STATE_OPEN,
    STATE_RUNNING,
    SlotStateRow,
    WaitingEntry,
    build_status_payload,
)
from sandbox_executor.orchestration.slot_table import SlotRow, enabled_rows, load_slot_table
from sandbox_executor.orchestration.work_queue import (
    EligibilityContext,
    WorkEntry,
    build_eligibility_context,
    build_work_entries,
    pick_ready,
)

DEFAULT_GRACE_SECONDS = 30.0
CAUSE_HOST_LIMIT = "host_limit"
CAUSE_QUEUE_EMPTY = "queue_empty"
CAUSE_ENTRY_SKIPPED = "entry_skipped"
CAUSE_SLOT_LEASED = "slot_leased"
_REASON_WAITING = "waiting"
_LAUNCH_OWNER = "slot-orchestrator"


def _child_env(env_var_names: Iterable[str], environ: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if environ is None else environ
    # why: the child receives only the declared variables, plus PATH which the launcher itself needs to resolve holon
    resolved = {name: source[name] for name in env_var_names if name in source}
    if "PATH" in source:
        resolved["PATH"] = source["PATH"]
    return resolved


def _state_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


@dataclass(frozen=True)
class LaunchedChild:
    # why: poll returns None while the child runs and its exit code once it is gone, which is how the orchestrator
    # why: tells a live flow from one that exited inside the grace window
    poll: Callable[[], int | None]


class FlowLauncher(Protocol):
    def launch(self, row: SlotRow, child_env: dict[str, str]) -> LaunchedChild: ...

    def reap(self) -> None: ...


class SubprocessLauncher:
    # why: the child handle is retained so the orchestrator can poll it instead of leaking a defunct process
    def __init__(self) -> None:
        self._children: dict[str, subprocess.Popen[bytes]] = {}

    def launch(self, row: SlotRow, child_env: dict[str, str]) -> LaunchedChild:
        # why: launching a flow goes through the holon CLI so the orchestrator holds no merge or override authority
        # why: the flow starts non-blocking so the grace window observes the running flow instead of a finished one
        child = subprocess.Popen(["holon", "flow", row.slot_id], env=child_env)
        self._children[row.slot_id] = child
        return LaunchedChild(poll=child.poll)

    def reap(self) -> None:
        # why: poll is what reaps an exited child, so dropping the handle here keeps the daemon free of zombies
        for slot_id, child in list(self._children.items()):
            if child.poll() is not None:
                del self._children[slot_id]


def _launch_survived(exit_code: int | None, flow_state: dict[str, Any] | None, freshly_written: bool) -> bool:
    # why: a flow still running after the grace window is alive whatever is on disk; a state file written by a running
    # why: flow is reconciled on the next pass, and failing it now would release the lease under a live flow
    if exit_code is None:
        return True
    # why: a state file written during the grace window is this launch's own terminal state, so a flow that finished
    # why: its work in time counts as launched rather than as an instant exit that would relaunch it forever
    return freshly_written and exit_code == 0 and classify_flow_exit(flow_state, exit_code).flow_class == "ready"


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
    context: EligibilityContext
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
        self._budget = (
            seams.budget
            if seams is not None and seams.budget is not None
            else GitHubRequestBudget(read_json=lambda key: None, remaining_calls=lambda: 10_000)
        )
        self._pending: list[WorkEntry] = []
        self._running: dict[str, WorkEntry] = {}
        self._draining: set[str] = set()

    def run_pass(self) -> dict[str, object]:
        self._seams.launcher.reap()
        rows = load_slot_table(self._slot_table_path)
        now = self._seams.now()
        running = self._running_slots()
        self._apply_exit_actions(running, now)
        self._mark_draining(rows)
        state = _PassState(remaining=self._queued_entries())
        self._fill_open_slots(rows, state, now)
        self._retain_pending(state)
        self._record_idle(state, now)
        return build_status_payload(slots=self._status_slots(rows), queue=self._status_queue(state))

    def _queued_entries(self) -> list[WorkEntry]:
        return [*build_work_entries(self._seams.read_intent_cards(), self._seams.read_finished_flows()), *self._pending]

    def _running_slots(self) -> dict[str, WorkEntry]:
        running = dict(self._running)
        for row in self._ledger.rows():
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

    def _apply_exit_actions(self, running: dict[str, WorkEntry], now: float) -> None:
        for slot_id in list(running):
            state = read_flow_state(self._state_dir, slot_id)
            if state is None:
                continue
            self._take_exit_action(classify_flow_exit(state, 0), slot_id, now)
            release_card_lease(self._lease_dir, slot_id)
            self._running.pop(slot_id, None)
            running.pop(slot_id, None)

    def _take_exit_action(self, classification: FlowExitClassification, slot_id: str, now: float) -> None:
        action = classification.action
        if action == "request_acceptance_check":
            self._pending.append(WorkEntry(entry_id=f"acceptance:{slot_id}", pick_class="unmet_acceptance"))
        elif action == "requeue_resume":
            self._pending.append(WorkEntry(entry_id=f"resume:{slot_id}", pick_class="resumable_halted"))
        elif slot_id not in self._ledger.park_notified_slot_ids():
            self._ledger.record_park_notification(slot_id=slot_id, entry_id=f"park:{slot_id}", timestamp=now)

    def _mark_draining(self, rows: tuple[SlotRow, ...]) -> None:
        enabled = {row.slot_id for row in enabled_rows(rows)}
        # why: a removed or disabled slot keeps its flow running until it ends on its own; the slot only closes then
        self._draining = {slot_id for slot_id in self._running if slot_id not in enabled}

    def _fill_open_slots(self, rows: tuple[SlotRow, ...], state: _PassState, now: float) -> None:
        self._budget.refresh()
        plan = _FillPlan(
            admissible=admissible_runner_classes(rows, self._seams.host_probe()),
            quota_cause=self._budget.idle_cause,
            context=build_eligibility_context(
                running_flow_files=(f for entry in self._running.values() for f in entry.files),
                running_flow_count=len(self._running),
                read_open_pr_files=self._seams.read_open_pr_files,
            ),
            remaining=state.remaining,
        )
        for row in enabled_rows(rows):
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
        result = pick_ready(plan.remaining, plan.context)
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
        refill = pick_ready(plan.remaining, plan.context)
        if refill.entry is not None:
            plan.remaining.remove(refill.entry)
            self._launch(row, refill.entry, state, now)

    def _launch(self, row: SlotRow, entry: WorkEntry, state: _PassState, now: float) -> str | None:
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
        alive = _launch_survived(exit_code, flow_state, freshly_written)
        self._ledger.record_launch(
            LaunchRecord(
                slot_id=row.slot_id,
                entry_id=entry.entry_id,
                entry_class=entry.pick_class,
                outcome=LAUNCHED_OUTCOME if alive else FAILED_OUTCOME,
                timestamp=now,
                env_var_names=row.env_var_names,
                files=entry.files,
                agent=row.agent,
                model=row.model,
            )
        )
        if not alive:
            release_card_lease(self._lease_dir, row.slot_id)
            return None
        self._running[row.slot_id] = entry
        state.launched[row.slot_id] = entry.entry_id
        return entry.entry_id

    def _retain_pending(self, state: _PassState) -> None:
        # why: an acceptance or resume entry exists only here, so it must survive the pass unless it launched; a
        # why: picked entry already left remaining, and a lost lease must not drop the follow-up work for good
        launched_ids = set(state.launched.values())
        self._pending = [entry for entry in self._pending if entry.entry_id not in launched_ids]

    def _record_idle(self, state: _PassState, now: float) -> None:
        for slot_id, cause in state.idle.items():
            self._ledger.record_idle(slot_id=slot_id, cause=cause, timestamp=now)

    def _status_slots(self, rows: tuple[SlotRow, ...]) -> tuple[SlotStateRow, ...]:
        table_rows = [
            SlotStateRow(
                slot_id=row.slot_id,
                state=self._slot_state(row.slot_id),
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

    def _slot_state(self, slot_id: str) -> str:
        if slot_id in self._running:
            return STATE_DRAINING if slot_id in self._draining else STATE_RUNNING
        return STATE_OPEN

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
