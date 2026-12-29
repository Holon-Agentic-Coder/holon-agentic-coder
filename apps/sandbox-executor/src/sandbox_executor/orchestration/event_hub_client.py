from __future__ import annotations

import http.client
import json
import logging
import socket
import socketserver
import threading
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlencode, urlparse

from sandbox_executor.orchestration.event_hub_sockets import DEFAULT_CTL_SOCKET, default_read_socket
from sandbox_executor.orchestration.event_hub_sockets import DEFAULT_READ_SOCKET as DEFAULT_READ_SOCKET
from sandbox_executor.orchestration.event_hub_store import WaitQuery

logger = logging.getLogger(__name__)

_CONTROL_PATHS = frozenset({"/watch", "/unwatch", "/refresh", "/shutdown"})


@dataclass(frozen=True)
class HubEndpoint:
    path: str
    control: bool = False
    fields: tuple[str, ...] = ()


BOARD = HubEndpoint("/board", fields=("repo",))
HEALTH = HubEndpoint("/health")
WATCH = HubEndpoint("/watch", control=True, fields=("repo", "pr"))
UNWATCH = HubEndpoint("/unwatch", control=True, fields=("repo", "pr"))
UPDATE_BOARD = HubEndpoint("/board", control=True, fields=("repo", "snapshot"))
SHUTDOWN = HubEndpoint("/shutdown", control=True)


class EventHubClientError(RuntimeError):
    def __init__(self, message: str, status: int | None = None) -> None:
        self.status, self.message = status, message
        super().__init__(message)


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float | None = None) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = str(Path(socket_path).expanduser())
        self.stream_sock: socket.socket | None = None

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if self.timeout is not None:
            sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = self.stream_sock = sock


def _build_query(params: Mapping[str, Any]) -> str:
    filtered = {k: str(v) for k, v in params.items() if v is not None}
    return f"?{urlencode(filtered)}" if filtered else ""


def _parse_error_message(raw_body: bytes, status: int) -> str:
    if not raw_body:
        return f"event hub request failed with HTTP {status}"
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
        if isinstance(parsed, Mapping) and isinstance(parsed.get("error"), str):
            return parsed["error"]
    except (ValueError, UnicodeDecodeError):
        return f"event hub request failed with HTTP {status}"
    return f"event hub request failed with HTTP {status}"


def _q(params: Mapping[str, list[str]], key: str) -> str | None:
    raw = params.get(key, [None])[0]
    return raw if raw not in (None, "") else None


class UnixHubServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads, allow_reuse_address = True, True

    def __init__(self, socket_path: str, daemon: Any, *, read_only: bool) -> None:
        self.daemon, self.read_only = daemon, read_only
        super().__init__(socket_path, _HubHandler)


