from __future__ import annotations

import argparse
import json
import os
import socket

from sandbox_executor import flow_run_log
from sandbox_executor.cli.options import add_target_worktree_option
from sandbox_executor.orchestration import flow_lease, flow_supervision

ORDER = 156
_NO_SUPERVISED_FLOWS_MESSAGE = "no supervised flows."
_DEFAULT_TAIL_LINES = 40


def _positive_tail_count(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError(f"--tail must be a positive integer, got {number}")
    return number


def _alive_text(alive: bool) -> str:
    return "true" if alive else "false"


def _register_shared_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--lease-dir",
        default=str(flow_lease.default_lease_dir()),
        help="Directory of the host-wide flow lease registry.",
    )
    add_target_worktree_option(parser, default=".")


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "flow-runs",
        help="List, tail and stop supervised flow runs from the host-wide lease registry.",
    )
    commands = parser.add_subparsers(dest="flow_runs_command", required=True)
    list_parser = commands.add_parser("list", help="List supervised flows recorded in the lease registry.")
    list_parser.add_argument("--json", action="store_true", help="Print the flows as a JSON array.")
    _register_shared_options(list_parser)
    attach_parser = commands.add_parser("attach", help="Print the tail of a flow's per-slug log.")
    attach_parser.add_argument("slug", help="Slug of the flow to tail.")
    attach_parser.add_argument(
        "--tail", type=_positive_tail_count, default=_DEFAULT_TAIL_LINES, help="Lines to print (default: 40)."
    )
    _register_shared_options(attach_parser)
    stop_parser = commands.add_parser("stop", help="Send SIGTERM to a supervised flow, leaving its lease in place.")
    stop_parser.add_argument("slug", help="Slug of the flow to stop.")
    _register_shared_options(stop_parser)
    # why: only the parent parser carries _run, so run() is the single dispatch point for the subcommands.
    parser.set_defaults(_run=run)


def run(args: argparse.Namespace) -> int:
    handlers = {"list": _run_list, "attach": _run_attach, "stop": _run_stop}
    return handlers[args.flow_runs_command](args)


def _run_list(args: argparse.Namespace) -> int:
    flows = flow_supervision.list_supervised_flows(args.lease_dir, host=socket.gethostname())
    if not flows:
        print(_NO_SUPERVISED_FLOWS_MESSAGE)
        return 0
    if args.json:
        print(json.dumps([flow.to_dict() for flow in flows]))
        return 0
    for flow in flows:
        print(f"{flow.slug}  pid={flow.pid}  runtime={flow.runtime}  host={flow.host}  alive={_alive_text(flow.alive)}")
    return 0


def _slug_log_path(log_directory: str | None, slug: str) -> str | None:
    if log_directory is None:
        return None
    # why: a slug carrying a separator would join into a path outside the log directory, so only flat slugs tail
    if os.sep in slug or (os.altsep is not None and os.altsep in slug):
        return None
    path = os.path.join(log_directory, f"{slug}.log")
    return path if os.path.exists(path) else None


def _slug_is_known(args: argparse.Namespace, log_directory: str | None) -> bool:
    return _slug_log_path(log_directory, args.slug) is not None or flow_supervision.flow_lease_exists(
        args.lease_dir, args.slug
    )


def _print_log_tail(log_path: str | None, tail: int) -> int:
    if log_path is None:
        return 0
    with open(log_path, encoding="utf-8") as handle:
        lines = handle.read().splitlines()
    for line in lines[max(len(lines) - tail, 0) :]:
        print(line)
    return 0


def _run_attach(args: argparse.Namespace) -> int:
    log_directory = flow_run_log.resolve_flow_log_directory(args)
    if not _slug_is_known(args, log_directory):
        print(f"unknown flow slug: {args.slug}")
        return 2
    return _print_log_tail(_slug_log_path(log_directory, args.slug), args.tail)


def _run_stop(args: argparse.Namespace) -> int:
    outcome = flow_supervision.stop_supervised_flow(args.lease_dir, args.slug, host=socket.gethostname())
    print(f"{args.slug}: {outcome.outcome}")
    return flow_supervision.STOP_EXIT_CODES[outcome.outcome]
