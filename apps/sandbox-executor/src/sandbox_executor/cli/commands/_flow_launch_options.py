from __future__ import annotations

import argparse


def _pull_request_number(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a positive pull request number, got {value!r}") from None
    if number < 1:
        raise argparse.ArgumentTypeError(f"expected a positive pull request number, got {value!r}")
    return number


def _positive_poll_seconds(value: str) -> int:
    try:
        seconds = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a positive number of seconds, got {value!r}") from None
    if seconds < 1:
        raise argparse.ArgumentTypeError(f"expected a positive number of seconds, got {value!r}")
    return seconds


def add_launch_gate_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--allow-overlap",
        action="store_true",
        help=(
            "Admit Stage 3 even when the plan's touch set overlaps a flow in flight (an open flow pull request or a "
            "local flow at execute or review); the override is recorded in executions.jsonl on the plan branch."
        ),
    )
    parser.add_argument(
        "--supersedes",
        action="append",
        type=_pull_request_number,
        metavar="PR_NUMBER",
        default=None,
        help=(
            "Name an open flow pull request this re-cut supersedes; Stage 3 admission ignores only that pull "
            "request's overlap and logs the exemption. May be repeated; a resume adds the numbers to the "
            "checkpointed ones. Nothing is written to the ledgers."
        ),
    )
    parser.add_argument(
        "--no-wait-on-overlap",
        action="store_true",
        help=(
            "Stop with the overlap refusal when the launch's scope overlaps a flow in flight, instead of waiting for "
            "the overlapping flows to merge or finish."
        ),
    )
    parser.add_argument(
        "--overlap-poll-seconds",
        type=_positive_poll_seconds,
        default=60,
        metavar="SECONDS",
        help="How often a launch waiting on an overlap re-checks admission, in seconds (default 60).",
    )
