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
_STOP_EXIT_CODES = {
    flow_supervision.STOP_OUTCOME_SIGNALLED: 0,
    flow_supervision.STOP_OUTCOME_NOT_RUNNING: 1,
    flow_supervision.STOP_OUTCOME_OTHER_HOST: 1,
    flow_supervision.STOP_OUTCOME_UNKNOWN: 2,
}


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError(f"--tail must be a positive integer, got {number}")
    return number


def _flow_line(flow: flow_supervision.SupervisedFlow) -> str:
    return f"{flow.slug}  pid={flow.pid}  runtime={flow.runtime}  host={flow.host}  alive={str(flow.alive).lower()}"


def _log_path(directory: str, slug: str) -> str:
    return os.path.join(directory, f"{slug}.log")


def _slug_is_leased(args: argparse.Namespace) -> bool:
    flows = flow_supervision.list_supervised_flows(args.lease_dir, host=socket.gethostname())
    return any(flow.slug == args.slug for flow in flows)


def _known_flow(args: argparse.Namespace, log_directory: str | None) -> bool:
    # why: an unresolvable log directory only rules out log evidence, so a leased slug is still a known flow
    if log_directory is None:
        return _slug_is_leased(args)
    return os.path.exists(_log_path(log_directory, args.slug)) or _slug_is_leased(args)


def _print_log_tail(args: argparse.Namespace, log_directory: str) -> int:
    log_path = _log_path(log_directory, args.slug)
    if os.path.exists(log_path):
        with open(log_path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
        for line in lines[max(len(lines) - args.tail, 0) :]:
            print(line)
    return 0


def _run_list(args: argparse.Namespace) -> int:
    flows = flow_supervision.list_supervised_flows(args.lease_dir, host=socket.gethostname())
    if args.json:
        print(json.dumps([flow.to_dict() for flow in flows]))
        return 0
    if not flows:
        print(_NO_SUPERVISED_FLOWS_MESSAGE)
        return 0
    for flow in flows:
        print(_flow_line(flow))
    return 0


def _run_attach(args: argparse.Namespace) -> int:
    log_directory = flow_run_log.resolve_flow_log_directory(args)
    if not _known_flow(args, log_directory):
        print(f"unknown flow slug: {args.slug}")
        return 2
    if log_directory is None:
        return 0
    return _print_log_tail(args, log_directory)


def _run_stop(args: argparse.Namespace) -> int:
    outcome = flow_supervision.stop_supervised_flow(args.lease_dir, args.slug, host=socket.gethostname())
    print(f"{args.slug}: {outcome.outcome}")
    return _STOP_EXIT_CODES[outcome.outcome]


def _add_shared_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--lease-dir",
        dest="lease_dir",
        default=flow_lease.default_lease_dir(),
        help="Flow lease registry directory (default: ~/.holon/flow-leases).",
    )
    add_target_worktree_option(parser, default=".")


def run(args: argparse.Namespace) -> int:
    if args.flow_runs_action == "list":
        return _run_list(args)
    if args.flow_runs_action == "attach":
        return _run_attach(args)
    return _run_stop(args)


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "flow-runs",
        help="List, tail and stop supervised flows from the host-wide flow lease registry.",
    )
    parser.set_defaults(_run=run)
    actions = parser.add_subparsers(dest="flow_runs_action", required=True)
    list_parser = actions.add_parser("list", help="List supervised flows.")
    list_parser.add_argument("--json", action="store_true", help="Print the flow list as a JSON array.")
    _add_shared_arguments(list_parser)
    attach_parser = actions.add_parser("attach", help="Print the tail of a flow's per-slug log.")
    attach_parser.add_argument("slug", help="Flow slug whose log to tail.")
    attach_parser.add_argument(
        "--tail",
        type=_positive_int,
        default=40,
        help="Number of log lines to print (default: 40).",
    )
    _add_shared_arguments(attach_parser)
    stop_parser = actions.add_parser("stop", help="Ask a live flow on this host to stop with SIGTERM.")
    stop_parser.add_argument("slug", help="Flow slug to stop.")
    _add_shared_arguments(stop_parser)
