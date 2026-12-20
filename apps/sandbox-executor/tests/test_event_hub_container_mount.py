from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import sandbox_executor.launcher.container_env as container_env
import sandbox_executor.launcher.mounts as mounts
import sandbox_executor.launcher.role_session_mounts as role_mounts
from sandbox_executor.cli.commands import events as events_cmd
from sandbox_executor.cli.main import build_parser
from sandbox_executor.orchestration.event_hub import EventHubConfig, EventHubDaemon
from sandbox_executor.orchestration.event_hub_client import EventHubClient, _UnixHTTPConnection
from sandbox_executor.orchestration.event_hub_store import EventInput, PrSnapshot


@pytest.fixture
def sock_dir() -> Iterator[Path]:
    base = tempfile.gettempdir()
    if len(base) > 70 and Path("/tmp").is_dir():
        base = "/tmp"
    with tempfile.TemporaryDirectory(dir=base, prefix="eh") as short_dir:
        yield Path(short_dir)


def _bind_unix_socket(path: Path) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(path))
    sock.listen(1)
    return sock


def _raw_unix_request(
    socket_path: Path, method: str, path: str, body: dict[str, Any] | None = None
) -> tuple[int, bytes]:
    conn = _UnixHTTPConnection(str(socket_path), timeout=5.0)
    try:
        headers: dict[str, str] = {}
        payload: bytes | None = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(payload))
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def _start_hermetic_daemon(sock_dir: Path) -> tuple[EventHubDaemon, Path, Path]:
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
    daemon.store.update_pr_snapshot(
        PrSnapshot(
            repo="org/repo",
            pr_number=42,
            pr={"number": 42, "state": "open"},
            checks=[{"name": "ci", "status": "completed", "conclusion": "success"}],
        )
    )
    daemon.store.update_open_prs("org/repo", [{"number": 42}], files_by_pr={42: [{"filename": "a.py"}]})
    daemon.store.update_board_snapshot("org/repo", {"items": [{"number": 42}]})
    daemon.store.append_event(
        EventInput(source="pr_stream", event_type="review.submitted", repo="org/repo", pr_number=42)
    )
    return daemon, read_sock, ctl_sock


