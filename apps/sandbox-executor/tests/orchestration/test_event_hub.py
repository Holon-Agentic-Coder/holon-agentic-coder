from __future__ import annotations

import os
import queue
import stat
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.github.pr_events import PrEvent, PrEventsError, PrSubscription
from sandbox_executor.flow.github.rest_client import RestResponse
from sandbox_executor.orchestration.event_hub import EventHubConfig, EventHubDaemon
from sandbox_executor.orchestration.event_hub_client import (
    BOARD,
    HEALTH,
    SHUTDOWN,
    UNWATCH,
    UPDATE_BOARD,
    WATCH,
    EventHubClient,
    EventHubClientError,
    HubEndpoint,
)
from sandbox_executor.orchestration.event_hub_webhook import WebhookEvent


class _FakeRestClient:
    def __init__(self) -> None:
        self.prs: dict[int, dict[str, Any]] = {
            42: {"number": 42, "state": "open", "head": {"sha": "abc123"}},
        }
        self.checks: dict[str, list[dict[str, Any]]] = {
            "abc123": [{"name": "ci", "status": "in_progress"}],
        }
        self.reviews: dict[int, list[dict[str, Any]]] = {42: []}
        self.files: dict[int, list[dict[str, Any]]] = {42: [{"filename": "src/a.py"}]}

    def get(self, repo_path: str) -> RestResponse:
        resource, _, query = repo_path.partition("?")
        match resource.split("/"):
            case ["pulls"]:
                assert query == "state=open&per_page=100"
                open_list = [pr for pr in self.prs.values() if pr.get("state") == "open"]
                return RestResponse(200, open_list, "etag-2", False)
            case ["pulls", number]:
                pr = self.prs.get(int(number), {"number": int(number), "state": "open"})
                return RestResponse(200, pr, "etag-1", False)
            case ["pulls", number, "files"]:
                return RestResponse(200, self.files.get(int(number), []), "etag-3", False)
            case ["commits", ref, "check-runs"]:
                return RestResponse(200, {"check_runs": self.checks.get(ref, [])}, "etag-4", False)
            case ["pulls", number, "reviews"]:
                return RestResponse(200, self.reviews.get(int(number), []), "etag-5", False)
        raise AssertionError(f"unexpected REST path {repo_path}")


class _FakeSubManager:
    def __init__(self, subs: list[PrSubscription] | None = None, fail_ids: set[str] | None = None) -> None:
        self.list_subscriptions = list(subs or []).copy
        self._fail_ids = set(fail_ids or ())
        self.deleted: list[str] = []

    def delete_subscription(self, sub_id: str) -> None:
        if sub_id in self._fail_ids:
            raise PrEventsError(f"delete failed for {sub_id}")
        self.deleted.append(sub_id)


class _FakePrStream:
    def __init__(self) -> None:
        self._queue: queue.Queue[PrEvent | None] = queue.Queue()
        self.push = self._queue.put
        self.closed = False

    def iter_events(self) -> Iterator[PrEvent]:
        while not self.closed:
            item = self._queue.get()
            if item is None:
                return
            yield item

    def close(self) -> None:
        self.closed = True
        self._queue.put(None)


class _FakeWebhookForwarder:
    def __init__(self, on_event: Any) -> None:
        self.on_event = on_event
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def status(self) -> dict[str, Any]:
        return {"mode": "push", "last_event_at": None, "fallback_interval": 60.0, "reason": None}


