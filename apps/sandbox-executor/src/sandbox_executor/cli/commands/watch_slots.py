from __future__ import annotations

import argparse
import functools
import json
import socket
import subprocess
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import cast

from sandbox_executor.cli.commands._flow_registry_launch import seams_reading_flow_registry, watch_slots_registry_dir
from sandbox_executor.cli.commands.watch_slots_board_reads import BoardReadSchedule
from sandbox_executor.cli.commands.watch_slots_card_mover import GhProjectCardMover
from sandbox_executor.cli.commands.watch_slots_cards import add_card_options, card_seams
from sandbox_executor.cli.commands.watch_slots_queue import load_queue
from sandbox_executor.cli.commands.watch_slots_release import add_release_option, run_release_mode
from sandbox_executor.cli.commands.watch_slots_stages import add_stage_options, require_intent_dir, stage_seams
from sandbox_executor.cli.commands.watch_slots_status import SlotStatusReader
from sandbox_executor.cli.commands.watch_slots_time import seams_measuring_slot_time
from sandbox_executor.cli.options import add_target_worktree_option
from sandbox_executor.orchestration import (
    GitHubRequestBudget,
    LaunchLedger,
    OrchestratorSeams,
    SlotCapacity,
    SlotLaunchOutcome,
    SlotOrchestrator,
    SlotQueueItem,
    SlotTableError,
    active_leases,
    load_slot_table,
    schedule_ready_slots,
)
from sandbox_executor.orchestration.flow_lease import default_lease_dir, live_flow_count
from sandbox_executor.orchestration.flow_registry import FlowRegistry
from sandbox_executor.orchestration.slot_card_moves import SlotCardMoves
from sandbox_executor.orchestration.slot_gate import (
    SlotGate,
    SlotGateError,
    close_all_slots,
    close_slots,
    read_gate,
    reopen_slots,
    write_gate,
)
from sandbox_executor.orchestration.slot_superseded import settle_superseded_pass, superseded_sources
from sandbox_executor.orchestration.slot_table import SlotRow
from sandbox_executor.orchestration.superseded_pr_gh import worktree_runner
from sandbox_executor.orchestration.superseded_pr_settlement import ClosingResult
from sandbox_executor.orchestration.watch_slots_sync import (
    DEFAULT_POLL_SECONDS,
    MINIMUM_POLL_SECONDS,
    PushWakeListener,
    poll_seconds,
)

ORDER = 71
_POLL_SECONDS = DEFAULT_POLL_SECONDS
_TERMINAL_STATUSES = frozenset({"launched", "skipped_leased", "skipped_cap", "skipped_overlap"})
_NOTABLE_STATUSES = frozenset({"launched", "failed"})
_ALL_SLOTS = "all"


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "watch-slots",
        help="Backfill ready flow slots up to a concurrency cap using cross-host file leases (zero LLM tokens).",
    )
    parser.add_argument("--queue", default=None, help="Path to the slot queue JSON file (list of {slot_id, files}).")
    parser.add_argument("--cap", type=int, default=3, help="Maximum concurrent flows to keep running (default: 3).")
    parser.add_argument("--lease-dir", default=None, help="Shared lease directory (default: <queue dir>/slot-leases).")
    parser.add_argument(
        "--flow-lease-dir",
        default=None,
        help="Host-wide flow lease and flow record registry that holon flow writes (default: ~/.holon/flow-leases, "
        "whatever --lease-dir is).",
    )
    parser.add_argument("--once", action="store_true", help="Run a single scheduling pass and exit.")
    parser.add_argument("--json", action="store_true", help="Emit the launch outcomes as JSON.")
    parser.add_argument(
        "--slot-table", default=None, help="Path to the slot table JSON file driving the deterministic orchestrator."
    )
    parser.add_argument(
        "--state-dir", default=None, help="Orchestrator state directory (default: <slot table dir>/slot-state)."
    )
    parser.add_argument(
        "--grace-seconds", type=float, default=30.0, help="Seconds to confirm a launch is alive before claiming it."
    )
    parser.add_argument("--status", action="store_true", help="Print the slot table status without changing anything.")
    parser.add_argument(
        "--close",
        dest="close_slots",
        action="append",
        default=None,
        metavar="SLOT",
        help="Stop a slot id from the slot table, or 'all', from accepting new work (repeatable).",
    )
    parser.add_argument(
        "--open",
        dest="open_slots",
        action="append",
        default=None,
        metavar="SLOT",
        help="Re-open a slot id from the slot table, or 'all', for new work (repeatable).",
    )
    parser.add_argument(
        "--settle-superseded",
        action="store_true",
        help="Close superseded pull requests once their replacement merges and park the card when the replacement "
        "closes unmerged.",
    )
    parser.add_argument(
        "--poll-seconds",
        type=poll_seconds,
        default=_POLL_SECONDS,
        metavar="SECONDS",
        help="Longest wait between passes when no Event Hub push event arrives "
        f"(default: {_POLL_SECONDS}, minimum: {MINIMUM_POLL_SECONDS}).",
    )
    add_target_worktree_option(
        parser, default=".", help="Git worktree the gh and git settlement commands run in (default: current directory)."
    )
    add_stage_options(parser)
    add_card_options(parser)
    add_release_option(parser)
    parser.set_defaults(_run=run)


