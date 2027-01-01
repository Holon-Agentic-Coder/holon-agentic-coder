from __future__ import annotations

import http.client
import io
import json
import logging
import subprocess
import threading
import time
from typing import Any
from urllib.parse import urlparse

import pytest
from sandbox_executor.orchestration.event_hub_webhook import (
    WEBHOOK_EVENTS,
    WebhookEvent,
    WebhookForwarder,
    WebhookForwarderConfig,
)


class _FakeProcess:
    def __init__(self, exit_code: int | None = None, stderr_text: str = "") -> None:
        self._exit_code = exit_code
        self.stderr = io.StringIO(stderr_text)
        self.stdout = io.StringIO("")
        self.terminated = False

    def poll(self) -> int | None:
        return self._exit_code

    def terminate(self) -> None:
        self.terminated = True
        if self._exit_code is None:
            self._exit_code = 0

    def kill(self) -> None:
        self.terminated = True
        self._exit_code = -9

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        return self._exit_code if self._exit_code is not None else 0

    def crash(self, code: int, stderr_text: str) -> None:
        self.stderr = io.StringIO(stderr_text)
        self._exit_code = code


def _wait_until(predicate: Any, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def _post_webhook(url: str, event_type: str, payload: dict[str, Any], headers: dict[str, str] | None = None) -> int:
    parsed = urlparse(url)
    conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=5.0)
    try:
        req_headers = {"Content-Type": "application/json", "X-GitHub-Event": event_type}
        if headers:
            req_headers.update(headers)
        conn.request("POST", parsed.path, body=json.dumps(payload), headers=req_headers)
        resp = conn.getresponse()
        resp.read()
        return resp.status
    finally:
        conn.close()


def test_loopback_webhook_delivery_and_metadata_only_logging(caplog: pytest.LogCaptureFixture) -> None:
    received: list[WebhookEvent] = []
    spawned_argv: list[list[str]] = []
    proc = _FakeProcess(exit_code=None)

    def _fake_popen(argv: list[str], **kwargs: Any) -> _FakeProcess:
        del kwargs
        spawned_argv.append(argv)
        return proc

    cfg = WebhookForwarderConfig(
        popen=_fake_popen,
        which=lambda _: "/usr/bin/gh",
        startup_timeout=0.05,
        fallback_interval=0.1,
    )
    fwd = WebhookForwarder("org/repo", on_event=received.append, config=cfg)
    caplog.set_level(logging.DEBUG)
    fwd.start()
    try:
        assert _wait_until(lambda: fwd.status()["mode"] == "push")
        assert fwd.url is not None
        assert spawned_argv
        assert spawned_argv[0][:3] == ["gh", "webhook", "forward"]
        assert f"--events={','.join(WEBHOOK_EVENTS)}" in spawned_argv[0]

        secret_sentinel = "ghp" + "_" + "SUPERSECRETTOKEN1234567890"
        body_sentinel = "RAW_SENSITIVE_WEBHOOK_BODY_TEXT"
        sig_sentinel = "sha256=deadbeefcafebabe"
        extra_headers = {
            "Authorization": f"Bearer {secret_sentinel}",
            "X-Hub-Signature-256": sig_sentinel,
        }

        issue_payload = {
            "action": "opened",
            "issue": {"number": 15, "body": body_sentinel},
            "repository": {"full_name": "org/repo"},
        }
        assert _post_webhook(fwd.url, "issues", issue_payload, headers=extra_headers) == 202
        assert (
            _post_webhook(
                fwd.url,
                "projects_v2_item",
                {"action": "edited", "projects_v2_item": {"node_id": "PVTI_99"}},
            )
            == 202
        )
        assert (
            _post_webhook(
                fwd.url,
                "pull_request",
                {"action": "synchronize", "pull_request": {"number": 88}},
            )
            == 202
        )
        assert _post_webhook(fwd.url, "push", {"ref": "refs/heads/main"}) == 202

        assert len(received) == 4
        assert received[0].event_type == "issues"
        assert received[0].number == 15
        assert received[0].action == "opened"
        assert received[1].event_type == "projects_v2_item"
        assert received[1].project_item_id == "PVTI_99"
        assert received[2].event_type == "pull_request"
        assert received[2].number == 88
        assert received[3].event_type == "push"
        assert fwd.status()["last_event_at"] is not None
        assert fwd.status()["repo"] == "org/repo"

        log_text = caplog.text
        assert secret_sentinel not in log_text
        assert body_sentinel not in log_text
        assert sig_sentinel not in log_text
    finally:
        fwd.stop()
        assert fwd.status()["mode"] == "stopped"
        assert proc.terminated is True


