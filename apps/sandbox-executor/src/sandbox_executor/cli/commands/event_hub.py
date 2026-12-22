from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from typing import Any

from sandbox_executor.orchestration.event_hub import EventHubConfig, EventHubDaemon
from sandbox_executor.orchestration.event_hub_client import (
    DEFAULT_CTL_SOCKET,
    DEFAULT_READ_SOCKET,
    EventHubClient,
    EventHubClientError,
    HEALTH,
    SHUTDOWN,
    UNWATCH,
    WATCH,
)

ORDER = 79


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser("event-hub", help="Manage the host-side read-only Event Hub daemon.")
    sub = parser.add_subparsers(dest="event_hub_action", required=True)

    start_p = sub.add_parser("start", help="Start the Event Hub daemon.")
    start_p.add_argument("--repo", required=True, help="GitHub repository in owner/repo format.")
    start_p.add_argument("--read-socket", default=DEFAULT_READ_SOCKET, help="Read-only Unix socket path.")
    start_p.add_argument("--ctl-socket", default=DEFAULT_CTL_SOCKET, help="Control Unix socket path.")
    start_p.add_argument("--fallback-interval", type=float, default=60.0, help="PR stream fallback poll interval.")
    start_p.add_argument(
        "--webhook-fallback-interval", type=float, default=60.0, help="Webhook fallback poll interval."
    )
    start_p.add_argument("--no-webhook", action="store_true", help="Disable gh webhook forward ingress.")
    start_p.add_argument("--no-sweep", action="store_true", help="Skip sweeping stale PR subscriptions on start.")

    stop_p = sub.add_parser("stop", help="Stop the running Event Hub daemon.")
    stop_p.add_argument("--ctl-socket", default=DEFAULT_CTL_SOCKET, help="Control Unix socket path.")

    watch_p = sub.add_parser("watch", help="Watch a pull request in the Event Hub.")
    watch_p.add_argument("--repo", required=True, help="GitHub repository in owner/repo format.")
    watch_p.add_argument("--pr", type=int, required=True, help="Pull request number.")
    watch_p.add_argument("--ctl-socket", default=DEFAULT_CTL_SOCKET, help="Control Unix socket path.")

    unwatch_p = sub.add_parser("unwatch", help="Stop watching a pull request in the Event Hub.")
    unwatch_p.add_argument("--repo", required=True, help="GitHub repository in owner/repo format.")
    unwatch_p.add_argument("--pr", type=int, required=True, help="Pull request number.")
    unwatch_p.add_argument("--ctl-socket", default=DEFAULT_CTL_SOCKET, help="Control Unix socket path.")

    status_p = sub.add_parser("status", help="Show Event Hub daemon health and status.")
    status_p.add_argument("--read-socket", default=DEFAULT_READ_SOCKET, help="Read-only Unix socket path.")
    status_p.add_argument("--json", action="store_true", help="Print raw JSON status.")

    parser.set_defaults(_run=run)


def _run_start(args: argparse.Namespace) -> int:
    config = EventHubConfig(
        repo=args.repo,
        read_socket=args.read_socket,
        ctl_socket=args.ctl_socket,
        fallback_interval=args.fallback_interval,
        webhook_fallback_interval=args.webhook_fallback_interval,
        enable_webhook=not args.no_webhook,
        sweep_stale_subscriptions=not args.no_sweep,
    )
    daemon = EventHubDaemon(config)
    previous: dict[int, Any] = {}

    in_main = threading.current_thread() is threading.main_thread()
    if in_main:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.getsignal(sig)
            signal.signal(sig, lambda _signum, _frame: daemon.stop_event.set())
    try:
        daemon.start()
        daemon.stop_event.wait()
    finally:
        daemon.stop()
        if in_main:
            for sig, prev in previous.items():
                signal.signal(sig, prev)
    return 0


def _print_status(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2))
        return
    raw_webhook = payload.get("webhook")
    webhook = raw_webhook if isinstance(raw_webhook, dict) else {}
    raw_watched = payload.get("watched_prs")
    watched = raw_watched if isinstance(raw_watched, list) else []
    print(
        f"ok={payload.get('ok')} watched_prs={len(watched)} "
        f"buffered_events={payload.get('buffered_events', 0)} webhook_mode={webhook.get('mode', 'unknown')}"
    )


def _run_client_action(args: argparse.Namespace) -> int:
    action = args.event_hub_action
    if action == "stop":
        print(json.dumps(EventHubClient(ctl_socket=args.ctl_socket).call(SHUTDOWN)))
        return 0
    if action == "watch":
        print(json.dumps(EventHubClient(ctl_socket=args.ctl_socket).call(WATCH, repo=args.repo, pr=args.pr)))
        return 0
    if action == "unwatch":
        print(json.dumps(EventHubClient(ctl_socket=args.ctl_socket).call(UNWATCH, repo=args.repo, pr=args.pr)))
        return 0
    if action == "status":
        _print_status(EventHubClient(read_socket=args.read_socket).call(HEALTH), args.json)
        return 0
    print(f"Error: unknown action {action}", file=sys.stderr)
    return 2


def run(args: argparse.Namespace) -> int:
    if args.event_hub_action == "start":
        return _run_start(args)
    try:
        return _run_client_action(args)
    except EventHubClientError as exc:
        print(f"Error: {exc.message}", file=sys.stderr)
        return 1
