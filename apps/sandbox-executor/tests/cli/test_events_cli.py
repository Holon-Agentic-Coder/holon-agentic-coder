from __future__ import annotations

import json
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from sandbox_executor.cli.commands import events as events_cmd
from sandbox_executor.cli.main import build_parser
from sandbox_executor.orchestration.event_hub import EventHubConfig, EventHubDaemon
from sandbox_executor.orchestration.event_hub_store import EventInput, PrSnapshot


def test_events_cli_discovered_and_parses_subcommands() -> None:
    assert events_cmd.ORDER == 80
    parser = build_parser()

    pr_args = parser.parse_args(["events", "pr", "42", "--repo", "org/repo", "--socket", "/tmp/r.sock", "--json"])
    assert pr_args.command == "events"
    assert pr_args.events_action == "pr"
    assert pr_args.number == 42
    assert pr_args._run is events_cmd.run

    wait_args = parser.parse_args(
        ["events", "wait", "42", "--until", "review-updated", "--timeout", "10", "--since", "2", "--json"]
    )
    assert wait_args.events_action == "wait"
    assert wait_args.until == "review-updated"
    assert wait_args.timeout == 10.0
    assert wait_args.since == 2

    stream_args = parser.parse_args(["events", "stream", "42", "--since", "1", "--max-events", "3", "--json"])
    assert stream_args.events_action == "stream"
    assert stream_args.since == 1
    assert stream_args.max_events == 3

    open_args = parser.parse_args(["events", "open-prs", "--repo", "org/repo", "--json"])
    assert open_args.events_action == "open-prs"

    health_args = parser.parse_args(["events", "health", "--socket", "/tmp/r.sock"])
    assert health_args.events_action == "health"


@pytest.fixture
def sock_dir() -> Iterator[Path]:
    base = tempfile.gettempdir()
    if len(base) > 70 and Path("/tmp").is_dir():
        base = "/tmp"
    with tempfile.TemporaryDirectory(dir=base, prefix="eh") as short_dir:
        yield Path(short_dir)


def test_events_cli_subcommands_against_hermetic_daemon(sock_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    read_sock, ctl_sock = sock_dir / "r.sock", sock_dir / "c.sock"
    cfg = EventHubConfig(
        repo="org/repo",
        read_socket=str(read_sock),
        ctl_socket=str(ctl_sock),
        enable_webhook=False,
        sweep_stale_subscriptions=False,
    )
    daemon = EventHubDaemon(cfg)
    daemon.start()
    parser = build_parser()
    try:
        daemon.store.update_pr_snapshot(
            PrSnapshot(
                repo="org/repo",
                pr_number=42,
                pr={"number": 42, "state": "open"},
                checks=[{"name": "ci", "status": "completed", "conclusion": "success"}],
            )
        )
        daemon.store.update_open_prs("org/repo", [{"number": 42}], files_by_pr={42: [{"filename": "a.py"}]})
        daemon.store.append_event(
            EventInput(source="pr_stream", event_type="review.submitted", repo="org/repo", pr_number=42)
        )

        assert (
            events_cmd.run(
                parser.parse_args(["events", "pr", "42", "--repo", "org/repo", "--socket", str(read_sock), "--json"])
            )
            == 0
        )
        pr_out = json.loads(capsys.readouterr().out)
        assert pr_out["pr_number"] == 42

        assert (
            events_cmd.run(
                parser.parse_args(
                    [
                        "events",
                        "wait",
                        "42",
                        "--until",
                        "ci-settled",
                        "--timeout",
                        "1",
                        "--socket",
                        str(read_sock),
                        "--json",
                    ]
                )
            )
            == 0
        )
        wait_out = json.loads(capsys.readouterr().out)
        assert wait_out["matched"] is True

        assert (
            events_cmd.run(
                parser.parse_args(
                    ["events", "wait", "42", "--until", "head-changed", "--timeout", "0.05", "--socket", str(read_sock)]
                )
            )
            == 1
        )
        capsys.readouterr()

        stream_argv = [
            "events",
            "stream",
            "42",
            "--since",
            "0",
            "--max-events",
            "1",
            "--socket",
            str(read_sock),
            "--json",
        ]
        assert events_cmd.run(parser.parse_args(stream_argv)) == 0
        stream_line = json.loads(capsys.readouterr().out.strip())
        assert stream_line["pr_number"] == 42

        assert (
            events_cmd.run(
                parser.parse_args(["events", "open-prs", "--repo", "org/repo", "--socket", str(read_sock), "--json"])
            )
            == 0
        )
        open_out = json.loads(capsys.readouterr().out)
        assert len(open_out["prs"]) == 1

        assert events_cmd.run(parser.parse_args(["events", "health", "--socket", str(read_sock), "--json"])) == 0
        health_out = json.loads(capsys.readouterr().out)
        assert health_out["ok"] is True
    finally:
        daemon.stop()


def test_events_cli_returns_nonzero_on_connection_error(sock_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    parser = build_parser()
    missing_sock = str(sock_dir / "missing.sock")
    code = events_cmd.run(parser.parse_args(["events", "health", "--socket", missing_sock]))
    assert code == 1
    assert "Error:" in capsys.readouterr().err
