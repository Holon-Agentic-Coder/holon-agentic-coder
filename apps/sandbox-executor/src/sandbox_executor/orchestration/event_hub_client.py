from __future__ import annotations

import http.client
import json
import socket
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

DEFAULT_READ_SOCKET = "~/.holon/event-hub.sock"
DEFAULT_CTL_SOCKET = "~/.holon/event-hub-ctl.sock"


class EventHubClientError(RuntimeError):
    def __init__(self, message: str, status: int | None = None) -> None:
        self.status = status
        self.message = message
        super().__init__(message)


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float | None = None) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = str(Path(socket_path).expanduser())

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if self.timeout is not None:
            sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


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


class EventHubClient:
    def __init__(
        self,
        read_socket: str = DEFAULT_READ_SOCKET,
        ctl_socket: str = DEFAULT_CTL_SOCKET,
        timeout: float = 30.0,
    ) -> None:
        self._read_socket = read_socket
        self._ctl_socket = ctl_socket
        self._timeout = timeout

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
        encoded_body: bytes | None = None
        if body is not None:
            encoded_body = json.dumps(dict(body)).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(encoded_body))
        try:
            conn.request(method, path, body=encoded_body, headers=headers)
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

    def get_pr(self, pr_number: int, repo: str | None = None) -> dict[str, Any]:
        query = _build_query({"repo": repo})
        return self._request_json(self._read_socket, "GET", f"/pr/{pr_number}{query}")

    def wait_pr(
        self,
        pr_number: int,
        until: str = "ci-settled",
        timeout: float = 600.0,
        since: int | None = None,
        repo: str | None = None,
    ) -> dict[str, Any]:
        query = _build_query({"pr": pr_number, "until": until, "timeout": timeout, "since": since, "repo": repo})
        http_timeout = max(self._timeout, timeout + 5.0)
        return self._request_json(self._read_socket, "GET", f"/events/wait{query}", timeout=http_timeout)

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
                raw = resp.read()
                raise EventHubClientError(_parse_error_message(raw, resp.status), status=resp.status)
            yield from self._iter_sse_frames(resp, max_events)
        finally:
            conn.close()

    def _iter_sse_frames(self, resp: http.client.HTTPResponse, max_events: int | None) -> Iterator[dict[str, Any]]:
        count = 0
        data_lines: list[str] = []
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

    def list_open_prs(self, repo: str | None = None) -> dict[str, Any]:
        query = _build_query({"repo": repo})
        return self._request_json(self._read_socket, "GET", f"/open-prs{query}")

    def get_board(self, repo: str | None = None) -> dict[str, Any]:
        query = _build_query({"repo": repo})
        return self._request_json(self._read_socket, "GET", f"/board{query}")

    def get_health(self) -> dict[str, Any]:
        return self._request_json(self._read_socket, "GET", "/health")

    def watch(self, repo: str, pr_number: int) -> dict[str, Any]:
        return self._request_json(self._ctl_socket, "POST", "/watch", body={"repo": repo, "pr": pr_number})

    def unwatch(self, repo: str, pr_number: int) -> dict[str, Any]:
        return self._request_json(self._ctl_socket, "POST", "/unwatch", body={"repo": repo, "pr": pr_number})

    def update_board(self, repo: str, snapshot: Mapping[str, Any]) -> dict[str, Any]:
        return self._request_json(self._ctl_socket, "POST", "/board", body={"repo": repo, "snapshot": dict(snapshot)})

    def refresh(self, repo: str | None = None, pr_number: int | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if repo is not None:
            payload["repo"] = repo
        if pr_number is not None:
            payload["pr"] = pr_number
        return self._request_json(self._ctl_socket, "POST", "/refresh", body=payload)

    def shutdown(self) -> dict[str, Any]:
        return self._request_json(self._ctl_socket, "POST", "/shutdown", body={})