def _schedule_pass(
    queue: Sequence[SlotQueueItem], lease_dir: Path, cap: int, registry: Path
) -> list[SlotLaunchOutcome]:
    # why: a launched flow holds both a queue lease and its own flow lease, so the larger count never double counts
    active = max(len(active_leases(lease_dir)), live_flow_count(registry, host=socket.gethostname()))
    held_files = FlowRegistry(registry).live_files()
    return schedule_ready_slots(
        queue,
        capacity=SlotCapacity(cap=cap, active_count=active, held_files=held_files),
        lease_dir=lease_dir,
        # why: launching a flow goes through the holon CLI so slot scheduling stays a 0-LLM host-side decision
        launcher_fn=lambda item: (
            subprocess.run(["holon", "flow", "--lease-dir", str(registry), item.slot_id], check=False).returncode
        ),
    )


def _report(outcomes: Sequence[SlotLaunchOutcome], as_json: bool) -> None:
    if as_json:
        print(json.dumps([outcome.to_dict() for outcome in outcomes], indent=2))
        return
    for outcome in outcomes:
        print(f"{outcome.slot_id}: {outcome.status}" + (f" ({outcome.detail})" if outcome.detail else ""))


def _watch(
    queue: Sequence[SlotQueueItem],
    lease_dir: Path,
    args: argparse.Namespace,
    first_pass: list[SlotLaunchOutcome],
    flow_lease_dir: Path,
) -> tuple[list[SlotLaunchOutcome], set[str]]:
    # why: outcomes accumulate across passes so a failure seen on an intermediate pass stays in the report
    outcomes = list(first_pass)
    launched = {outcome.slot_id for outcome in outcomes if outcome.status == "launched"}
    failed = {outcome.slot_id for outcome in outcomes if outcome.status == "failed"}
    listener = PushWakeListener()
    # why: an unlaunched slot must keep being polled, since the cap is freed only when the running flows release it
    # why: a failed slot keeps its lease until the TTL, so watching it until the lease expires would hang the watch
    while pending := [item for item in queue if item.slot_id not in launched and item.slot_id not in failed]:
        listener.wait(args.poll_seconds, time.sleep)
        # why: only launched/failed rows are appended so a permanently blocked slot does not grow the report every poll
        pass_outcomes = _schedule_pass(pending, lease_dir, args.cap, flow_lease_dir)
        new_outcomes = [o for o in pass_outcomes if o.status in _NOTABLE_STATUSES]
        outcomes.extend(new_outcomes)
        launched.update(o.slot_id for o in new_outcomes if o.status == "launched")
        failed.update(o.slot_id for o in new_outcomes if o.status == "failed")
    return outcomes, failed


def _report_payload(payload: dict[str, object], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2))
        return
    for slot in cast("list[dict[str, object]]", payload["slots"]):
        entry = slot["entry_id"]
        waiting = f" since {slot['waiting_since']}: {slot['reason']}" if slot.get("waiting_since") else ""
        print(f"{slot['slot_id']}: {slot['state']}" + (f" ({entry})" if entry else "") + waiting)
    for entry in cast("list[dict[str, object]]", payload["queue"]):
        print(f"queued {entry['entry_id']}: {entry['reason']}")
    if payload.get("all_idle") is True:
        print("all slots idle")


