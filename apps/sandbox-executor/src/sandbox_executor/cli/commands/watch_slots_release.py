from __future__ import annotations

import argparse
from pathlib import Path

from sandbox_executor.orchestration.slot_resume_parking import release_held_card
from sandbox_executor.orchestration.slot_resume_records import SLOT_RESUMES_FILE


def add_release_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--release-card",
        dest="release_cards",
        action="append",
        default=None,
        metavar="CARD",
        help="Release a card the orchestrator holds parked and reset its resume count; it resumes its flow from a "
        "checkpoint, a card held only by intent branches is released by setting those branches aside (none is "
        "deleted), and a card whose flow left another branch or a state file stays parked at the next pass with the "
        "reason named (repeatable, requires --slot-table).",
    )


def run_release_mode(args: argparse.Namespace, state_dir: Path) -> int:
    records_path = state_dir / SLOT_RESUMES_FILE
    for card_id in args.release_cards:
        try:
            print(release_held_card(records_path, card_id))
        except ValueError as exc:
            raise SystemExit(f"watch-slots: {exc}") from exc
    return 0