def test_webhook_rejects_non_post_and_invalid_json() -> None:
    cfg = WebhookForwarderConfig(which=lambda _: None, fallback_interval=10.0)
    fwd = WebhookForwarder("org/repo", on_event=lambda _: None, config=cfg)
    fwd.start()
    try:
        assert fwd.url is not None
        parsed = urlparse(fwd.url)
        conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=5.0)
        try:
            conn.request("GET", parsed.path)
            resp = conn.getresponse()
            resp.read()
            assert resp.status == 405

            conn.request("POST", parsed.path, body="not-json", headers={"Content-Type": "application/json"})
            bad = conn.getresponse()
            bad.read()
            assert bad.status == 400
        finally:
            conn.close()
    finally:
        fwd.stop()


def test_missing_gh_triggers_fallback_polling() -> None:
    fallback_calls: list[str] = []
    called = threading.Event()

    def _on_fallback(repo: str) -> None:
        fallback_calls.append(repo)
        called.set()

    cfg = WebhookForwarderConfig(which=lambda _: None, fallback_interval=0.05)
    fwd = WebhookForwarder("org/repo", on_event=lambda _: None, on_fallback=_on_fallback, config=cfg)
    fwd.start()
    try:
        assert called.wait(timeout=2.0)
        status = fwd.status()
        assert status["mode"] == "fallback"
        assert status["reason"] == "gh CLI not found"
        assert fallback_calls[0] == "org/repo"
    finally:
        fwd.stop()
        assert fwd.status()["mode"] == "stopped"


def test_popen_oserror_and_nonzero_exit_trigger_fallback() -> None:
    def _failing_popen(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise OSError("spawn failed")

    cfg_err = WebhookForwarderConfig(
        popen=_failing_popen, which=lambda _: "/usr/bin/gh", fallback_interval=0.2, startup_timeout=0.05
    )
    fwd_err = WebhookForwarder("org/repo", on_event=lambda _: None, config=cfg_err)
    fwd_err.start()
    try:
        assert _wait_until(lambda: fwd_err.status()["mode"] == "fallback")
        assert "spawn failed" in (fwd_err.status()["reason"] or "")
    finally:
        fwd_err.stop()

    fake_pat = "ghp" + "_" + "1234567890abcdef1234567890abcdef1234"
    exited_proc = _FakeProcess(
        exit_code=1,
        stderr_text=f"unknown command 'webhook' Authorization: Bearer {fake_pat}\n",
    )
    cfg_exit = WebhookForwarderConfig(
        popen=lambda *a, **kw: exited_proc, which=lambda _: "/usr/bin/gh", fallback_interval=0.2, startup_timeout=0.1
    )
    fwd_exit = WebhookForwarder("org/repo", on_event=lambda _: None, config=cfg_exit)
    fwd_exit.start()
    try:
        assert _wait_until(lambda: fwd_exit.status()["mode"] == "fallback")
        reason = fwd_exit.status()["reason"] or ""
        assert "unknown command" in reason
        assert "ghp_1234567890" not in reason
    finally:
        fwd_exit.stop()


def test_unexpected_exit_after_push_transitions_to_fallback() -> None:
    proc = _FakeProcess(exit_code=None)
    fallback_hit = threading.Event()
    cfg = WebhookForwarderConfig(
        popen=lambda *a, **kw: proc,
        which=lambda _: "/usr/bin/gh",
        startup_timeout=0.05,
        fallback_interval=0.05,
    )
    fwd = WebhookForwarder("org/repo", on_event=lambda _: None, on_fallback=lambda _: fallback_hit.set(), config=cfg)
    fwd.start()
    try:
        assert _wait_until(lambda: fwd.status()["mode"] == "push")
        proc.crash(1, "webhook disconnected\n")
        assert _wait_until(lambda: fwd.status()["mode"] == "fallback")
        assert fallback_hit.wait(timeout=2.0)
        assert "webhook disconnected" in (fwd.status()["reason"] or "")
    finally:
        fwd.stop()


def test_spawn_uses_devnull_stdout_and_drains_stderr_without_blocking() -> None:
    spawn_kwargs: list[dict[str, Any]] = []
    proc = _FakeProcess(exit_code=None, stderr_text="\n".join(f"noise line {i}" for i in range(100)) + "\n")

    def _fake_popen(argv: list[str], **kwargs: Any) -> _FakeProcess:
        del argv
        spawn_kwargs.append(kwargs)
        return proc

    cfg = WebhookForwarderConfig(
        popen=_fake_popen,
        which=lambda _: "/usr/bin/gh",
        startup_timeout=0.05,
        fallback_interval=0.1,
    )
    fwd = WebhookForwarder("org/repo", on_event=lambda _: None, config=cfg)
    fwd.start()
    try:
        assert _wait_until(lambda: fwd.status()["mode"] == "push")
        assert spawn_kwargs[0]["stdout"] is subprocess.DEVNULL
        assert spawn_kwargs[0]["stderr"] is subprocess.PIPE
        assert _wait_until(lambda: len(fwd._stderr_lines) == 32)
    finally:
        fwd.stop()
        assert proc.stderr.closed is True