def _table_payload(read_payload: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return read_payload()
    except (SlotTableError, SlotGateError) as exc:
        # why: the table is re-read every pass, so a table corrupted after startup must exit with the clean
        # why: watch-slots message of the initial load instead of a raw traceback
        raise SystemExit(f"watch-slots: {exc}") from exc


def _superseded_settlement(
    args: argparse.Namespace, state_dir: Path
) -> functools.partial[tuple[ClosingResult, ...]] | None:
    if not args.settle_superseded:
        return None
    worktree = Path(args.target_worktree)
    ledger = LaunchLedger(state_dir / "launch-ledger.jsonl")
    budget = GitHubRequestBudget(read_json=lambda key: None, remaining_calls=lambda: 10_000)
    gh = worktree_runner("gh", worktree)
    sources = superseded_sources(gh, worktree_runner("git", worktree))
    card_moves = SlotCardMoves(mover=GhProjectCardMover(gh), budget=budget, ledger=ledger)
    return functools.partial(settle_superseded_pass, sources, ledger, card_moves)


def _settled_table_pass(
    orchestrator: SlotOrchestrator, settlement: Callable[[float], object] | None, board_changed: Callable[[], None]
) -> dict[str, object]:
    if settlement is not None and settlement(time.time()):
        board_changed()
    return _table_payload(orchestrator.run_pass)


def _load_table(table_path: Path) -> tuple[SlotRow, ...]:
    try:
        return load_slot_table(table_path)
    except SlotTableError as exc:
        raise SystemExit(f"watch-slots: {exc}") from exc


def _table_state_dir(args: argparse.Namespace, table_path: Path) -> Path:
    return Path(args.state_dir) if args.state_dir else table_path.resolve().parent / "slot-state"


def _require_known_slots(rows: Sequence[SlotRow], slot_ids: Sequence[str]) -> None:
    known = {row.slot_id for row in rows} | {_ALL_SLOTS}
    for slot_id in slot_ids:
        if slot_id not in known:
            raise SystemExit(f"watch-slots: unknown slot {slot_id}")


def _apply_closes(state_dir: Path, slot_ids: Sequence[str]) -> None:
    if _ALL_SLOTS in slot_ids:
        close_all_slots(state_dir)
    if named := [slot_id for slot_id in slot_ids if slot_id != _ALL_SLOTS]:
        close_slots(state_dir, named)


def _apply_opens(state_dir: Path, slot_ids: Sequence[str]) -> None:
    if _ALL_SLOTS in slot_ids:
        write_gate(state_dir, SlotGate(closed=frozenset(), all_closed=False))
    if named := [slot_id for slot_id in slot_ids if slot_id != _ALL_SLOTS]:
        reopen_slots(state_dir, named)


def _gate_state_line(state_dir: Path) -> str:
    gate = read_gate(state_dir)
    if gate.all_closed:
        return "all slots closed"
    if gate.closed:
        return f"closed: {', '.join(sorted(gate.closed))}"
    return "all slots open"


def _run_gate_mode(args: argparse.Namespace, rows: Sequence[SlotRow], state_dir: Path) -> int:
    closes = args.close_slots or []
    opens = args.open_slots or []
    _require_known_slots(rows, [*closes, *opens])
    try:
        _apply_closes(state_dir, closes)
        _apply_opens(state_dir, opens)
        print(_gate_state_line(state_dir))
    except SlotGateError as exc:
        raise SystemExit(f"watch-slots: {exc}") from exc
    return 0


def _run_table_mode(args: argparse.Namespace) -> int:
    table_path = Path(args.slot_table)
    rows = _load_table(table_path)
    state_dir = _table_state_dir(args, table_path)
    if args.close_slots or args.open_slots:
        return _run_gate_mode(args, rows, state_dir)
    if args.release_cards:
        return run_release_mode(args, state_dir)
    table_dir = table_path.resolve().parent
    lease_dir = Path(args.lease_dir) if args.lease_dir else table_dir / "slot-leases"
    registry = watch_slots_registry_dir(args, default_lease_dir)
    seams = seams_reading_flow_registry(card_seams(args, state_dir, stage_seams(args, state_dir)), registry)
    if args.status:
        reader = SlotStatusReader(slot_table_path=table_path, state_dir=state_dir, lease_dir=lease_dir, seams=seams)
        _report_payload(_table_payload(reader.read_status), args.json)
        return 0
    orchestrator = SlotOrchestrator(
        slot_table_path=table_path,
        state_dir=state_dir,
        lease_dir=lease_dir,
        grace_seconds=args.grace_seconds,
        seams=seams_measuring_slot_time(seams, state_dir, args.poll_seconds),
    )
    settlement = _superseded_settlement(args, state_dir)
    board_changed = (seams or OrchestratorSeams()).board_changed
    payload = _settled_table_pass(orchestrator, settlement, board_changed)
    listener = None if args.once else PushWakeListener(repo=args.card_repo)
    if listener is not None:
        BoardReadSchedule(args.poll_seconds).run_loop(
            listener,
            time.sleep,
            board_changed,
            lambda: _settled_table_pass(orchestrator, settlement, board_changed),
        )
    _report_payload(payload, args.json)
    return 0


def _refuse_table_option_misuse(args: argparse.Namespace) -> None:
    gating = bool(args.close_slots or args.open_slots)
    if gating and not args.slot_table:
        raise SystemExit("watch-slots: --close and --open require --slot-table")
    if args.release_cards and not args.slot_table:
        raise SystemExit("watch-slots: --release-card requires --slot-table")
    if args.release_cards and gating:
        raise SystemExit("watch-slots: --release-card cannot be combined with --close or --open")


def run(args: argparse.Namespace) -> int:
    require_intent_dir(args)
    _refuse_table_option_misuse(args)
    if args.slot_table:
        return _run_table_mode(args)
    if not args.queue:
        raise SystemExit("watch-slots: one of --queue or --slot-table is required")
    queue_path = Path(args.queue)
    lease_dir = Path(args.lease_dir) if args.lease_dir else queue_path.resolve().parent / "slot-leases"
    flow_lease_dir = watch_slots_registry_dir(args, default_lease_dir)
    queue = load_queue(queue_path)
    outcomes = _schedule_pass(queue, lease_dir, args.cap, flow_lease_dir)
    failed: set[str] = set()
    if not args.once:
        outcomes, failed = _watch(queue, lease_dir, args, outcomes, flow_lease_dir)
    _report(outcomes, args.json)
    return 0 if not failed and all(outcome.status in _TERMINAL_STATUSES for outcome in outcomes) else 1
