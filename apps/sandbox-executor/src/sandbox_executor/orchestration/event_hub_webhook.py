from __future__ import annotations

import json
import logging
import shutil
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast

from sandbox_executor.flow.github.rest_client import RestClientError, _sanitize_error_text
from sandbox_executor.orchestration.event_hub_store import utc_now_iso

logger = logging.getLogger(__name__)

WEBHOOK_EVENTS: tuple[str, ...] = ("issues", "projects_v2_item", "pull_request", "push")

PopenCallable = Callable[..., Any]


@dataclass(frozen=True)
class WebhookEvent:
    event_type: str
    action: str | None
    repo: str
    number: int | None
    project_item_id: str | None
    occurred_at: str

    def to_summary(self) -> dict[str, Any]:
        return {"action": self.action, "number": self.number, "project_item_id": self.project_item_id}


@dataclass(frozen=True)
class WebhookForwarderConfig:
    popen: PopenCallable = subprocess.Popen
    which: Callable[[str], str | None] | None = shutil.which
    fallback_interval: float = 60.0
    startup_timeout: float = 0.5
    max_body_bytes: int = 1_048_576
    clock: Callable[[], float] = time.monotonic
    cwd: str | None = None
    env: Mapping[str, str] | None = None


def _first_int(*values: Any) -> int | None:
    return next((v for v in values if isinstance(v, int) and not isinstance(v, bool)), None)


def _first_str(*values: Any) -> str | None:
    return next((v for v in values if isinstance(v, str) and v), None)


def _extract_webhook_event(event_type: str, payload: Mapping[str, Any], default_repo: str) -> WebhookEvent:
    repo_obj = payload.get("repository")
    repo_name = _first_str(repo_obj.get("full_name")) if isinstance(repo_obj, Mapping) else None
    raw_issue, raw_pr, raw_item = payload.get("issue"), payload.get("pull_request"), payload.get("projects_v2_item")
    issue_obj: Mapping[str, Any] = raw_issue if isinstance(raw_issue, Mapping) else {}
    pr_obj: Mapping[str, Any] = raw_pr if isinstance(raw_pr, Mapping) else {}
    item_obj: Mapping[str, Any] = raw_item if isinstance(raw_item, Mapping) else {}
    raw_item_id = item_obj.get("node_id") or item_obj.get("id")
    is_valid_id = isinstance(raw_item_id, (str, int)) and not isinstance(raw_item_id, bool)
    project_item_id = str(raw_item_id) if is_valid_id else None
    return WebhookEvent(
        event_type=event_type or "unknown",
        action=_first_str(payload.get("action")),
        repo=repo_name or default_repo,
        number=_first_int(pr_obj.get("number"), issue_obj.get("number"), payload.get("number")),
        project_item_id=project_item_id,
        occurred_at=utc_now_iso(),
    )


def _drain_stderr(stream: Any, lines: deque[str]) -> None:
    with suppress(OSError, ValueError):
        for line in stream:
            text = line.decode("utf-8", errors="replace") if isinstance(line, bytes) else str(line)
            if stripped := text.strip():
                lines.append(stripped)


def _read_stderr_reason(process: Any, drained: deque[str], fallback: str) -> str:
    if drained:
        return _sanitize_error_text(drained[0])
    stderr_stream = getattr(process, "stderr", None)
    if stderr_stream is not None:
        with suppress(OSError, ValueError):
            raw = stderr_stream.read()
            text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
            if lines := [line.strip() for line in text.splitlines() if line.strip()]:
                return _sanitize_error_text(lines[0])
    return _sanitize_error_text(fallback)


class _LoopbackWebhookServer(ThreadingHTTPServer):
    daemon_threads = allow_reuse_address = True

    def __init__(self, forwarder: WebhookForwarder) -> None:
        self.forwarder = forwarder
        super().__init__(("127.0.0.1", 0), _WebhookHandler)


