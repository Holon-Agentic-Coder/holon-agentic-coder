from __future__ import annotations

import argparse
import dataclasses
import functools
import math
import re
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sandbox_executor.cli.commands._flow_registry_launch import spawn_with_lease_dir, watch_slots_registry_dir
from sandbox_executor.cli.commands._flow_terminal import state_file_path
from sandbox_executor.cli.commands.watch_slots_card_mover import GhProjectCardMover
from sandbox_executor.cli.commands.watch_slots_stages import intent_files_in
from sandbox_executor.git_flow import is_default_branch_worktree, worktree_toplevel
from sandbox_executor.git_flow_worktrees import derive_worktree_layout
from sandbox_executor.orchestration.flow_exit import slot_state_path
from sandbox_executor.orchestration.github_budget import GitHubRequestBudget
from sandbox_executor.orchestration.launch_ledger import LaunchLedger
from sandbox_executor.orchestration.project_board_rest import RestBoardResult, read_project_board_rest
from sandbox_executor.orchestration.slot_card_feed import ProjectCardFeed, project_items_from_gh
from sandbox_executor.orchestration.slot_card_launcher import CardFlowLauncher, FlowTarget
from sandbox_executor.orchestration.slot_card_moves import SlotCardMoves
from sandbox_executor.orchestration.slot_orchestrator import OrchestratorSeams
from sandbox_executor.orchestration.slot_post_merge import PostMergeRunner
from sandbox_executor.orchestration.slot_readiness_check import HolonLaunchCheck
from sandbox_executor.orchestration.slot_stage_runner import STAGE_LOG_FILE, StageLog
from sandbox_executor.orchestration.superseded_pr_gh import GhRunner, worktree_runner
from sandbox_executor.orchestration.watch_slots_sync import BoardListingCache
from sandbox_executor.slot_acceptance_signals import build_promotion_state_reader

MISSING_JOB_COMMAND = "watch-slots: --card-project requires --job-command"
MISSING_CARD_REPO = "watch-slots: --card-project requires --card-repo"
MISSING_CARD_PROJECT = "watch-slots: --card requires --card-project"
_CARD_PROJECT = re.compile(r"(?P<owner>[A-Za-z0-9][A-Za-z0-9-]*)/(?P<number>[1-9]\d*)")
_CARD_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+")
_FLOW_STATE_SUBDIR = Path(".holon") / "flow"
_GRAPHQL_REMAINING = ["api", "rate_limit", "--jq", ".resources.graphql.remaining"]


def _positive_card_number(value: str) -> int:
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a positive integer") from error
    if number <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def add_card_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--card-project",
        default=None,
        metavar="OWNER/NUMBER",
        help="GitHub Project whose Ready cards table mode picks, drafts, launches and follows to merge "
        "(needs --job-command and --card-repo).",
    )
    parser.add_argument(
        "--card-repo", default=None, metavar="OWNER/NAME", help="Repository whose issues are the Project cards."
    )
    parser.add_argument(
        "--card",
        action="append",
        dest="cards",
        default=None,
        metavar="N",
        type=_positive_card_number,
        help="Restrict the card feed to the named cards in --card-repo (repeatable).",
    )
    parser.add_argument(
        "--flow-state-dir",
        default=None,
        help="Directory whose state-<slug>.json files are read for launched flows (default: the state file each "
        "launched flow writes in its own worktree).",
    )


def card_project(args: argparse.Namespace) -> tuple[str, int]:
    match = _CARD_PROJECT.fullmatch(args.card_project)
    if match is None:
        raise SystemExit(f"watch-slots: --card-project must be OWNER/NUMBER, got {args.card_project!r}")
    return match["owner"], int(match["number"])


def card_repo(args: argparse.Namespace) -> str:
    if not args.card_repo:
        raise SystemExit(MISSING_CARD_REPO)
    if not _CARD_REPO.fullmatch(args.card_repo):
        raise SystemExit(f"watch-slots: --card-repo must be OWNER/NAME, got {args.card_repo!r}")
    return args.card_repo


def flow_state_dir(args: argparse.Namespace) -> Path:
    if args.flow_state_dir:
        return Path(args.flow_state_dir)
    return Path(args.target_worktree).resolve() / _FLOW_STATE_SUBDIR