class _HubHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        del format, args
        logger.debug("event_hub_http method=%s path=%s", self.command, self.path)

    def _send_json(self, status: int, payload: Mapping[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _reject(self) -> None:
        raw_len = self.headers.get("Content-Length")
        if raw_len and raw_len.isdigit() and int(raw_len) > 0:
            self.rfile.read(min(int(raw_len), 65_536))
        self._send_json(405, {"error": "method not allowed"})

    do_PUT = do_DELETE = do_PATCH = _reject

    def _get_open_prs(self, params: Mapping[str, list[str]]) -> None:
        repo = _q(params, "repo")
        snap = cast(UnixHubServer, self.server).daemon.store.get_open_prs(repo)
        self._send_json(200, snap.to_dict() if snap else {"repo": repo, "prs": [], "files_by_pr": {}})

    def _get_board(self, params: Mapping[str, list[str]]) -> None:
        snap = cast(UnixHubServer, self.server).daemon.store.get_board_snapshot(_q(params, "repo"))
        self._send_json(200, snap.to_dict()) if snap else self._send_json(404, {"error": "not found"})

    def do_GET(self) -> None:
        if not cast(UnixHubServer, self.server).read_only:
            self._reject()
            return
        parsed = urlparse(self.path)
        path, params = parsed.path, parse_qs(parsed.query)
        if path in _CONTROL_PATHS:
            self._send_json(403, {"error": "control route forbidden on read-only socket"})
            return
        if path.startswith("/pr/"):
            self._handle_pr_or_wait(path[4:], params, is_wait=False)
            return
        routes = {
            "/health": lambda p: self._send_json(200, cast(UnixHubServer, self.server).daemon.health()),
            "/open-prs": self._get_open_prs,
            "/board": self._get_board,
            "/events/wait": lambda p: self._handle_pr_or_wait("", p, is_wait=True),
            "/events/stream": self._stream_events,
        }
        handler = routes.get(path)
        handler(params) if handler is not None else self._send_json(404, {"error": "not found"})

    def _handle_pr_or_wait(self, pr_part: str, params: Mapping[str, list[str]], *, is_wait: bool) -> None:
        try:
            if not is_wait:
                snap = cast(UnixHubServer, self.server).daemon.store.get_pr_snapshot(
                    int(pr_part), repo=_q(params, "repo")
                )
                self._send_json(200, asdict(snap)) if snap else self._send_json(404, {"error": "pr not found"})
                return
            raw_pr, raw_since, raw_timeout = _q(params, "pr"), _q(params, "since"), _q(params, "timeout")
            if raw_pr is None:
                raise ValueError("pr query parameter is required")
            query = WaitQuery(
                pr_number=int(raw_pr),
                condition=_q(params, "until") or "ci-settled",
                timeout=float(raw_timeout) if raw_timeout is not None else 600.0,
                since_seq=int(raw_since) if raw_since is not None else None,
                repo=_q(params, "repo"),
            )
            self._send_json(200, cast(UnixHubServer, self.server).daemon.store.wait_for_condition(query))
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})

    def _stream_events(self, params: Mapping[str, list[str]]) -> None:
        try:
            raw_since, raw_pr = _q(params, "since"), _q(params, "pr")
            cursor, pr_num = int(raw_since) if raw_since else 0, int(raw_pr) if raw_pr else None
        except ValueError:
            self._send_json(400, {"error": "invalid stream parameters"})
            return
        repo, store = _q(params, "repo"), cast(UnixHubServer, self.server).daemon.store
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            while not store.is_closed():
                events = store.wait_for(
                    lambda c=cursor: store.events_since(c, repo=repo, pr_number=pr_num) or None, 0.5
                )
                if not events:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                for ev in events:
                    self.wfile.write(f"id: {ev.seq}\ndata: {json.dumps(asdict(ev))}\n\n".encode())
                    self.wfile.flush()
                    cursor = ev.seq
        except (BrokenPipeError, ConnectionResetError, OSError):
            logger.debug("event_hub_sse_disconnected")

    def do_POST(self) -> None:
        if cast(UnixHubServer, self.server).read_only:
            self._reject()
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads((self.rfile.read(length) if length > 0 else b"{}").decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_json(400, {"error": "invalid json request"})
            return
        if not isinstance(body, dict):
            self._send_json(400, {"error": "expected json object"})
            return
        try:
            self._dispatch_control(urlparse(self.path).path, body)
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})

    def _dispatch_control(self, path: str, body: dict[str, Any]) -> None:
        daemon, repo, pr = cast(UnixHubServer, self.server).daemon, body.get("repo"), body.get("pr")
        pr_is_int = isinstance(pr, int) and not isinstance(pr, bool)
        if path in ("/watch", "/unwatch"):
            if not isinstance(repo, str) or not pr_is_int:
                self._send_json(400, {"error": "repo (str) and pr (int) are required"})
                return
            self._send_json(200, daemon.watch(repo, pr) if path == "/watch" else daemon.unwatch(repo, pr))
        elif path == "/board":
            snap = body.get("snapshot")
            if not isinstance(repo, str) or not isinstance(snap, Mapping):
                self._send_json(400, {"error": "repo (str) and snapshot (object) are required"})
                return
            self._send_json(200, daemon.update_board(repo, snap))
        elif path == "/refresh":
            pr_number = pr if pr_is_int else None
            self._send_json(200, daemon.refresh(repo=repo if isinstance(repo, str) else None, pr_number=pr_number))
        elif path == "/shutdown":
            self._send_json(200, {"shutting_down": True})
            # why: stopping the control server synchronously inside its request handler would deadlock shutdown().
            threading.Thread(target=daemon.stop, daemon=True).start()
        else:
            self._send_json(404, {"error": "not found"})


