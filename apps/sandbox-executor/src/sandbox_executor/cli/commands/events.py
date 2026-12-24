from __future__ import annotations

import argparse
import json
import sys

from sandbox_executor.orchestration.event_hub_client import (
    HEALTH,
    EventHubClient,
    EventHubClientError,
)

ORDER = 80


def _add_common_read_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--socket",
        default=None,
        help="Read-only Event Hub Unix socket path (default: $HOLON_EVENT_HUB_SOCKET, else ~/.holon/event-hub.sock).",
    )
    parser.add_argument("--json", action="store_true", help="Print output as JSON.")


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser("events", help="Query cached GitHub state and event streams from the Event Hub.")
    sub = parser.add_subparsers(dest="events_action", required=True)

    pr_p = sub.add_parser("pr", help="Get cached PR snapshot.")
    pr_p.add_argument("number", type=int, help="Pull request number.")
    pr_p.add_argument("--repo", default=None, help="Optional owner/repo filter.")
    _add_common_read_options(pr_p)

    wait_p = sub.add_parser("wait", help="Wait for a PR event or condition.")
    wait_p.add_argument("number", type=int, help="Pull request number.")
    wait_p.add_argument("--until", default="ci-settled", help="Wait condition (default: ci-settled).")
    wait_p.add_argument("--timeout", type=float, default=600.0, help="Wait timeout in seconds.")
    wait_p.add_argument("--since", type=int, default=None, help="Optional starting sequence number.")
    wait_p.add_argument("--repo", default=None, help="Optional owner/repo filter.")
    _add_common_read_options(wait_p)

    stream_p = sub.add_parser("stream", help="Stream live events for a pull request.")
    stream_p.add_argument("number", type=int, help="Pull request number.")
    stream_p.add_argument("--since", type=int, default=0, help="Starting sequence number.")
    stream_p.add_argument("--max-events", type=int, default=None, help="Optional maximum number of events to read.")
    stream_p.add_argument("--repo", default=None, help="Optional owner/repo filter.")
    _add_common_read_options(stream_p)

    open_p = sub.add_parser("open-prs", help="List cached open pull requests and files.")
    open_p.add_argument("--repo", default=None, help="Optional owner/repo filter.")
    _add_common_read_options(open_p)

    health_p = sub.add_parser("health", help="Show Event Hub health summary.")
    _add_common_read_options(health_p)

    parser.set_defaults(_run=run)


def _print_stream(args: argparse.Namespace, client: EventHubClient) -> None:
    for event in client.stream_events(
        pr_number=args.number, since=args.since, repo=args.repo, max_events=args.max_events
    ):
        if args.json:
            print(json.dumps(event))
        else:
            print(f"{event.get('seq')} {event.get('event_type')} {event.get('repo')} pr={event.get('pr_number')}")


def _run_action(args: argparse.Namespace, client: EventHubClient) -> int:
    action = args.events_action
    if action == "stream":
        _print_stream(args, client)
        return 0
    if action == "pr":
        payload = client.read_prs(args.number, repo=args.repo)
        pr_state = payload.get("pr", {}).get("state", "unknown") if isinstance(payload.get("pr"), dict) else "unknown"
        summary = f"pr={args.number} repo={payload.get('repo')} state={pr_state}"
    elif action == "wait":
        payload = client.wait_pr(args.number, until=args.until, timeout=args.timeout, since=args.since, repo=args.repo)
        summary = (
            f"matched={payload.get('matched')} condition={payload.get('condition')} last_seq={payload.get('last_seq')}"
        )
    elif action == "open-prs":
        payload = client.read_prs(repo=args.repo)
        raw_prs = payload.get("prs")
        prs = raw_prs if isinstance(raw_prs, list) else []
        summary = f"repo={payload.get('repo')} open_prs={len(prs)}"
    elif action == "health":
        payload = client.call(HEALTH)
        summary = (
            f"ok={payload.get('ok')} cached_prs={payload.get('cached_prs', 0)} "
            f"latest_seq={payload.get('latest_seq', 0)}"
        )
    else:
        print(f"Error: unknown action {action}", file=sys.stderr)
        return 2
    print(json.dumps(payload, indent=2) if args.json else summary)
    return 1 if action == "wait" and not payload.get("matched") else 0


def run(args: argparse.Namespace) -> int:
    client = EventHubClient(read_socket=args.socket)
    try:
        return _run_action(args, client)
    except EventHubClientError as exc:
        print(f"Error: {exc.message}", file=sys.stderr)
        return 1
