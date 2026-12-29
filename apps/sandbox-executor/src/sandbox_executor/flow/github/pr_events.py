from __future__ import annotations

import json
import logging
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.flow.github.rest_client import RestClient, RestClientError, RunCallable, _sanitize_error_text

logger = logging.getLogger(__name__)

PR_EVENT_TYPES: tuple[str, ...] = (
    "com.github.pull_request.review.submitted.v1",
    "com.github.pull_request.comment.created.v1",
    "com.github.pull_request.state.changed.v1",
    "com.github.pull_request.head.changed.v1",
    "com.github.pull_request.merge_conflict.v1",
    "com.github.pull_request.check_suite.status.changed.v1",
)

_STATE_CHANGED_EVENT = "com.github.pull_request.state.changed.v1"
_SUBSCRIPTION_FIELDS = "id,resourceUrl,eventTypes,expiresAt"
_SUB_CMD = ("gh", "event", "subscription")

PopenCallable = Callable[..., Any]


def default_is_attached(line: str) -> bool:
    lowered = line.lower()
    return "attached" in lowered or "listening" in lowered


class PrEventsError(RuntimeError):
    def __init__(self, message: str) -> None:
        self.message = _sanitize_error_text(message)
        super().__init__(self.message)


@dataclass(frozen=True)
class PrEvent:
    event_type: str
    event_id: str
    pr_number: int
    api_url: str | None = None
    conclusion: str | None = None
    occurred_at: str | None = None


@dataclass(frozen=True)
class PrSubscription:
    id: str
    resource_url: str
    event_types: tuple[str, ...]
    expires_at: str | None = None


@dataclass(frozen=True)
class SubscriptionRunnerConfig:
    which: Callable[[str], str | None] | None = shutil.which
    env: Mapping[str, str] | None = None
    cwd: str | None = None
    timeout: float = 30.0
    clock: Callable[[], float] = time.time


@dataclass(frozen=True)
class EventStreamConfig:
    popen: PopenCallable = subprocess.Popen
    run: RunCallable = subprocess.run
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    is_attached: Callable[[str], bool] = default_is_attached
    initial_backoff: float = 1.0
    max_backoff: float = 30.0
    fallback_interval: float = 60.0
    max_reconnects: int | None = None
    which: Callable[[str], str | None] | None = shutil.which
    env: Mapping[str, str] | None = None
    cwd: str | None = None
    timeout: float = 30.0
    subscription_clock: Callable[[], float] = time.time


def _is_subscription_active(expires_at: str | None, now: float) -> bool:
    if not expires_at:
        return True
    try:
        parsed = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    return (parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)).timestamp() > now


def _first_str(*values: Any) -> str | None:
    for value in values:
        if isinstance(value, str) and value:
            return value
    return None


def _parse_json(stdout: str, action: str) -> Any:
    try:
        return json.loads(stdout)
    except json.JSONDecodeError as exc:
        logger.warning("pr_sub_error action=%s category=invalid_json", action)
        raise PrEventsError(f"invalid JSON from gh event subscription {action}") from exc


def _parse_subscription(raw: Any) -> PrSubscription:
    if not isinstance(raw, Mapping):
        raise PrEventsError("invalid subscription record")
    sub_id = _first_str(raw.get("id"))
    resource_url = _first_str(raw.get("resourceUrl"), raw.get("resource_url"))
    if sub_id is None or resource_url is None:
        raise PrEventsError("subscription record missing id or resourceUrl")
    raw_types = raw.get("eventTypes") if "eventTypes" in raw else raw.get("event_types")
    event_types = tuple(item for item in raw_types if isinstance(item, str)) if isinstance(raw_types, list) else ()
    expires_at = _first_str(raw.get("expiresAt"), raw.get("expires_at"))
    return PrSubscription(id=sub_id, resource_url=resource_url, event_types=event_types, expires_at=expires_at)


def _extract_pr_number(payload: Mapping[str, Any], data: Mapping[str, Any], default_pr_number: int) -> int:
    for candidate in (payload.get("pr_number"), data.get("pr_number"), data.get("number")):
        if isinstance(candidate, int) and not isinstance(candidate, bool):
            return candidate
    return default_pr_number


