from __future__ import annotations

import json
import signal
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli.commands import event_hub as event_hub_cmd
from sandbox_executor.cli.main import build_parser
from sandbox_executor.orchestration.event_hub import EventHubConfig, EventHubDaemon
from sandbox_executor.orchestration.event_hub_client import EventHubClientError


def test_event_hub_cli_discovered_and_parses_subcommands() -> None:
    assert event_hub_cmd.ORDER == 79
    parser = build_parser()

    start_args = parser.parse_args(
        [
            "event-hub",
            "start",
            "--repo",
            "org/repo",
            "--read-socket",
            "/tmp/r.sock",
            "--ctl-socket",
            "/tmp/c.sock",
            "--fallback-interval",
            "15",
            "--webhook-fallback-interval",
            "20",
            "--no-webhook",
            "--no-sweep",
        ]
    )
    assert start_args.command == "event-hub"
    assert start_args.event_hub_action == "start"
    assert start_args.repo == "org/repo"
    assert start_args.no_webhook is True
    assert start_args.no_sweep is True
    assert start_args._run is event_hub_cmd.run

    stop_args = parser.parse_args(["event-hub", "stop", "--ctl-socket", "/tmp/c.sock"])
    assert stop_args.event_hub_action == "stop"

    watch_args = parser.parse_args(["event-hub", "watch", "--repo", "org/repo", "--pr", "12"])
    assert watch_args.event_hub_action == "watch"
    assert watch_args.pr == 12

    unwatch_args = parser.parse_args(["event-hub", "unwatch", "--repo", "org/repo", "--pr", "12"])
    assert unwatch_args.event_hub_action == "unwatch"

    status_args = parser.parse_args(["event-hub", "status", "--read-socket", "/tmp/r.sock", "--json"])
    assert status_args.event_hub_action == "status"
    assert status_args.json is True


def test_event_hub_cli_dispatch_and_error_handling(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[tuple[str, tuple[Any, ...]]] = []

    class _FakeClient:
        def __init__(self, read_socket: str = "", ctl_socket: str = "") -> None:
            del read_socket, ctl_socket

        def watch(self, repo: str, pr: int) -> dict[str, Any]:
            calls.append(("watch", (repo, pr)))
            return {"watching": True, "repo": repo, "pr": pr}

        def unwatch(self, repo: str, pr: int) -> dict[str, Any]:
            calls.append(("unwatch", (repo, pr)))
            return {"unwatched": True, "repo": repo, "pr": pr}

        def shutdown(self) -> dict[str, Any]:
            calls.append(("shutdown", ()))
            return {"shutting_down": True}

        def get_health(self) -> dict[str, Any]:
            calls.append(("status", ()))
            return {"ok": True, "watched_prs": [], "buffered_events": 2, "webhook": {"mode": "push"}}

    monkeypatch.setattr(event_hub_cmd, "EventHubClient", _FakeClient)
    parser = build_parser()

    assert event_hub_cmd.run(parser.parse_args(["event-hub", "watch", "--repo", "org/repo", "--pr", "9"])) == 0
    assert event_hub_cmd.run(parser.parse_args(["event-hub", "unwatch", "--repo", "org/repo", "--pr", "9"])) == 0
    assert event_hub_cmd.run(parser.parse_args(["event-hub", "stop"])) == 0
    capsys.readouterr()

    assert event_hub_cmd.run(parser.parse_args(["event-hub", "status", "--json"])) == 0
    out_json = json.loads(capsys.readouterr().out)
    assert out_json["ok"] is True

    assert event_hub_cmd.run(parser.parse_args(["event-hub", "status"])) == 0
    assert "webhook_mode=push" in capsys.readouterr().out
    assert [c[0] for c in calls] == ["watch", "unwatch", "shutdown", "status", "status"]

    class _FailingClient:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def get_health(self) -> dict[str, Any]:
            raise EventHubClientError("socket unreachable")

    monkeypatch.setattr(event_hub_cmd, "EventHubClient", _FailingClient)
    assert event_hub_cmd.run(parser.parse_args(["event-hub", "status"])) == 1
    assert "socket unreachable" in capsys.readouterr().err


@pytest.fixture
def sock_dir() -> Iterator[Path]:
    base = tempfile.gettempdir()
    if len(base) > 70 and Path("/tmp").is_dir():
        base = "/tmp"
    with tempfile.TemporaryDirectory(dir=base, prefix="eh") as short_dir:
        yield Path(short_dir)


def test_event_hub_cli_start_and_stop_hermetic(sock_dir: Path) -> None:
    read_sock, ctl_sock = sock_dir / "r.sock", sock_dir / "c.sock"
    parser = build_parser()
    start_args = parser.parse_args(
        [
            "event-hub",
            "start",
            "--repo",
            "org/repo",
            "--read-socket",
            str(read_sock),
            "--ctl-socket",
            str(ctl_sock),
            "--no-webhook",
            "--no-sweep",
        ]
    )
    results: list[int] = []

    def _run_daemon() -> None:
        results.append(event_hub_cmd.run(start_args))

    thread = threading.Thread(target=_run_daemon, daemon=True)
    thread.start()
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and not ctl_sock.exists():
        time.sleep(0.02)
    assert ctl_sock.exists()

    assert event_hub_cmd.run(parser.parse_args(["event-hub", "stop", "--ctl-socket", str(ctl_sock)])) == 0
    thread.join(timeout=3.0)
    assert results == [0]
    assert not read_sock.exists()
    assert not ctl_sock.exists()


def test_event_hub_daemon_config_defaults() -> None:
    cfg = EventHubConfig(repo="org/repo")
    daemon = EventHubDaemon(cfg)
    assert daemon.store.latest_seq() == 0


def test_event_hub_signal_handler_uses_request_stop(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    events: list[str] = []
    handlers: dict[int, Any] = {}

    class _FakeDaemon:
        def __init__(self, _cfg: EventHubConfig) -> None:
            pass

        def start(self) -> None:
            events.append("start")

        def wait_until_stopped(self) -> None:
            events.append("wait")
            handlers[signal.SIGTERM](signal.SIGTERM, None)

        def request_stop(self) -> None:
            events.append("request_stop")

        def stop(self) -> None:
            events.append("stop")

    monkeypatch.setattr(event_hub_cmd, "EventHubDaemon", _FakeDaemon)
    monkeypatch.setattr(signal, "getsignal", lambda _sig: signal.SIG_DFL)
    monkeypatch.setattr(signal, "signal", lambda sig, fn: handlers.__setitem__(sig, fn))

    parser = build_parser()
    args = parser.parse_args(
        [
            "event-hub",
            "start",
            "--repo",
            "org/repo",
            "--read-socket",
            str(tmp_path / "r.sock"),
            "--ctl-socket",
            str(tmp_path / "c.sock"),
        ]
    )
    assert event_hub_cmd.run(args) == 0
    assert events == ["start", "wait", "request_stop", "stop"]