class EventHubClient:
    def __init__(
        self, read_socket: str | None = None, ctl_socket: str = DEFAULT_CTL_SOCKET, timeout: float = 30.0
    ) -> None:
        self._read_socket = read_socket or default_read_socket()
        self._ctl_socket, self._timeout = ctl_socket, timeout

    def _request_json(
        self,
        socket_path: str,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        conn = _UnixHTTPConnection(socket_path, timeout=timeout if timeout is not None else self._timeout)
        headers: dict[str, str] = {"Accept": "application/json"}
        encoded: bytes | None = None
        if body is not None:
            encoded = json.dumps(dict(body)).encode("utf-8")
            headers["Content-Type"], headers["Content-Length"] = "application/json", str(len(encoded))
        try:
            conn.request(method, path, body=encoded, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
        except (OSError, http.client.HTTPException) as exc:
            raise EventHubClientError(f"event hub connection error: {exc}") from exc
        finally:
            conn.close()
        if not (200 <= resp.status < 300):
            raise EventHubClientError(_parse_error_message(raw, resp.status), status=resp.status)
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise EventHubClientError("invalid JSON response from event hub", status=resp.status) from exc
        if not isinstance(decoded, dict):
            raise EventHubClientError("expected JSON object from event hub", status=resp.status)
        return decoded

    def read_prs(self, pr_number: int | None = None, *, repo: str | None = None) -> dict[str, Any]:
        path = "/open-prs" if pr_number is None else f"/pr/{pr_number}"
        return self._request_json(self._read_socket, "GET", f"{path}{_build_query({'repo': repo})}")

    def wait_pr(
        self,
        pr_number: int,
        until: str = "ci-settled",
        timeout: float = 600.0,
        since: int | None = None,
        repo: str | None = None,
    ) -> dict[str, Any]:
        query = _build_query({"pr": pr_number, "until": until, "timeout": timeout, "since": since, "repo": repo})
        return self._request_json(
            self._read_socket, "GET", f"/events/wait{query}", timeout=max(self._timeout, timeout + 5.0)
        )

    def stream_events(
        self,
        pr_number: int | None = None,
        since: int = 0,
        repo: str | None = None,
        max_events: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        query = _build_query({"pr": pr_number, "since": since, "repo": repo})
        conn = _UnixHTTPConnection(self._read_socket, timeout=self._timeout)
        try:
            try:
                conn.request("GET", f"/events/stream{query}", headers={"Accept": "text/event-stream"})
                resp = conn.getresponse()
            except (OSError, http.client.HTTPException) as exc:
                raise EventHubClientError(f"event hub stream error: {exc}") from exc
            if resp.status != 200:
                raise EventHubClientError(_parse_error_message(resp.read(), resp.status), status=resp.status)
            if conn.stream_sock is not None:
                conn.stream_sock.settimeout(None)
            yield from self._iter_sse_frames(resp, max_events)
        finally:
            conn.close()

    def _iter_sse_frames(self, resp: http.client.HTTPResponse, max_events: int | None) -> Iterator[dict[str, Any]]:
        count, data_lines = 0, []
        while max_events is None or count < max_events:
            try:
                raw_line = resp.readline()
            except (OSError, http.client.HTTPException) as exc:
                raise EventHubClientError(f"event hub stream interrupted: {exc}") from exc
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
                continue
            if line == "" and data_lines:
                payload_text = "\n".join(data_lines)
                data_lines.clear()
                try:
                    decoded = json.loads(payload_text)
                except ValueError as exc:
                    raise EventHubClientError("invalid JSON in SSE frame") from exc
                if isinstance(decoded, dict):
                    yield decoded
                    count += 1

    def call(self, endpoint: HubEndpoint, **params: Any) -> dict[str, Any]:
        if params.keys() != set(endpoint.fields):
            raise TypeError(f"{endpoint.path} takes parameters {sorted(endpoint.fields)}, got {sorted(params)}")
        if endpoint.control:
            return self._request_json(self._ctl_socket, "POST", endpoint.path, body=params)
        return self._request_json(self._read_socket, "GET", f"{endpoint.path}{_build_query(params)}")

    def refresh(self, repo: str | None = None, pr_number: int | None = None) -> dict[str, Any]:
        body = {k: v for k, v in (("repo", repo), ("pr", pr_number)) if v is not None}
        return self._request_json(self._ctl_socket, "POST", "/refresh", body=body)
