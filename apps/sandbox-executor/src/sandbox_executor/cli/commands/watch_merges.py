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
from sandbox_executor.orchestration import budget_recheck_trigger

ORDER = 76


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "watch-merges",
        help=(
            "Poll merged pull requests and merge-queue length via gh api graphql; unless --no-budget-recheck is given, "
            "also comment on open flow pull requests that fail the module budget after a lint or hygiene config merge."
        ),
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
    parser.add_argument(
        "--no-budget-recheck",
        action="store_true",
        help="Keep the poll read-only; without this flag the command may comment on pull requests.",
    )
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


def _budget_recheck_trigger(
    args: argparse.Namespace, adapter: GitHubAdapter, repo: str, state_file: Path
) -> budget_recheck_trigger.RecheckTrigger | None:
    if args.no_budget_recheck:
        return None
    try:
        origin_repo = watch_merges.repo_from_remote(args.target_worktree) if args.repo else repo
    except watch_merges.MergeWatchError as error:
        print(f"budget re-check disabled: {error}", file=sys.stderr)
        return None
    # why: heads are fetched from origin, so commenting on another repository would judge the wrong commits.
    if origin_repo.casefold() != repo.casefold():
        print(f"budget re-check disabled: origin is {origin_repo}, the watched repository is {repo}", file=sys.stderr)
        return None
    return budget_recheck_trigger.RecheckTrigger(
        adapter,
        adapter.repo_dir,
        origin_repo,
        args.base,
        state_file.with_name(state_file.stem + budget_recheck_trigger.STATE_FILE_SUFFIX),
    )


def _report_budget_recheck(trigger: budget_recheck_trigger.RecheckTrigger | None) -> None:
    if trigger is None:
        return
    for line in budget_recheck_trigger.run_budget_recheck(trigger).lines:
        print(line, file=sys.stderr)


def _poll_loop(
    watcher: watch_merges.MergeQueueWatcher,
    args: argparse.Namespace,
    trigger: budget_recheck_trigger.RecheckTrigger | None,
) -> int:
    try:
        with contextlib.suppress(KeyboardInterrupt):
            while True:
                _print_poll(watcher.poll_once(), args)
                _report_budget_recheck(trigger)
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
        return _poll_loop(watcher, args, _budget_recheck_trigger(args, adapter, repo, state_file))
    except watch_merges.MergeWatchError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