class _WebhookHandler(BaseHTTPRequestHandler):
    def _forwarder(self) -> WebhookForwarder:
        return cast(_LoopbackWebhookServer, self.server).forwarder

    def log_message(self, format: str, *args: Any) -> None:
        del format, args
        logger.debug("webhook_http method=%s path=%s", self.command, self.path)

    def _send_json(self, status: int, payload: Mapping[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _reject_method(self) -> None:
        self._send_json(405, {"error": "method not allowed"})

    do_GET = do_PUT = do_DELETE = do_PATCH = _reject_method

    def do_POST(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "invalid content-length"})
            return
        max_bytes = self._forwarder().max_body_bytes
        if length < 0 or length > max_bytes:
            self._send_json(413, {"error": "payload too large"})
            return
        raw = self.rfile.read(length) if length else b"{}"
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            logger.warning("webhook_payload_rejected category=invalid_json")
            self._send_json(400, {"error": "invalid json"})
            return
        if not isinstance(decoded, Mapping):
            logger.warning("webhook_payload_rejected category=non_object_json")
            self._send_json(400, {"error": "expected json object"})
            return
        event_type = self.headers.get("X-GitHub-Event", "").strip()
        self._forwarder().handle_delivery(event_type, decoded)
        self._send_json(202, {"accepted": True})


class WebhookForwarder:
    def __init__(
        self,
        repo: str,
        on_event: Callable[[WebhookEvent], None],
        on_fallback: Callable[[str], None] | None = None,
        config: WebhookForwarderConfig | None = None,
    ) -> None:
        self._repo, self._on_event, self._on_fallback = repo, on_event, on_fallback
        self._config = config or WebhookForwarderConfig()
        self._lock, self._stop_event = threading.Lock(), threading.Event()
        self._mode, self._reason, self._last_event_at = "stopped", None, None
        self._server: _LoopbackWebhookServer | None = None
        self._server_thread: threading.Thread | None = None
        self._supervisor_thread: threading.Thread | None = None
        self._process: Any | None = None
        self._stderr_lines: deque[str] = deque(maxlen=32)
        self._stderr_thread: threading.Thread | None = None

    @property
    def max_body_bytes(self) -> int:
        return self._config.max_body_bytes

    @property
    def url(self) -> str | None:
        server = self._server
        return f"http://127.0.0.1:{server.server_port}/webhook" if server is not None else None

    def _set_state(self, mode: str, reason: str | None = None) -> None:
        with self._lock:
            self._mode = mode
            self._reason = _sanitize_error_text(reason) if reason else None

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "mode": self._mode,
                "last_event_at": self._last_event_at,
                "fallback_interval": self._config.fallback_interval,
                "reason": self._reason,
            }

    def handle_delivery(self, event_type: str, payload: Mapping[str, Any]) -> None:
        event = _extract_webhook_event(event_type, payload, self._repo)
        with self._lock:
            self._last_event_at = event.occurred_at
        logger.debug("webhook_event_received type=%s action=%s repo=%s", event.event_type, event.action, event.repo)
        self._on_event(event)

    def start(self) -> None:
        with self._lock:
            if self._server is not None:
                return
            self._stop_event.clear()
            self._mode = "starting"
            self._reason = None
            server = _LoopbackWebhookServer(self)
            self._server = server
            self._server_thread = threading.Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
            )
            self._supervisor_thread = threading.Thread(target=self._supervise, daemon=True)
            self._server_thread.start()
            self._supervisor_thread.start()

    def _spawn_forwarder(self, target_url: str) -> Any | None:
        cfg = self._config
        if cfg.which is not None and cfg.which("gh") is None:
            self._set_state("fallback", "gh CLI not found")
            return None
        argv = [
            "gh",
            "webhook",
            "forward",
            f"--repo={self._repo}",
            f"--events={','.join(WEBHOOK_EVENTS)}",
            f"--url={target_url}",
        ]
        try:
            return cfg.popen(
                argv, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, cwd=cfg.cwd, env=cfg.env
            )
        except OSError as exc:
            logger.warning("webhook_forward_error category=os_error")
            self._set_state("fallback", f"gh webhook forward spawn failed: {exc}")
            return None

    def _start_stderr_drain(self, process: Any) -> None:
        stderr_stream = getattr(process, "stderr", None)
        lines: deque[str] = deque(maxlen=32)
        thread = (
            threading.Thread(target=_drain_stderr, args=(stderr_stream, lines), daemon=True)
            if stderr_stream is not None
            else None
        )
        with self._lock:
            self._stderr_lines, self._stderr_thread = lines, thread
        if thread is not None:
            thread.start()

    def _collect_stderr_reason(self, process: Any, fallback: str) -> str:
        with self._lock:
            thread, lines = self._stderr_thread, self._stderr_lines
        if thread is not None and thread.is_alive():
            thread.join(timeout=0.5)
        return _read_stderr_reason(process, lines, fallback)

    def _await_startup(self, process: Any) -> bool:
        deadline = self._config.clock() + max(0.0, self._config.startup_timeout)
        while not self._stop_event.is_set():
            code = process.poll()
            if code is not None:
                reason = self._collect_stderr_reason(process, f"gh webhook forward exited with code {code}")
                self._set_state("fallback", reason)
                return False
            if self._config.clock() >= deadline:
                return True
            self._stop_event.wait(min(0.05, max(0.0, deadline - self._config.clock())))
        return False

    def _run_fallback_loop(self) -> None:
        while not self._stop_event.is_set():
            if self._on_fallback is not None:
                try:
                    self._on_fallback(self._repo)
                except (RestClientError, OSError, ValueError):
                    logger.warning("webhook_fallback_error repo=%s category=callback_failed", self._repo)
            self._stop_event.wait(self._config.fallback_interval)

    def _supervise(self) -> None:
        target_url = self.url
        if target_url is None:
            return
        process = self._spawn_forwarder(target_url)
        if process is None:
            self._run_fallback_loop()
            return
        with self._lock:
            self._process = process
        self._start_stderr_drain(process)
        if not self._await_startup(process):
            self._terminate_process()
            if not self._stop_event.is_set():
                self._run_fallback_loop()
            return
        self._set_state("push", None)
        while not self._stop_event.is_set():
            code = process.poll()
            if code is not None:
                reason = self._collect_stderr_reason(process, f"gh webhook forward exited with code {code}")
                self._terminate_process()
                self._set_state("fallback", reason)
                self._run_fallback_loop()
                return
            self._stop_event.wait(0.1)

    def _terminate_process(self) -> None:
        with self._lock:
            process, self._process = self._process, None
            stderr_thread, self._stderr_thread = self._stderr_thread, None
        if process is None:
            return
        try:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3.0)
        except (OSError, subprocess.TimeoutExpired):
            logger.warning("webhook_forward_error category=teardown_error")
        stderr_stream = getattr(process, "stderr", None)
        if stderr_stream is not None:
            with suppress(OSError, ValueError):
                stderr_stream.close()
        if stderr_thread is not None and stderr_thread.is_alive():
            stderr_thread.join(timeout=1.0)

    def stop(self) -> None:
        self._stop_event.set()
        self._terminate_process()
        with self._lock:
            server, self._server = self._server, None
            server_thread, self._server_thread = self._server_thread, None
            supervisor_thread, self._supervisor_thread = self._supervisor_thread, None
        if server is not None:
            server.shutdown()
            server.server_close()
        for thread in (server_thread, supervisor_thread):
            if thread is not None and thread.is_alive():
                thread.join(timeout=3.0)
        self._set_state("stopped", None)
