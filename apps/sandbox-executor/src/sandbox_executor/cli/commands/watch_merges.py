from __future__ import annotations

import argparse
import contextlib
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from sandbox_executor.cli.options import add_target_worktree_option
from sandbox_executor.flow.github import watch_merges
from sandbox_executor.flow.github.adapter import GitHubAdapter

ORDER = 76


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "watch-merges",
        help="Poll merged pull requests and merge-queue length read-only via gh api graphql.",
    )
    parser.add_argument(
        "--repo", default=None, help="Repository as OWNER/NAME (default: derived from the origin remote)."
    )
    parser.add_argument(
        "--base", default=watch_merges.DEFAULT_BASE_BRANCH, help="Base branch to watch (default: main)."
    )
    parser.add_argument(
        "--state-file", default=None, help="State JSON path (default: ~/.holon/watch-merges/<repo>.json)."
    )
    parser.add_argument("--status", action="store_true", help="Report watcher freshness and exit without polling.")
    parser.add_argument(
        "--max-age-seconds",
        type=int,
        default=watch_merges.STATUS_MAX_AGE_SECONDS,
        help="Staleness window for --status (default: 600).",
    )
    parser.add_argument(
        "--once", action="store_true", help="Poll exactly once (default: loop every --interval seconds)."
    )
    parser.add_argument("--interval", type=int, default=240, help="Seconds between polls when looping (default: 240).")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    add_target_worktree_option(parser, default=".", help="Repository worktree used to derive OWNER/NAME and run gh.")
    parser.set_defaults(_run=run)


def _state_file(args: argparse.Namespace, repo: str) -> Path:
    return Path(args.state_file) if args.state_file else watch_merges.default_state_file(repo)


def _report_status(args: argparse.Namespace, state_file: Path) -> int:
    report = watch_merges.check_watch_status(state_file, max_age_seconds=args.max_age_seconds, now=datetime.now(UTC))
    if args.json:
        state = report.state.to_dict() if report.state else None
        print(
            json.dumps(
                {"fresh": report.fresh, "reason": report.reason, "age_seconds": report.age_seconds, "state": state}
            )
        )
    else:
        age = "never" if report.age_seconds is None else f"{report.age_seconds:.0f}s ago"
        print(f"watch-merges: {report.reason} (last poll {age})")
    return 0 if report.fresh else 1


def _print_poll(outcome: watch_merges.PollOutcome, args: argparse.Namespace) -> None:
    if args.json:
        merged = [
            {"number": pr.number, "title": pr.title, "merged_at": pr.merged_at} for pr in outcome.new_pull_requests
        ]
        print(
            json.dumps(
                {"repo": outcome.state.repo, "merge_queue_length": outcome.state.merge_queue_length, "merged": merged}
            )
        )
        return
    for pr in outcome.new_pull_requests:
        print(f"#{pr.number} {pr.title} merged {pr.merged_at}")
    print(f"merge queue length: {outcome.state.merge_queue_length}")


def _poll_loop(watcher: watch_merges.MergeQueueWatcher, args: argparse.Namespace) -> int:
    try:
        with contextlib.suppress(KeyboardInterrupt):
            while True:
                _print_poll(watcher.poll_once(), args)
                if args.once:
                    break
                time.sleep(args.interval)
    except watch_merges.MergeWatchError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


def run(args: argparse.Namespace) -> int:
    try:
        if args.status and args.state_file:
            # why: --status only reads the state file, so a worktree without a github.com remote need not resolve one.
            return _report_status(args, _state_file(args, ""))
        repo = args.repo or watch_merges.repo_from_remote(args.target_worktree)
        state_file = _state_file(args, repo)
        if args.status:
            return _report_status(args, state_file)
        adapter = GitHubAdapter(args.target_worktree or ".")
        watcher = watch_merges.MergeQueueWatcher(adapter, repo, base=args.base, state_file=state_file)
        return _poll_loop(watcher, args)
    except watch_merges.MergeWatchError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