def _parse_pr_event(line: str, default_pr_number: int) -> PrEvent | None:
    stripped = line.strip()
    if not stripped:
        return None
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        logger.warning("pr_event_skipped pr=%s category=malformed_json", default_pr_number)
        return None
    if not isinstance(payload, Mapping):
        logger.warning("pr_event_skipped pr=%s category=non_object_json", default_pr_number)
        return None
    event_type = _first_str(payload.get("type"), payload.get("event_type"))
    event_id = _first_str(payload.get("id"), payload.get("event_id"))
    if event_type is None or event_id is None:
        logger.warning("pr_event_skipped pr=%s category=missing_metadata", default_pr_number)
        return None
    data: Mapping[str, Any] = payload["data"] if isinstance(payload.get("data"), Mapping) else {}
    return PrEvent(
        event_type=event_type,
        event_id=event_id,
        pr_number=_extract_pr_number(payload, data, default_pr_number),
        api_url=_first_str(payload.get("api_url"), data.get("api_url"), data.get("url")),
        conclusion=_first_str(payload.get("conclusion"), data.get("conclusion")),
        occurred_at=_first_str(payload.get("time"), payload.get("occurred_at")),
    )


def _is_pr_closed_or_merged(payload: Any) -> bool:
    if not isinstance(payload, Mapping):
        return False
    return str(payload.get("state", "")).lower() == "closed" or bool(payload.get("merged") or payload.get("merged_at"))


class PrSubscriptionManager:
    def __init__(
        self, owner: str, repo: str, run: RunCallable = subprocess.run, config: SubscriptionRunnerConfig | None = None
    ) -> None:
        self._owner, self._repo, self._run, self._config = owner, repo, run, config or SubscriptionRunnerConfig()

    def pr_resource_url(self, pr_number: int) -> str:
        return f"https://github.com/{self._owner}/{self._repo}/pull/{pr_number}"

    def _run_gh(self, argv: Sequence[str], action: str) -> str:
        cfg = self._config
        if cfg.which is not None and cfg.which("gh") is None:
            logger.warning("pr_sub_error action=%s category=gh_missing", action)
            raise PrEventsError("gh CLI not found")
        try:
            result = self._run(
                list(argv), capture_output=True, text=True, check=False, timeout=cfg.timeout, cwd=cfg.cwd, env=cfg.env
            )
        except subprocess.TimeoutExpired as exc:
            logger.warning("pr_sub_error action=%s category=timeout", action)
            raise PrEventsError(f"gh event subscription {action} timed out") from exc
        except OSError as exc:
            logger.warning("pr_sub_error action=%s category=os_error", action)
            raise PrEventsError(f"gh event subscription {action} failed: {exc}") from exc
        if result.returncode != 0:
            logger.warning("pr_sub_error action=%s category=command_error status=%s", action, result.returncode)
            stderr = (result.stderr or "").strip()
            detail = stderr.splitlines()[0] if stderr else f"exit {result.returncode}"
            raise PrEventsError(f"gh event subscription {action} failed: {detail}")
        return result.stdout or ""

    def list_subscriptions(self) -> list[PrSubscription]:
        parsed = _parse_json(self._run_gh([*_SUB_CMD, "list", "--json", _SUBSCRIPTION_FIELDS], "list"), "list")
        if not isinstance(parsed, list):
            raise PrEventsError("expected list from gh event subscription list")
        return [_parse_subscription(item) for item in parsed]

    def ensure_subscription(self, pr_number: int) -> PrSubscription:
        target_url = self.pr_resource_url(pr_number)
        required, now = set(PR_EVENT_TYPES), self._config.clock()
        for sub in self.list_subscriptions():
            if (
                sub.resource_url.rstrip("/") == target_url
                and required.issubset(sub.event_types)
                and _is_subscription_active(sub.expires_at, now)
            ):
                logger.debug("pr_sub_ready pr=%s sub=%s reused=True", pr_number, sub.id)
                return sub
        events_arg = ",".join(PR_EVENT_TYPES)
        argv = [*_SUB_CMD, "create", "--resource", target_url, "--event", events_arg, "--json", _SUBSCRIPTION_FIELDS]
        created = _parse_subscription(_parse_json(self._run_gh(argv, "create"), "create"))
        logger.debug("pr_sub_ready pr=%s sub=%s reused=False", pr_number, created.id)
        return created

    def delete_subscription(self, subscription_id: str) -> None:
        self._run_gh([*_SUB_CMD, "delete", subscription_id], "delete")
        logger.debug("pr_sub_deleted sub=%s", subscription_id)