def test_event_hub_socket_mounts_binds_existing_socket_and_file_read_only(
    sock_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unix_path = sock_dir / "hub.sock"
    listener = _bind_unix_socket(unix_path)
    try:
        monkeypatch.setenv(mounts.ENV_EVENT_HUB_SOCKET, str(unix_path))
        assert mounts.event_hub_socket_mounts() == [
            "-v",
            f"{unix_path}:{mounts.CONTAINER_EVENT_HUB_SOCKET}:ro",
        ]
    finally:
        listener.close()

    regular_path = sock_dir / "hub.file"
    regular_path.write_text("", encoding="utf-8")
    monkeypatch.setenv(mounts.ENV_EVENT_HUB_SOCKET, str(regular_path))
    assert mounts.event_hub_socket_mounts() == [
        "-v",
        f"{regular_path}:{mounts.CONTAINER_EVENT_HUB_SOCKET}:ro",
    ]


def test_event_hub_socket_mounts_uses_default_home_socket(sock_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(mounts.ENV_EVENT_HUB_SOCKET, raising=False)
    monkeypatch.setenv("HOME", str(sock_dir))
    holon_dir = sock_dir / ".holon"
    holon_dir.mkdir()
    default_sock = holon_dir / "event-hub.sock"
    listener = _bind_unix_socket(default_sock)
    try:
        assert mounts.event_hub_socket_mounts() == [
            "-v",
            f"{default_sock}:{mounts.CONTAINER_EVENT_HUB_SOCKET}:ro",
        ]
    finally:
        listener.close()


def test_event_hub_socket_mounts_omits_missing_path_and_directory(
    sock_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing_path = sock_dir / "does-not-exist.sock"
    monkeypatch.setenv(mounts.ENV_EVENT_HUB_SOCKET, str(missing_path))
    assert mounts.event_hub_socket_mounts() == []
    assert not missing_path.exists()

    directory_path = sock_dir / "dir.sock"
    directory_path.mkdir()
    monkeypatch.setenv(mounts.ENV_EVENT_HUB_SOCKET, str(directory_path))
    assert mounts.event_hub_socket_mounts() == []


@pytest.mark.parametrize("role", ["intent-creator", "planner", "executor", "review-loop"])
def test_role_session_mounts_includes_event_hub_for_every_role(
    role: str, sock_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sock_path = sock_dir / "hub.sock"
    listener = _bind_unix_socket(sock_path)
    monkeypatch.setenv(mounts.ENV_EVENT_HUB_SOCKET, str(sock_path))
    monkeypatch.setattr(mounts, "get_agent_session_mounts", lambda _agent_id: ["-v", "/session:/session:ro"])
    try:
        result = role_mounts.role_session_mounts(role, "antigravity-agent")
    finally:
        listener.close()
    expected_hub_mount = ["-v", f"{sock_path}:{mounts.CONTAINER_EVENT_HUB_SOCKET}:ro"]
    if role == "intent-creator":
        assert result == expected_hub_mount
    else:
        assert result == ["-v", "/session:/session:ro", *expected_hub_mount]


def test_forwarded_env_exports_container_event_hub_socket_and_never_gh_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GH_TOKEN", "ghp_should_never_forward")
    monkeypatch.setenv(mounts.ENV_EVENT_HUB_SOCKET, "/tmp/host-only-event-hub.sock")
    monkeypatch.setattr(mounts, "find_github_token", lambda: None)

    env = container_env.forwarded_env("executor", "antigravity-agent", pin_workspace=False)

    assert env[mounts.ENV_EVENT_HUB_SOCKET] == mounts.CONTAINER_EVENT_HUB_SOCKET
    assert "GH_TOKEN" not in env


def test_events_cli_resolves_socket_from_env_flag_and_default(
    sock_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    daemon, read_sock, _ctl_sock = _start_hermetic_daemon(sock_dir)
    parser = build_parser()
    try:
        monkeypatch.setenv(mounts.ENV_EVENT_HUB_SOCKET, str(read_sock))
        assert events_cmd.run(parser.parse_args(["events", "health", "--json"])) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True

        monkeypatch.setenv(mounts.ENV_EVENT_HUB_SOCKET, str(sock_dir / "wrong.sock"))
        assert events_cmd.run(parser.parse_args(["events", "health", "--socket", str(read_sock), "--json"])) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True

        monkeypatch.setenv(mounts.ENV_EVENT_HUB_SOCKET, "   ")
        captured: list[str] = []

        class _RecordingClient:
            def __init__(self, read_socket: str) -> None:
                captured.append(read_socket)

            def get_health(self) -> dict[str, Any]:
                return {"ok": True, "cached_prs": 0, "latest_seq": 0}

        monkeypatch.setattr(events_cmd, "EventHubClient", _RecordingClient)
        assert events_cmd.run(parser.parse_args(["events", "health", "--json"])) == 0
        capsys.readouterr()
        assert captured == [events_cmd.DEFAULT_READ_SOCKET]
    finally:
        daemon.stop()


def test_child_process_events_cli_uses_forwarded_event_hub_socket_env(
    sock_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon, read_sock, _ctl_sock = _start_hermetic_daemon(sock_dir)
    monkeypatch.setenv("GH_TOKEN", "ghp_host_secret_not_for_container")
    monkeypatch.setenv(mounts.ENV_EVENT_HUB_SOCKET, "/tmp/host-path-overridden.sock")
    monkeypatch.setattr(mounts, "find_github_token", lambda: None)
    try:
        forwarded = container_env.forwarded_env("executor", "antigravity-agent", pin_workspace=False)
        assert forwarded[mounts.ENV_EVENT_HUB_SOCKET] == mounts.CONTAINER_EVENT_HUB_SOCKET
        assert "GH_TOKEN" not in forwarded

        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        child_env = {
            **forwarded,
            mounts.ENV_EVENT_HUB_SOCKET: str(read_sock),
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": src_dir,
        }

        proc = subprocess.run(
            [sys.executable, "-m", "sandbox_executor.cli.main", "events", "health", "--json"],
            env=child_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout)["ok"] is True
        assert "GH_TOKEN" not in child_env
    finally:
        daemon.stop()


def test_read_only_socket_grants_reads_and_rejects_control_routes(sock_dir: Path) -> None:
    daemon, read_sock, ctl_sock = _start_hermetic_daemon(sock_dir)
    try:
        for route in (
            "/pr/42?repo=org/repo",
            "/open-prs?repo=org/repo",
            "/board?repo=org/repo",
            "/health",
            "/events/wait?pr=42&repo=org/repo&until=ci-settled&timeout=1",
        ):
            status, _body = _raw_unix_request(read_sock, "GET", route)
            assert status == 200, route

        client = EventHubClient(read_socket=str(read_sock), ctl_socket=str(ctl_sock))
        streamed = list(client.stream_events(pr_number=42, since=0, repo="org/repo", max_events=1))
        assert len(streamed) == 1
        assert streamed[0]["pr_number"] == 42

        for control_route in ("/watch", "/unwatch", "/refresh", "/shutdown"):
            get_status, _ = _raw_unix_request(read_sock, "GET", control_route)
            assert get_status == 403, control_route
            post_status, _ = _raw_unix_request(read_sock, "POST", control_route, {"repo": "org/repo", "pr": 42})
            assert post_status == 405, control_route
    finally:
        daemon.stop()


def test_control_socket_accepts_control_posts_and_rejects_get(sock_dir: Path) -> None:
    daemon, _read_sock, ctl_sock = _start_hermetic_daemon(sock_dir)
    try:
        get_status, _ = _raw_unix_request(ctl_sock, "GET", "/health")
        assert get_status == 405

        watch_status, _ = _raw_unix_request(ctl_sock, "POST", "/watch", {"repo": "org/repo", "pr": 42})
        assert watch_status == 200

        refresh_status, _ = _raw_unix_request(ctl_sock, "POST", "/refresh", {"repo": "org/repo", "pr": 42})
        assert refresh_status == 200

        unwatch_status, _ = _raw_unix_request(ctl_sock, "POST", "/unwatch", {"repo": "org/repo", "pr": 42})
        assert unwatch_status == 200

        shutdown_status, _ = _raw_unix_request(ctl_sock, "POST", "/shutdown", {})
        assert shutdown_status == 200
    finally:
        daemon.stop()
