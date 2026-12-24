from __future__ import annotations

import ast
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli.main import build_parser
from sandbox_executor.launcher import container_env, mounts
from sandbox_executor.launcher import event_hub_relay as launcher_relay
from sandbox_executor.orchestration import event_hub_relay as relay
from sandbox_executor.orchestration import event_hub_sockets as sockets
from sandbox_executor.orchestration.event_hub import EventHubConfig
from sandbox_executor.orchestration.event_hub_client import BOARD, HEALTH, EventHubClient, UnixHubServer
from sandbox_executor.orchestration.event_hub_store import EventHubStore, EventInput, PrSnapshot

PACKAGE = Path(__file__).resolve().parents[1]
REPO = PACKAGE.parents[1]
REPO_NAME = "org/repo"
STDLIB_IMPORTS = frozenset({"__future__", "contextlib", "os", "socket", "threading"})
CONTROL_PATHS = ("/watch", "/unwatch", "/refresh", "/shutdown")
EVENTS_SUBCOMMANDS = (["pr", "7"], ["wait", "7"], ["stream", "7"], ["open-prs"], ["health"])
PROMPT_COMMANDS = (
    "holon events pr <N> --json",
    "holon events wait <N> --until ci-settled",
    "holon events stream <N>",
    "holon events open-prs",
    "holon events health",
)


@dataclass
class FakeDaemon:
    store: EventHubStore = field(default_factory=EventHubStore)
    control_calls: list[str] = field(default_factory=list)

    def health(self) -> dict[str, Any]:
        return self.store.health_summary()

    def __getattr__(self, name: str) -> Any:
        if name in ("watch", "unwatch", "refresh", "update_board", "stop"):
            return lambda *args, **kwargs: self.control_calls.append(name) or {}
        raise AttributeError(name)


@dataclass
class RelayedHub:
    listen: str
    upstream: str
    daemon: FakeDaemon


def _short_dir() -> Path:
    return Path(tempfile.mkdtemp(prefix="ehr-", dir="/tmp"))


def _start_relay(listen: str, upstream: str) -> None:
    ready = threading.Event()
    threading.Thread(target=relay.serve, args=(listen, upstream, ready), daemon=True).start()
    assert ready.wait(5)


def _seeded_daemon() -> FakeDaemon:
    daemon = FakeDaemon()
    daemon.store.update_pr_snapshot(PrSnapshot(REPO_NAME, 7, pr={"number": 7, "state": "open"}))
    daemon.store.update_open_prs(REPO_NAME, [{"number": 7}])
    daemon.store.update_board_snapshot(REPO_NAME, {"columns": []})
    daemon.store.append_event(EventInput("test", "pr_updated", REPO_NAME, 7))
    return daemon


