from __future__ import annotations

import argparse
import json
import subprocess
import time
from pathlib import Path

from sandbox_executor.orchestration import (
    SlotCapacity,
    SlotLaunchOutcome,
    SlotQueueItem,
    active_leases,
    schedule_ready_slots,
)

ORDER = 71
_POLL_SECONDS = 5.0
_TERMINAL_STATUSES = frozenset({"launched", "skipped_leased", "skipped_cap", "skipped_overlap"})


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "watch-slots",
        help="Backfill ready flow slots up to a concurrency cap using cross-host file leases (zero LLM tokens).",
    )
    parser.add_argument("--queue", required=True, help="Path to the slot queue JSON file (list of {slot_id, files}).")
    parser.add_argument("--cap", type=int, default=3, help="Maximum concurrent flows to keep running (default: 3).")
    parser.add_argument("--lease-dir", default=None, help="Shared lease directory (default: <queue dir>/slot-leases).")
    parser.add_argument("--once", action="store_true", help="Run a single scheduling pass and exit.")
    parser.add_argument("--json", action="store_true", help="Emit the launch outcomes as JSON.")
    parser.set_defaults(_run=run)


def _load_queue(queue_path: Path) -> list[SlotQueueItem]:
    raw = json.loads(queue_path.read_text(encoding="utf-8"))
    return [
        SlotQueueItem(slot_id=str(row["slot_id"]), files=tuple(str(entry) for entry in row.get("files", [])))
        for row in raw
    ]


def _launch_slot(item: SlotQueueItem) -> int:
    # why: launching a flow goes through the holon CLI so slot scheduling stays a 0-LLM host-side decision
    return int(subprocess.run(["holon", "flow", item.slot_id], check=False).returncode)


def _run_scheduling_pass(queue_path: Path, lease_dir: Path, cap: int) -> list[SlotLaunchOutcome]:
    queue = _load_queue(queue_path)
    active = len(active_leases(lease_dir))
    return schedule_ready_slots(
        queue,
        capacity=SlotCapacity(cap=cap, active_count=active),
        lease_dir=lease_dir,
        launcher_fn=_launch_slot,
    )


def run(args: argparse.Namespace) -> int:
    queue_path = Path(args.queue)
    lease_dir = Path(args.lease_dir) if args.lease_dir else queue_path.resolve().parent / "slot-leases"
    outcomes = _run_scheduling_pass(queue_path, lease_dir, args.cap)
    while not args.once and any(outcome.status == "launched" for outcome in outcomes):
        time.sleep(_POLL_SECONDS)
        outcomes = _run_scheduling_pass(queue_path, lease_dir, args.cap)
    if args.json:
        print(json.dumps([outcome.to_dict() for outcome in outcomes], indent=2))
    else:
        for outcome in outcomes:
            print(f"{outcome.slot_id}: {outcome.status}" + (f" ({outcome.detail})" if outcome.detail else ""))
    return 0 if all(outcome.status in _TERMINAL_STATUSES for outcome in outcomes) else 1
