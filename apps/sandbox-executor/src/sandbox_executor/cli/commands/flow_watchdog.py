from __future__ import annotations

import argparse
import contextlib
import json
import sys
import time
from collections.abc import Callable
from dataclasses import replace

from sandbox_executor.cli.options import add_target_worktree_option
from sandbox_executor.flow_watchdog import (
    DEFAULT_MAX_RESUMES,
    ScanResult,
    WatchdogDeps,
    common_git_dir,
    format_finding_line,
    scan_once,
)

ORDER = 61


def _positive_seconds(value: str) -> float:
    seconds = float(value)
    if seconds <= 0:
        raise argparse.ArgumentTypeError(f"must be greater than 0, got {value}")
    return seconds


def _at_least_one(value: str) -> int:
    count = int(value)
    if count < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {value}")
    return count


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "flow-watchdog",
        help="Find holon flows whose driver process died and resume them from their checkpoints.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Classify and print every flow; resume nothing.")
    parser.add_argument(
        "--interval",
        type=_positive_seconds,
        default=None,
        metavar="SECONDS",
        help="Repeat the scan every SECONDS until interrupted (default: scan once).",
    )
    parser.add_argument(
        "--max-resumes",
        type=_at_least_one,
        default=DEFAULT_MAX_RESUMES,
        metavar="N",
        help=f"Resumes per flow without stage progress before giving up (default: {DEFAULT_MAX_RESUMES}).",
    )
    add_target_worktree_option(
        parser,
        default=".",
        help="Any worktree of the repository whose flows are scanned (default: current directory).",
    )
    parser.set_defaults(_run=run)


def _report(result: ScanResult, deps: WatchdogDeps, capped_slugs: set[str]) -> None:
    for finding in result.findings:
        print(format_finding_line(finding, deps.now()), flush=True)
    for diagnostic in result.diagnostics:
        if diagnostic["slug"] not in capped_slugs:
            capped_slugs.add(diagnostic["slug"])
            print(json.dumps(diagnostic, sort_keys=True), flush=True)


def run(
    args: argparse.Namespace,
    deps: WatchdogDeps | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    watchdog = deps or replace(WatchdogDeps(), lock_dir=lambda: common_git_dir(args.target_worktree))
    directory = watchdog.lock_dir()
    if directory is None:
        print(f"Error: '{args.target_worktree}' is not inside a git repository.", file=sys.stderr)
        return 2
    capped_slugs: set[str] = set()
    with contextlib.suppress(KeyboardInterrupt):
        while True:
            _report(scan_once(directory, watchdog, args.max_resumes, args.dry_run), watchdog, capped_slugs)
            if args.interval is None:
                break
            sleep(args.interval)
    return 1 if capped_slugs else 0
