from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sandbox_executor.flow.github.pr_events import (
    EventStreamConfig,
    PrEventsError,
    PrEventStream,
    PrSubscriptionManager,
)
from sandbox_executor.flow.github.rest_client import RestClient, RestClientError
from sandbox_executor.orchestration.event_hub_client import (
    DEFAULT_CTL_SOCKET,
    DEFAULT_READ_SOCKET,
    UnixHubServer,
)
from sandbox_executor.orchestration.event_hub_store import EventHubStore, EventInput, PrSnapshot
from sandbox_executor.orchestration.event_hub_webhook import WebhookEvent, WebhookForwarder, WebhookForwarderConfig

logger = logging.getLogger(__name__)


def _split_repo(repo: str) -> tuple[str, str]:
    owner, sep, name = repo.partition("/")
    if not sep or not owner or not name:
        raise ValueError(f"invalid repo format: {repo}")
    return owner, name


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _close_watcher(stream: Any, thread: threading.Thread) -> None:
    try:
        stream.close()
    except PrEventsError:
        logger.warning("event_hub_stream_close_error")
    if thread is not threading.current_thread() and thread.is_alive():
        thread.join(timeout=3.0)


@dataclass(frozen=True)
class EventHubConfig:
    repo: str
    read_socket: str = DEFAULT_READ_SOCKET
    ctl_socket: str = DEFAULT_CTL_SOCKET
    fallback_interval: float = 60.0
    webhook_fallback_interval: float = 60.0
    enable_webhook: bool = True
    sweep_stale_subscriptions: bool = True
    max_events: int = 1000
    rest_client_factory: Callable[[str, str], Any] | None = None
    subscription_manager_factory: Callable[[str, str], Any] | None = None
    pr_stream_factory: Callable[[str, str, int, Any, float], Any] | None = None
    webhook_forwarder_factory: Callable[..., Any] | None = None


