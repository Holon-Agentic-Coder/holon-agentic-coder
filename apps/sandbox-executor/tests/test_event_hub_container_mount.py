from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from sandbox_executor.cli.commands import events as events_cmd
from sandbox_executor.cli.main import build_parser
from sandbox_executor.launcher import container_env, mounts, role_session_mounts
from sandbox_executor.orchestration.event_hub import EventHubConfig, EventHubDaemon
from sandbox_executor.orchestration.event_hub_client import _UnixHTTPConnection
from sandbox_executor.orchestration.event_hub_store import EventInput, PrSnapshot


@pytest.fixture
def sock_dir() -> Iterator[Path]:
    base = tempfile.gettempdir()
    if len(base) > 70 and Path("/tmp").is_dir():
        base = "/tmp"
    with tempfile.TemporaryDirectory(dir=base, prefix="eh") as short_dir:
        yield Path(short_dir)


def _bind_unix_socket(path: Path) -> socket.socket:
    path.parent.mkdir(parents=True, exist_ok=True)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(path))
    sock.listen(1)
    return sock


def _http_status(socket_path: Path, method: str, path: str, body: dict | None = None) -> int:
    conn = _UnixHTTPConnection(str(socket_path), timeout=5.0)
    try:
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        resp.read()
        return resp.status
    finally:
        conn.close()


def _seed_daemon(daemon: EventHubDaemon) -> None:
    daemon.store.update_pr_snapshot(
        PrSnapshot(
            repo="org/repo",
            pr_number=42,
            pr={"number": 42, "state": "open"},
            checks=[{"name": "ci", "status": "completed", "conclusion": "success"}],
        )
    )
    daemon.store.update_open_prs("org/repo", [{"number": 42}], files_by_pr={42: [{"filename": "a.py"}]})
    daemon.store.update_board_snapshot("org/repo", {"items": [{"id": "B1"}]})
    daemon.store.append_event(
        EventInput(source="pr_stream", event_type="review.submitted", repo="org/repo", pr_number=42)
    )


def test_event_hub_socket_mounts_default_and_custom_paths(sock_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(sock_dir))
    monkeypatch.delenv(mounts.ENV_EVENT_HUB_SOCKET, raising=False)

    default_sock_path = sock_dir / ".holon" / "event-hub.sock"
    default_sock = _bind_unix_socket(default_sock_path)
    try:
        assert mounts.event_hub_socket_mounts() == [
            "-v",
            f"{default_sock_path}:{mounts.CONTAINER_EVENT_HUB_SOCKET}:ro",
        ]
    finally:
        default_sock.close()

    custom_sock_path = sock_dir / "custom.sock"
    custom_sock = _bind_unix_socket(custom_sock_path)
    try:
        monkeypatch.setenv(mounts.ENV_EVENT_HUB_SOCKET, str(custom_sock_path))
        assert mounts.event_hub_socket_mounts() == [
            "-v",
            f"{custom_sock_path}:{mounts.CONTAINER_EVENT_HUB_SOCKET}:ro",
        ]
    finally:
        custom_sock.close()