def _wait_until(predicate: Any, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def sock_dir() -> Iterator[Path]:
    base = tempfile.gettempdir()
    if len(base) > 70 and Path("/tmp").is_dir():
        base = "/tmp"
    with tempfile.TemporaryDirectory(dir=base, prefix="eh") as short_dir:
        yield Path(short_dir)


def test_daemon_sockets_permissions_and_read_only_enforcement(sock_dir: Path) -> None:
    read_sock = sock_dir / "r.sock"
    ctl_sock = sock_dir / "c.sock"
    read_sock.write_text("stale")
    ctl_sock.write_text("stale")

    sub_mgr = _FakeSubManager([PrSubscription("sub-stale", "https://github.com/org/repo/pull/1", ())])
    cfg = EventHubConfig(
        repo="org/repo",
        read_socket=str(read_sock),
        ctl_socket=str(ctl_sock),
        enable_webhook=False,
        sweep_stale_subscriptions=True,
        rest_client_factory=lambda _o, _n: _FakeRestClient(),
        subscription_manager_factory=lambda _o, _n: sub_mgr,
    )
    daemon = EventHubDaemon(cfg)
    daemon.start()
    try:
        assert read_sock.exists()
        assert ctl_sock.exists()
        assert stat.S_IMODE(os.stat(ctl_sock).st_mode) == 0o600
        assert sub_mgr.deleted == ["sub-stale"]

        client = EventHubClient(read_socket=str(read_sock), ctl_socket=str(ctl_sock))
        health = client.call(HEALTH)
        assert health["ok"] is True
        assert health["webhook"]["mode"] == "disabled"

        with pytest.raises(EventHubClientError) as exc_post:
            client._request_json(str(read_sock), "POST", "/watch", body={"repo": "org/repo", "pr": 1})
        assert exc_post.value.status == 405

        for forbidden_path in ("/watch", "/unwatch", "/refresh", "/shutdown"):
            with pytest.raises(EventHubClientError) as exc_forbid:
                client._request_json(str(read_sock), "GET", forbidden_path)
            assert exc_forbid.value.status == 403

        with pytest.raises(EventHubClientError) as exc_ctl_get:
            client._request_json(str(ctl_sock), "GET", "/health")
        assert exc_ctl_get.value.status == 405
    finally:
        daemon.stop()
        assert not read_sock.exists()
        assert not ctl_sock.exists()


def test_watch_unwatch_board_refresh_wait_and_sse_stream(sock_dir: Path) -> None:
    read_sock, ctl_sock = sock_dir / "r.sock", sock_dir / "c.sock"
    rest = _FakeRestClient()
    streams: dict[int, _FakePrStream] = {}
    webhook_holder: list[_FakeWebhookForwarder] = []

    def _stream_factory(_o: str, _n: str, pr: int, _c: Any, _iv: float) -> _FakePrStream:
        stream = _FakePrStream()
        streams[pr] = stream
        return stream

    def _webhook_factory(_repo: str, on_event: Any, _on_fb: Any, _iv: float) -> _FakeWebhookForwarder:
        fwd = _FakeWebhookForwarder(on_event)
        webhook_holder.append(fwd)
        return fwd

    cfg = EventHubConfig(
        repo="org/repo",
        read_socket=str(read_sock),
        ctl_socket=str(ctl_sock),
        enable_webhook=True,
        sweep_stale_subscriptions=False,
        rest_client_factory=lambda _o, _n: rest,
        pr_stream_factory=_stream_factory,
        webhook_forwarder_factory=_webhook_factory,
    )
    daemon = EventHubDaemon(cfg)
    daemon.start()
    client = EventHubClient(read_socket=str(read_sock), ctl_socket=str(ctl_sock))
    try:
        assert webhook_holder and webhook_holder[0].started is True
        first_watch = client.call(WATCH, repo="org/repo", pr=42)
        second_watch = client.call(WATCH, repo="org/repo", pr=42)
        assert first_watch["already_watching"] is False
        assert second_watch["already_watching"] is True

        pr_snap = client.read_prs(42, repo="org/repo")
        assert pr_snap["pr"]["number"] == 42
        assert pr_snap["files"][0]["filename"] == "src/a.py"

        assert client.refresh(repo="org/repo")["refreshed"] is True
        open_prs = client.read_prs(repo="org/repo")
        assert len(open_prs["prs"]) == 1
        assert open_prs["files_by_pr"]["42"][0]["filename"] == "src/a.py"

        assert client.call(UPDATE_BOARD, repo="org/repo", snapshot={"columns": ["Ready"]})["updated"] is True
        assert client.call(BOARD, repo="org/repo")["snapshot"]["columns"] == ["Ready"]

        def _settle_ci() -> None:
            time.sleep(0.05)
            rest.checks["abc123"] = [{"name": "ci", "status": "completed", "conclusion": "success"}]
            streams[42].push(
                PrEvent(
                    event_type="com.github.pull_request.check_suite.status.changed.v1",
                    event_id="ev-1",
                    pr_number=42,
                    conclusion="success",
                )
            )

        t = threading.Thread(target=_settle_ci)
        t.start()
        waited = client.wait_pr(42, until="ci-settled", timeout=2.0, repo="org/repo")
        t.join(timeout=2.0)
        assert waited["matched"] is True

        webhook_holder[0].on_event(WebhookEvent("issues", "opened", "org/repo", 7, None, "2026-12-20T00:00:00+00:00"))
        streamed = list(client.stream_events(since=0, max_events=2))
        assert len(streamed) == 2

        assert client.call(UNWATCH, repo="org/repo", pr=42)["unwatched"] is True
        assert streams[42].closed is True
    finally:
        daemon.stop()
        assert webhook_holder[0].stopped is True


def test_auto_unwatch_on_pr_merge_and_control_shutdown(sock_dir: Path) -> None:
    read_sock, ctl_sock = sock_dir / "r.sock", sock_dir / "c.sock"
    rest = _FakeRestClient()
    stream = _FakePrStream()
    cfg = EventHubConfig(
        repo="org/repo",
        read_socket=str(read_sock),
        ctl_socket=str(ctl_sock),
        enable_webhook=False,
        sweep_stale_subscriptions=False,
        rest_client_factory=lambda _o, _n: rest,
        pr_stream_factory=lambda _o, _n, _pr, _c, _iv: stream,
    )
    daemon = EventHubDaemon(cfg)
    daemon.start()
    client = EventHubClient(read_socket=str(read_sock), ctl_socket=str(ctl_sock))
    try:
        client.call(WATCH, repo="org/repo", pr=42)
        rest.prs[42] = {"number": 42, "state": "closed", "merged": True, "head": {"sha": "abc123"}}
        stream.push(PrEvent("com.github.pull_request.state.changed.v1", "ev-close", 42))
        assert _wait_until(lambda: stream.closed and client.call(HEALTH)["watched_prs"] == [])

        assert client.call(SHUTDOWN)["shutting_down"] is True
        assert _wait_until(lambda: not read_sock.exists() and not ctl_sock.exists())
    finally:
        daemon.stop()


def test_sweep_filters_by_repo_and_continues_on_delete_error(sock_dir: Path) -> None:
    read_sock, ctl_sock = sock_dir / "r.sock", sock_dir / "c.sock"
    sub_mgr = _FakeSubManager(
        [
            PrSubscription("sub-fail", "https://github.com/org/repo/pull/1", ()),
            PrSubscription("sub-other-repo", "https://github.com/org/other/pull/2", ()),
            PrSubscription("sub-ok", "https://github.com/org/repo/pull/3", ()),
        ],
        fail_ids={"sub-fail"},
    )
    cfg = EventHubConfig(
        repo="org/repo",
        read_socket=str(read_sock),
        ctl_socket=str(ctl_sock),
        enable_webhook=False,
        sweep_stale_subscriptions=True,
        rest_client_factory=lambda _o, _n: _FakeRestClient(),
        subscription_manager_factory=lambda _o, _n: sub_mgr,
    )
    daemon = EventHubDaemon(cfg)
    daemon.start()
    try:
        assert sub_mgr.deleted == ["sub-ok"]
    finally:
        daemon.stop()


@pytest.mark.parametrize(
    ("endpoint", "params"),
    [
        (BOARD, {"repository": "org/repo"}),
        (BOARD, {"repo": "org/repo", "pr": 42}),
        (BOARD, {}),
        (WATCH, {"repo": "org/repo"}),
        (HEALTH, {"repo": "org/repo"}),
    ],
)
def test_call_rejects_parameters_that_differ_from_the_endpoint_fields(
    endpoint: HubEndpoint, params: dict[str, Any], sock_dir: Path
) -> None:
    client = EventHubClient(read_socket=str(sock_dir / "r.sock"), ctl_socket=str(sock_dir / "c.sock"))
    with pytest.raises(TypeError, match=endpoint.path):
        client.call(endpoint, **params)


def test_control_invalid_repo_returns_400_and_idle_sse_survives_timeout(sock_dir: Path) -> None:
    read_sock, ctl_sock = sock_dir / "r.sock", sock_dir / "c.sock"
    cfg = EventHubConfig(
        repo="org/repo",
        read_socket=str(read_sock),
        ctl_socket=str(ctl_sock),
        enable_webhook=False,
        sweep_stale_subscriptions=False,
        rest_client_factory=lambda _o, _n: _FakeRestClient(),
    )
    daemon = EventHubDaemon(cfg)
    daemon.start()
    client = EventHubClient(read_socket=str(read_sock), ctl_socket=str(ctl_sock), timeout=0.2)
    try:
        with pytest.raises(EventHubClientError) as exc_watch:
            client.call(WATCH, repo="invalid-repo", pr=1)
        assert exc_watch.value.status == 400

        with pytest.raises(EventHubClientError) as exc_refresh:
            client.refresh(repo="invalid-repo")
        assert exc_refresh.value.status == 400

        def _publish_after_idle() -> None:
            time.sleep(0.65)
            daemon.update_board("org/repo", {"columns": ["Done"]})

        t = threading.Thread(target=_publish_after_idle, daemon=True)
        t.start()
        events = list(client.stream_events(since=0, max_events=1))
        t.join(timeout=2.0)
        assert len(events) == 1
        assert events[0]["event_type"] == "board.updated"
    finally:
        daemon.stop()


def test_lifecycle_races_stop_during_sweep_and_unwatch_during_refresh(sock_dir: Path) -> None:
    read_sock, ctl_sock = sock_dir / "r.sock", sock_dir / "c.sock"
    webhook_started: list[bool] = []
    sweep_entered = threading.Event()
    sweep_release = threading.Event()

    class _BlockingSubManager:
        def list_subscriptions(self) -> list[PrSubscription]:
            sweep_entered.set()
            sweep_release.wait(timeout=2.0)
            return []

        def delete_subscription(self, sub_id: str) -> None:
            del sub_id

    def _webhook_factory(_repo: str, on_event: Any, _on_fb: Any, _iv: float) -> _FakeWebhookForwarder:
        fwd = _FakeWebhookForwarder(on_event)
        webhook_started.append(True)
        return fwd

    cfg = EventHubConfig(
        repo="org/repo",
        read_socket=str(read_sock),
        ctl_socket=str(ctl_sock),
        enable_webhook=True,
        sweep_stale_subscriptions=True,
        rest_client_factory=lambda _o, _n: _FakeRestClient(),
        subscription_manager_factory=lambda _o, _n: _BlockingSubManager(),
        webhook_forwarder_factory=_webhook_factory,
    )
    daemon = EventHubDaemon(cfg)
    start_thread = threading.Thread(target=daemon.start, daemon=True)
    start_thread.start()
    assert sweep_entered.wait(timeout=2.0)
    daemon.stop()
    sweep_release.set()
    start_thread.join(timeout=2.0)
    assert webhook_started == []

    refresh_entered = threading.Event()
    refresh_release = threading.Event()
    stream = _FakePrStream()

    def _slow_rest(_o: str, _n: str) -> _FakeRestClient:
        rest = _FakeRestClient()
        read = rest.get

        def read_after_release(repo_path: str) -> RestResponse:
            if repo_path == "pulls/42":
                refresh_entered.set()
                refresh_release.wait(timeout=2.0)
            return read(repo_path)

        rest.get = read_after_release
        return rest

    cfg2 = EventHubConfig(
        repo="org/repo",
        read_socket=str(read_sock),
        ctl_socket=str(ctl_sock),
        enable_webhook=False,
        sweep_stale_subscriptions=False,
        rest_client_factory=_slow_rest,
        pr_stream_factory=lambda _o, _n, _pr, _c, _iv: stream,
    )
    daemon2 = EventHubDaemon(cfg2)
    daemon2.start()
    try:
        watch_res: list[dict[str, Any]] = []
        wt = threading.Thread(target=lambda: watch_res.append(daemon2.watch("org/repo", 42)), daemon=True)
        wt.start()
        assert refresh_entered.wait(timeout=2.0)
        assert daemon2.unwatch("org/repo", 42)["unwatched"] is True
        refresh_release.set()
        wt.join(timeout=2.0)
        assert watch_res[0]["watching"] is False
        assert stream.closed is True
        assert daemon2.health()["watched_prs"] == []
    finally:
        daemon2.stop()