class PrEventStream:
    def __init__(
        self, owner: str, repo: str, pr_number: int, rest_client: RestClient, config: EventStreamConfig | None = None
    ) -> None:
        self._pr_number, self._rest_client = pr_number, rest_client
        cfg = config or EventStreamConfig()
        self._config = cfg
        sub_cfg = SubscriptionRunnerConfig(
            which=cfg.which, env=cfg.env, cwd=cfg.cwd, timeout=cfg.timeout, clock=cfg.subscription_clock
        )
        self._manager = PrSubscriptionManager(owner=owner, repo=repo, run=cfg.run, config=sub_cfg)
        self._subscription_id: str | None = None
        self._process: Any | None = None
        self._closed = self._deleted = self._baseline_done = False
        self._last_fallback_at: float | None = None

    @property
    def subscription_id(self) -> str | None:
        return self._subscription_id

    def _spawn_listener(self, subscription_id: str) -> Any:
        cfg = self._config
        if cfg.which is not None and cfg.which("gh") is None:
            logger.warning("pr_stream_error pr=%s category=gh_missing", self._pr_number)
            raise PrEventsError("gh CLI not found")
        argv = ["gh", "event", "listen", "--subscription", subscription_id, "--follow"]
        try:
            return cfg.popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=cfg.cwd, env=cfg.env)
        except OSError as exc:
            logger.warning("pr_stream_error pr=%s sub=%s category=spawn_error", self._pr_number, subscription_id)
            raise PrEventsError(f"gh event listen failed to start: {exc}") from exc

    def _wait_for_attach(self, process: Any) -> bool:
        for line in getattr(process, "stderr", None) or ():
            if self._config.is_attached(line):
                logger.debug("pr_stream_attached pr=%s sub=%s", self._pr_number, self._subscription_id)
                return True
        return False

    def _terminate_process(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        try:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5.0)
        except (OSError, subprocess.TimeoutExpired):
            logger.warning("pr_stream_error pr=%s category=teardown_error", self._pr_number)

    def _check_pr_closed(self) -> bool:
        resp = self._rest_client.get(f"pulls/{self._pr_number}")
        self._last_fallback_at = self._config.clock()
        logger.debug("pr_rest_check pr=%s status=%s cached=%s", self._pr_number, resp.status, resp.not_modified)
        return _is_pr_closed_or_merged(resp.data)

    def _maybe_run_fallback(self) -> bool:
        last = self._last_fallback_at
        if last is not None and (self._config.clock() - last) < self._config.fallback_interval:
            return False
        try:
            return self._check_pr_closed()
        except RestClientError as exc:
            logger.warning("pr_fallback_error pr=%s status=%s category=rest_error", self._pr_number, exc.status)
            return False

    def _iter_connection(self, subscription_id: str) -> Iterator[PrEvent]:
        self._process = self._spawn_listener(subscription_id)
        try:
            if not self._wait_for_attach(self._process):
                return
            if not self._baseline_done:
                closed = self._check_pr_closed()
                self._baseline_done = True
                if closed:
                    self.close()
                    return
            for line in getattr(self._process, "stdout", None) or ():
                if self._closed:
                    return
                event = _parse_pr_event(line, self._pr_number)
                if event is None:
                    continue
                logger.debug("pr_event_received pr=%s type=%s id=%s", event.pr_number, event.event_type, event.event_id)
                yield event
                if event.event_type == _STATE_CHANGED_EVENT and self._check_pr_closed():
                    self.close()
                    return
        finally:
            self._terminate_process()

    def close(self) -> None:
        self._closed = True
        self._terminate_process()
        if self._subscription_id is not None and not self._deleted:
            self._deleted = True
            self._manager.delete_subscription(self._subscription_id)

    def iter_events(self) -> Iterator[PrEvent]:
        if self._closed:
            return
        sub = self._manager.ensure_subscription(self._pr_number)
        self._subscription_id = sub.id
        reconnects, backoff_attempt = 0, 0
        while not self._closed:
            received = False
            for event in self._iter_connection(sub.id):
                received = True
                yield event
            if self._closed or self._maybe_run_fallback():
                self.close()
                return
            if self._config.max_reconnects is not None and reconnects >= self._config.max_reconnects:
                return
            backoff_attempt = 0 if received else backoff_attempt
            delay = min(self._config.max_backoff, self._config.initial_backoff * (2**backoff_attempt))
            backoff_attempt, reconnects = backoff_attempt + 1, reconnects + 1
            logger.debug("pr_reconnect pr=%s sub=%s n=%s delay=%s", self._pr_number, sub.id, reconnects, delay)
            self._config.sleep(delay)