def test_event_hub_socket_mounts_skips_missing_and_directory_without_creating_paths(
    sock_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing_path = sock_dir / "absent" / "event-hub.sock"
    monkeypatch.setenv(mounts.ENV_EVENT_HUB_SOCKET, str(missing_path))
    assert mounts.event_hub_socket_mounts() == []
    assert not missing_path.exists()
    assert not missing_path.parent.exists()

    dir_path = sock_dir / "as_dir"
    dir_path.mkdir()
    monkeypatch.setenv(mounts.ENV_EVENT_HUB_SOCKET, str(dir_path))
    assert mounts.event_hub_socket_mounts() == []


def test_role_session_mounts_includes_read_only_event_hub_socket_only(
    sock_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read_sock_path = sock_dir / "event-hub.sock"
    ctl_sock_path = sock_dir / "event-hub-ctl.sock"
    read_sock = _bind_unix_socket(read_sock_path)
    ctl_sock = _bind_unix_socket(ctl_sock_path)
    monkeypatch.setenv(mounts.ENV_EVENT_HUB_SOCKET, str(read_sock_path))
    monkeypatch.setattr(mounts, "get_agent_session_mounts", lambda _agent_id: ["-v", "/host/session:/ctr/session:ro"])
    try:
        expected_mount = f"{read_sock_path}:{mounts.CONTAINER_EVENT_HUB_SOCKET}:ro"
        executor_mounts = role_session_mounts.role_session_mounts("executor", "claude")
        assert executor_mounts == ["-v", "/host/session:/ctr/session:ro", "-v", expected_mount]

        intent_mounts = role_session_mounts.role_session_mounts("intent-creator", "antigravity")
        assert intent_mounts == ["-v", expected_mount]
        assert all("event-hub-ctl.sock" not in arg for arg in executor_mounts + intent_mounts)
    finally:
        read_sock.close()
        ctl_sock.close()


def test_forwarded_env_exports_container_event_hub_socket_and_excludes_gh_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(mounts.ENV_EVENT_HUB_SOCKET, "/host/custom/event-hub.sock")
    monkeypatch.setenv("GH_TOKEN", "ghp_secret_must_never_be_forwarded")
    monkeypatch.setattr(mounts, "find_github_token", lambda: None)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    env = container_env.forwarded_env("executor", "claude", pin_workspace=False)
    assert env[mounts.ENV_EVENT_HUB_SOCKET] == mounts.CONTAINER_EVENT_HUB_SOCKET
    assert "GH_TOKEN" not in env


def test_events_cli_and_child_process_honour_event_hub_socket_env(
    sock_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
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
        _seed_daemon(daemon)
        monkeypatch.setenv(mounts.ENV_EVENT_HUB_SOCKET, str(read_sock))

        assert events_cmd.run(parser.parse_args(["events", "pr", "42", "--repo", "org/repo", "--json"])) == 0
        pr_payload = json.loads(capsys.readouterr().out)
        assert pr_payload["pr_number"] == 42

        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        child_env = dict(os.environ)
        existing_pythonpath = child_env.get("PYTHONPATH", "")
        child_env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else src_dir
        child_env[mounts.ENV_EVENT_HUB_SOCKET] = str(read_sock)
        child_env["HOLON_CONFIG_RESOLVED"] = "1"
        proc = subprocess.run(
            [sys.executable, "-m", "sandbox_executor.cli.main", "events", "health", "--json"],
            env=child_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        assert proc.returncode == 0, proc.stderr
        health_payload = json.loads(proc.stdout)
        assert health_payload["ok"] is True
        assert health_payload["cached_prs"] == 1
    finally:
        daemon.stop()


def test_unix_hub_server_enforces_read_only_vs_control_routes(sock_dir: Path) -> None:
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
    try:
        _seed_daemon(daemon)

        for route in (
            "/pr/42?repo=org/repo",
            "/open-prs?repo=org/repo",
            "/board?repo=org/repo",
            "/health",
            "/events/wait?pr=42&until=ci-settled&timeout=1&repo=org/repo",
        ):
            assert _http_status(read_sock, "GET", route) == 200, route

        stream_conn = _UnixHTTPConnection(str(read_sock), timeout=5.0)
        try:
            stream_conn.request("GET", "/events/stream?pr=42&since=0&repo=org/repo")
            stream_resp = stream_conn.getresponse()
            assert stream_resp.status == 200
        finally:
            stream_conn.close()

        for post_route in ("/watch", "/unwatch", "/refresh", "/shutdown", "/board"):
            assert _http_status(read_sock, "POST", post_route, body={}) == 405, post_route

        for ctl_route in ("/watch", "/unwatch", "/refresh", "/shutdown"):
            assert _http_status(read_sock, "GET", ctl_route) == 403, ctl_route

        assert _http_status(ctl_sock, "POST", "/watch", body={"repo": "org/repo", "pr": 42}) == 200
        assert _http_status(ctl_sock, "POST", "/unwatch", body={"repo": "org/repo", "pr": 42}) == 200
        assert _http_status(ctl_sock, "POST", "/refresh", body={"repo": "org/repo", "pr": 42}) == 200
        assert _http_status(ctl_sock, "POST", "/board", body={"repo": "org/repo", "snapshot": {"ok": True}}) == 200
        assert _http_status(ctl_sock, "GET", "/health") == 405
    finally:
        daemon.stop()