class EventHubDaemon:
    def __init__(self, config: EventHubConfig) -> None:
        self._config, self.store = config, EventHubStore(max_events=config.max_events)
        # why: RLock allows watch() to call _rest() while holding the daemon lock.
        self._lock, self._stop_event, self._started = threading.RLock(), threading.Event(), False
        self._paths: list[Path] = []
        self._servers: list[UnixHubServer] = []
        self._server_threads: list[threading.Thread] = []
        self._rest_clients: dict[str, Any] = {}
        self._watchers: dict[tuple[str, int], tuple[Any, threading.Thread]] = {}
        self._webhook: Any | None = None

    def _rest(self, repo: str) -> Any:
        with self._lock:
            if repo not in self._rest_clients:
                owner, name = _split_repo(repo)
                factory = self._config.rest_client_factory
                self._rest_clients[repo] = factory(owner, name) if factory else RestClient(owner, name)
            return self._rest_clients[repo]

    def _on_webhook_event(self, event: WebhookEvent) -> None:
        pr_num = event.number if event.event_type == "pull_request" else None
        self.store.append_event(
            EventInput("webhook", event.event_type, event.repo, pr_num, event.to_summary(), event.occurred_at)
        )

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._stop_event.clear()
            paths = [Path(p).expanduser() for p in (self._config.read_socket, self._config.ctl_socket)]
            for path in paths:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.unlink(missing_ok=True)
            servers = [
                UnixHubServer(str(paths[0]), self, read_only=True),
                UnixHubServer(str(paths[1]), self, read_only=False),
            ]
            os.chmod(paths[1], 0o600)
            threads = [
                threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True) for s in servers
            ]
            for thread in threads:
                thread.start()
            self._paths, self._servers, self._server_threads, self._started = paths, servers, threads, True
        self._post_start()

    def _sweep_stale_subscriptions(self) -> None:
        try:
            owner, name = _split_repo(self._config.repo)
            factory = self._config.subscription_manager_factory
            mgr = factory(owner, name) if factory else PrSubscriptionManager(owner, name)
            prefix = f"https://github.com/{owner}/{name}/pull/"
            subs = mgr.list_subscriptions()
        except (PrEventsError, ValueError):
            logger.warning("event_hub_sweep_error repo=%s", self._config.repo)
            return
        for sub in subs:
            if not sub.resource_url.startswith(prefix):
                continue
            try:
                mgr.delete_subscription(sub.id)
            except PrEventsError:
                logger.warning("event_hub_sweep_delete_error repo=%s sub_id=%s", self._config.repo, sub.id)

    def _post_start(self) -> None:
        if self._config.sweep_stale_subscriptions:
            self._sweep_stale_subscriptions()
        if not self._config.enable_webhook:
            return
        factory, interval = self._config.webhook_forwarder_factory, self._config.webhook_fallback_interval
        cfg = WebhookForwarderConfig(fallback_interval=interval)
        with self._lock:
            if not self._started or self._stop_event.is_set():
                return
            webhook = (
                factory(self._config.repo, self._on_webhook_event, self._refresh_open_prs, interval)
                if factory
                else WebhookForwarder(self._config.repo, self._on_webhook_event, self._refresh_open_prs, cfg)
            )
            self._webhook = webhook
            webhook.start()

    def request_stop(self) -> None:
        self._stop_event.set()

    def wait_until_stopped(self) -> None:
        self._stop_event.wait()

    def health(self) -> dict[str, Any]:
        with self._lock:
            watched, webhook = [{"repo": r, "pr": n} for r, n in sorted(self._watchers)], self._webhook
        return self.store.health_summary(
            {"watched_prs": watched, "webhook": webhook.status() if webhook else {"mode": "disabled"}}
        )

    def update_board(self, repo: str, snapshot: Mapping[str, Any]) -> dict[str, Any]:
        stored = self.store.update_board_snapshot(repo, snapshot)
        self.store.append_event(EventInput("control", "board.updated", repo))
        return {"updated": True, "repo": repo, "updated_at": stored.updated_at}

    def _refresh_pr(self, repo: str, pr_number: int) -> PrSnapshot:
        client = self._rest(repo)
        pr_raw = client.get_pr(pr_number).data
        pr = dict(pr_raw) if isinstance(pr_raw, Mapping) else {}
        sha = pr["head"].get("sha") if isinstance(pr.get("head"), Mapping) else None
        checks_raw = client.get_check_runs(sha).data if isinstance(sha, str) and sha else {}
        checks = checks_raw.get("check_runs", []) if isinstance(checks_raw, Mapping) else []
        reviews, files = client.get_pr_reviews(pr_number).data, client.get_pr_files(pr_number).data
        return self.store.update_pr_snapshot(
            PrSnapshot(
                repo,
                pr_number,
                pr,
                checks if isinstance(checks, list) else [],
                reviews if isinstance(reviews, list) else [],
                files if isinstance(files, list) else [],
            )
        )

    def _refresh_open_prs(self, repo: str) -> None:
        client = self._rest(repo)
        open_raw = client.list_open_prs().data
        prs = [i for i in open_raw if isinstance(i, Mapping)] if isinstance(open_raw, list) else []
        files_by_pr = {
            pr["number"]: [dict(f) for f in rf if isinstance(f, Mapping)] if isinstance(rf, list) else []
            for pr in prs
            if _is_int(pr.get("number"))
            for rf in (client.get_pr_files(pr["number"]).data,)
        }
        self.store.update_open_prs(repo, prs, files_by_pr=files_by_pr)

    def refresh(self, repo: str | None = None, pr_number: int | None = None) -> dict[str, Any]:
        target = repo or self._config.repo
        try:
            self._refresh_pr(target, pr_number) if pr_number is not None else self._refresh_open_prs(target)
        except RestClientError as exc:
            logger.warning("event_hub_refresh_error repo=%s pr=%s status=%s", target, pr_number, exc.status)
            return {"refreshed": False, "repo": target, "pr": pr_number, "error": exc.message}
        return {"refreshed": True, "repo": target, "pr": pr_number}

    def _watch_loop(self, repo: str, pr_number: int, stream: Any) -> None:
        try:
            for event in stream.iter_events():
                if self._stop_event.is_set():
                    break
                closed = False
                try:
                    pr = self._refresh_pr(repo, pr_number).pr
                    closed = str(pr.get("state", "")).lower() == "closed" or bool(
                        pr.get("merged") or pr.get("merged_at")
                    )
                except RestClientError as exc:
                    logger.warning("event_hub_pr_refresh_error repo=%s pr=%s status=%s", repo, pr_number, exc.status)
                summary = {"event_id": event.event_id, "conclusion": event.conclusion}
                self.store.append_event(
                    EventInput("pr_stream", event.event_type, repo, pr_number, summary, event.occurred_at)
                )
                if closed:
                    self.unwatch(repo, pr_number)
                    break
        except PrEventsError:
            logger.warning("event_hub_stream_error repo=%s pr=%s", repo, pr_number)
        finally:
            try:
                stream.close()
            except PrEventsError:
                logger.warning("event_hub_stream_close_error repo=%s pr=%s", repo, pr_number)
            with self._lock:
                entry = self._watchers.get((repo, pr_number))
                if entry is not None and entry[0] is stream:
                    self._watchers.pop((repo, pr_number), None)

    def watch(self, repo: str, pr_number: int) -> dict[str, Any]:
        key = (repo, pr_number)
        with self._lock:
            if not self._started or self._stop_event.is_set():
                return {"watching": False, "repo": repo, "pr": pr_number, "already_watching": False}
            if key in self._watchers:
                return {"watching": True, "repo": repo, "pr": pr_number, "already_watching": True}
            owner, name = _split_repo(repo)
            client, factory, interval = self._rest(repo), self._config.pr_stream_factory, self._config.fallback_interval
            stream = (
                factory(owner, name, pr_number, client, interval)
                if factory
                else PrEventStream(owner, name, pr_number, client, EventStreamConfig(fallback_interval=interval))
            )
            thread = threading.Thread(target=self._watch_loop, args=(repo, pr_number, stream), daemon=True)
            self._watchers[key] = (stream, thread)
        try:
            self._refresh_pr(repo, pr_number)
        except RestClientError as exc:
            logger.warning("event_hub_initial_refresh_error repo=%s pr=%s status=%s", repo, pr_number, exc.status)
        with self._lock:
            active = self._started and not self._stop_event.is_set() and self._watchers.get(key) == (stream, thread)
            if active:
                thread.start()
            elif self._watchers.get(key) == (stream, thread):
                self._watchers.pop(key, None)
        if not active:
            try:
                stream.close()
            except PrEventsError:
                logger.warning("event_hub_stream_close_error repo=%s pr=%s", repo, pr_number)
            return {"watching": False, "repo": repo, "pr": pr_number, "already_watching": False}
        return {"watching": True, "repo": repo, "pr": pr_number, "already_watching": False}

    def unwatch(self, repo: str, pr_number: int) -> dict[str, Any]:
        with self._lock:
            entry = self._watchers.pop((repo, pr_number), None)
        if entry is None:
            return {"unwatched": False, "repo": repo, "pr": pr_number}
        _close_watcher(*entry)
        return {"unwatched": True, "repo": repo, "pr": pr_number}

    def stop(self) -> None:
        with self._lock:
            if not self._started:
                self._stop_event.set()
                return
            self._started = False
            watchers, webhook = list(self._watchers.values()), self._webhook
            servers, threads, paths = list(self._servers), list(self._server_threads), list(self._paths)
            self._watchers.clear()
            self._webhook, self._servers, self._server_threads, self._paths = None, [], [], []
        self.store.mark_closed()
        try:
            if webhook is not None:
                webhook.stop()
            for stream, thread in watchers:
                _close_watcher(stream, thread)
            for srv in servers:
                srv.shutdown()
                srv.server_close()
            for thread in threads:
                if thread.is_alive():
                    thread.join(timeout=3.0)
            for path in paths:
                path.unlink(missing_ok=True)
        finally:
            self._stop_event.set()