@pytest.fixture
def relayed_hub() -> Iterator[RelayedHub]:
    root = _short_dir()
    upstream, listen = str(root / "up.sock"), str(root / "relay.sock")
    daemon = _seeded_daemon()
    server = UnixHubServer(upstream, daemon, read_only=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _start_relay(listen, upstream)
    yield RelayedHub(listen, upstream, daemon)
    daemon.store.mark_closed()
    server.shutdown()
    server.server_close()
    shutil.rmtree(root, ignore_errors=True)


def _raw_exchange(path: str, payload: bytes) -> bytes:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        client.connect(path)
        client.sendall(payload)
        client.shutdown(socket.SHUT_WR)
        received = b""
        while chunk := client.recv(65536):
            received += chunk
        return received


def _status(path: str, method: str, route: str) -> int:
    body = b'{"repo": "org/repo", "pr": 7, "snapshot": {}}'
    head = f"{method} {route} HTTP/1.1\r\nHost: localhost\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    response = _raw_exchange(path, head.encode() + body)
    return int(response.split(b" ", 2)[1])


def test_read_routes_succeed_through_the_relay_and_open_no_subscription(relayed_hub):
    client = EventHubClient(read_socket=relayed_hub.listen, timeout=5.0)
    assert client.read_prs(7, repo=REPO_NAME)["pr_number"] == 7
    assert client.read_prs(repo=REPO_NAME)["prs"] == [{"number": 7}]
    assert client.call(BOARD, repo=REPO_NAME)["repo"] == REPO_NAME
    assert client.call(HEALTH)["cached_prs"] == 1
    assert client.wait_pr(7, until="ci-settled", timeout=0.1, repo=REPO_NAME)["condition"] == "ci-settled"
    events = list(client.stream_events(pr_number=7, since=0, repo=REPO_NAME, max_events=1))
    assert [event["event_type"] for event in events] == ["pr_updated"]
    assert relayed_hub.daemon.control_calls == []


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_write_methods_are_refused_through_the_relay_and_change_nothing(relayed_hub, method):
    before = relayed_hub.daemon.store.health_summary()
    for route in (*CONTROL_PATHS, "/board", "/other"):
        assert _status(relayed_hub.listen, method, route) in (403, 405), route
    assert relayed_hub.daemon.control_calls == []
    assert relayed_hub.daemon.store.health_summary() == before


@pytest.mark.parametrize("route", CONTROL_PATHS)
def test_control_paths_are_forbidden_for_get_through_the_relay(relayed_hub, route):
    assert _status(relayed_hub.listen, "GET", route) == 403
    assert relayed_hub.daemon.control_calls == []


def _echo_upstream(path: str) -> socket.socket:
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen()

    def answer() -> None:
        connection, _ = server.accept()
        received = b""
        while chunk := connection.recv(65536):
            received += chunk
        connection.sendall(received)
        connection.close()

    threading.Thread(target=answer, daemon=True).start()
    return server


def test_relay_copies_bytes_unchanged_and_honours_half_close():
    root = _short_dir()
    upstream = _echo_upstream(str(root / "up.sock"))
    _start_relay(str(root / "relay.sock"), str(root / "up.sock"))
    payload = bytes(range(256)) * 600
    try:
        assert _raw_exchange(str(root / "relay.sock"), payload) == payload
    finally:
        upstream.close()
        shutil.rmtree(root, ignore_errors=True)


def _exchange_or_reset(path: str) -> bytes:
    try:
        return _raw_exchange(path, b"GET /health HTTP/1.1\r\n\r\n")
    except ConnectionResetError:
        return b""


def test_refused_upstream_closes_only_that_client():
    root = _short_dir()
    listen = str(root / "relay.sock")
    _start_relay(listen, str(root / "missing.sock"))
    try:
        assert _exchange_or_reset(listen) == b""
        assert _exchange_or_reset(listen) == b""
        assert stat.S_IMODE(os.stat(listen).st_mode) == relay.LISTEN_MODE == 0o600
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_relay_program_imports_only_allow_listed_stdlib_modules():
    tree = ast.parse(Path(relay.__file__).read_text(encoding="utf-8"))
    imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    imported |= {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert imported <= STDLIB_IMPORTS


def test_launcher_copies_of_the_socket_paths_match_their_owners():
    assert relay.LISTEN_SOCKET == sockets.CONTAINER_READ_SOCKET == mounts.CONTAINER_EVENT_HUB_SOCKET
    assert launcher_relay.RELAY_LISTEN_SOCKET == sockets.CONTAINER_READ_SOCKET
    assert launcher_relay.RELAY_UPSTREAM_SOCKET == relay.HOST_SOCKET
    assert launcher_relay.CONTAINER_SOCKET_DIR == sockets.CONTAINER_SOCKET_DIR
    assert launcher_relay.HOST_HUB_SOCKET == sockets.DEFAULT_READ_SOCKET
    assert container_env.ENV_EVENT_HUB_SOCKET == sockets.ENV_EVENT_HUB_SOCKET
    assert relay.__name__ == launcher_relay.RELAY_MODULE


def test_client_read_socket_follows_the_variable_and_an_explicit_argument_wins(monkeypatch):
    monkeypatch.delenv(sockets.ENV_EVENT_HUB_SOCKET, raising=False)
    assert EventHubClient()._read_socket == sockets.DEFAULT_READ_SOCKET
    monkeypatch.setenv(sockets.ENV_EVENT_HUB_SOCKET, "/run/holon/event-hub.sock")
    client = EventHubClient()
    assert client._read_socket == "/run/holon/event-hub.sock"
    assert client._ctl_socket == sockets.DEFAULT_CTL_SOCKET
    assert EventHubClient(read_socket="/explicit.sock")._read_socket == "/explicit.sock"


def test_daemon_listen_paths_never_follow_the_variable(monkeypatch):
    monkeypatch.setenv(sockets.ENV_EVENT_HUB_SOCKET, "/run/holon/event-hub.sock")
    config = EventHubConfig(repo=REPO_NAME)
    assert (config.read_socket, config.ctl_socket) == (sockets.DEFAULT_READ_SOCKET, sockets.DEFAULT_CTL_SOCKET)


@pytest.mark.parametrize("subcommand", EVENTS_SUBCOMMANDS)
def test_events_socket_option_defaults_to_unset_and_an_explicit_value_wins(subcommand):
    parser = build_parser()
    assert parser.parse_args(["events", *subcommand]).socket is None
    assert parser.parse_args(["events", *subcommand, "--socket", "/x.sock"]).socket == "/x.sock"


def _events_health(socket_path: str, home: Path) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("HOLON_")}
    env.update({"HOME": str(home), "PYTHONPATH": str(PACKAGE / "src"), sockets.ENV_EVENT_HUB_SOCKET: socket_path})
    command = [sys.executable, "-m", "sandbox_executor.cli", "events", "health", "--json"]
    return subprocess.run(command, env=env, capture_output=True, text=True, timeout=60, check=False)


def test_events_child_process_reads_the_hub_named_by_the_variable(relayed_hub, tmp_path):
    result = _events_health(relayed_hub.listen, tmp_path)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["cached_prs"] == 1
    missing = _events_health(str(tmp_path / "missing.sock"), tmp_path)
    assert missing.returncode != 0
    assert "Error" in missing.stderr


def test_role_images_create_the_socket_directory_and_the_holon_command():
    dockerfile = (PACKAGE / "Dockerfile").read_text(encoding="utf-8")
    base_stage = dockerfile.split(" AS holon-base", 1)[1].split("\nUSER holon", 1)[0]
    assert "install -d -o holon -g holon -m 0755 /run/holon" in base_stage
    assert "> /usr/local/bin/holon" in base_stage and "chmod 0755 /usr/local/bin/holon" in base_stage
    assert "-m sandbox_executor.cli" in base_stage


@pytest.mark.parametrize("template", ["executor", "review_loop", "planner", "conflict_resolver"])
def test_role_prompts_name_every_read_only_events_command(template):
    text = (REPO / "holon-config" / "prompts" / f"{template}.template.md").read_text(encoding="utf-8")
    assert "## Event Hub (read-only)" in text
    for command in PROMPT_COMMANDS:
        assert command in text, command