def launched_state_path(args: argparse.Namespace, intent: dict[str, Any]) -> Path:
    slug = str(intent["slug"])
    if args.flow_state_dir:
        return slot_state_path(flow_state_dir(args).resolve(), slug)
    target = str(Path(args.target_worktree).resolve())
    if is_default_branch_worktree(target, str(intent.get("target_branch") or "")):
        flow_worktree, _ = derive_worktree_layout(worktree_toplevel(target), slug)
        return Path(state_file_path(flow_worktree, slug))
    return Path(state_file_path(target, slug))


def graphql_calls_remaining(gh: GhRunner) -> int:
    completed = gh(_GRAPHQL_REMAINING)
    # why: an unreadable quota counts as exhausted, idling every open slot and deferring card moves
    if completed.returncode != 0 or not completed.stdout.strip().isdigit():
        return 0
    return int(completed.stdout.strip())


def _read_live_board_items(
    read_rest: Callable[[], RestBoardResult],
    read_fallback: Callable[[], list[Any] | None],
    report: Callable[[str], None],
) -> list[Any] | None:
    rest = read_rest()
    if rest.items is not None:
        return rest.items
    reason = rest.refusal_reason or "unknown error"
    report(f"watch-slots: REST board read refused ({reason}); using project item-list")
    return read_fallback()


def card_seams(args: argparse.Namespace, state_dir: Path, stage: OrchestratorSeams | None) -> OrchestratorSeams | None:
    if args.cards and not args.card_project:
        raise SystemExit(MISSING_CARD_PROJECT)
    if not args.card_project:
        return stage
    if not args.job_command or stage is None:
        raise SystemExit(MISSING_JOB_COMMAND)
    project, repo = card_project(args), card_repo(args)
    worktree = Path(args.target_worktree).resolve()
    intent_dir = Path(args.intent_dir)
    intent_files = functools.partial(intent_files_in, intent_dir)
    flow_target = FlowTarget(worktree, flow_state_dir(args), functools.partial(launched_state_path, args))
    gh = worktree_runner("gh", worktree)
    if stage.stage_runner is not None:
        stage.stage_runner.set_promotion_state(build_promotion_state_reader(gh, project, repo))
    # why: one budget instance spans the orchestrator's card moves and the post-merge Done moves
    remaining = functools.partial(graphql_calls_remaining, gh)
    budget = stage.budget or GitHubRequestBudget(read_json=lambda key: None, remaining_calls=remaining)
    # why: watch mode invalidates the kept board read through BoardReadSchedule, slot_free, and own changes
    board_listings = BoardListingCache(gh, budget, math.inf)
    mover = GhProjectCardMover(board_listings.invalidating(gh), project[1])
    card_moves = SlotCardMoves(mover=mover, budget=budget, ledger=LaunchLedger(state_dir / "launch-ledger.jsonl"))
    only_cards = frozenset(args.cards) if args.cards else None
    spawn = functools.partial(spawn_with_lease_dir, watch_slots_registry_dir(args))
    report = functools.partial(print, file=sys.stderr)
    read_rest = functools.partial(read_project_board_rest, gh, project)
    read_fallback = functools.partial(project_items_from_gh, gh, project)
    read_board_items = (
        functools.partial(_read_live_board_items, read_rest, read_fallback, report)
        if args.status
        else functools.partial(board_listings.read_board, read_rest, read_fallback, report)
    )
    feed = ProjectCardFeed(
        # why: a status read shows the live board and spends no quota refresh
        gh if args.status else board_listings.run,
        project,
        repo,
        intent_dir,
        intent_files_in,
        only_cards=only_cards,
        report=report,
        read_board_items=read_board_items,
    )
    return dataclasses.replace(
        stage,
        read_intent_cards=feed.read_intent_cards,
        read_open_pr_files=feed.read_open_pr_files,
        read_finished_flows=feed.read_finished_flows,
        slot_free=board_listings.note_slot_free,
        board_changed=board_listings.invalidate,
        card_read_idle_cause=board_listings.quota_skip_cause,
        readiness=HolonLaunchCheck(
            functools.partial(subprocess.run, capture_output=True, text=True, check=False),
            worktree,
            intent_files,
            repo=repo,
        ),
        launcher=CardFlowLauncher(flow_target, intent_files, repo, state_dir, spawn=spawn),
        post_merge=PostMergeRunner(gh, card_moves, StageLog(state_dir / STAGE_LOG_FILE), time.time, state_dir),
        card_mover=mover,
        budget=budget,
        flow_state_dir=flow_state_dir(args),
    )
