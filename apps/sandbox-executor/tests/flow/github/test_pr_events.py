from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Iterator
from typing import Any

import pytest
from sandbox_executor.flow.github.pr_events import (
    PR_EVENT_TYPES,
    EventStreamConfig,
    PrEvent,
    PrEventsError,
    PrEventStream,
    PrSubscriptionManager,
    SubscriptionRunnerConfig,
)
from sandbox_executor.flow.github.rest_client import RestClient, RestClientConfig, RestClientError, RestResponse

SENTINEL_TOKEN = "ghp_TESTSENTINEL999999"
AUTH_HEADER = f"Authorization: Bearer {SENTINEL_TOKEN}"
RAW_BODY_MARKER = "RAW_EVENT_PAYLOAD_BODY_MARKER_9911"
PR_URL = "https://github.com/octo/demo/pull/42"
NOW_TS = 1_700_000_000.0


class FakePopen:
    def __init__(
        self,
        stderr_lines: list[str],
        stdout_lines: list[str],
        timeline: list[str] | None = None,
        *,
        timeout_on_first_wait: bool = False,
    ) -> None:
        self._stderr_lines, self._stdout_lines, self._timeline = stderr_lines, stdout_lines, timeline
        self._timeout_on_first_wait = timeout_on_first_wait
        self.terminated = self.killed = self.waited = False
        self.wait_calls = 0
        self._returncode: int | None = None

    @property
    def stderr(self) -> Iterator[str]:
        for line in self._stderr_lines:
            if self._timeline is not None:
                self._timeline.append(f"stderr:{line.strip()}")
            yield line

    @property
    def stdout(self) -> Iterator[str]:
        for line in self._stdout_lines:
            if self._timeline is not None:
                self._timeline.append("stdout:line")
            yield line

    def poll(self) -> int | None:
        return self._returncode

    def terminate(self) -> None:
        self.terminated = True
        if not self._timeout_on_first_wait:
            self._returncode = 0

    def kill(self) -> None:
        self.killed, self._returncode = True, -9

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls += 1
        if self._timeout_on_first_wait and self.wait_calls == 1:
            raise subprocess.TimeoutExpired(["gh"], timeout or 5.0)
        self.waited, self._returncode = True, 0
        return 0


class StubRestClient(RestClient):
    def __init__(self, responses: list[RestResponse | BaseException], timeline: list[str] | None = None) -> None:
        super().__init__("octo", "demo", config=RestClientConfig(which=lambda _n: "/usr/bin/gh"))
        self._responses, self._timeline = list(responses), timeline
        self.get_pr_calls: list[int] = []

    def get_pr(self, number: int) -> RestResponse:
        self.get_pr_calls.append(number)
        if self._timeline is not None:
            self._timeline.append(f"rest:get_pr:{number}")
        item = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
        if isinstance(item, BaseException):
            raise item
        return item


def _sub_payload(
    sub_id: str,
    url: str = PR_URL,
    types: tuple[str, ...] = PR_EVENT_TYPES,
    expires_at: str | None = "2099-01-01T00:00:00Z",
) -> dict[str, Any]:
    return {"id": sub_id, "resourceUrl": url, "eventTypes": list(types), "expiresAt": expires_at}


def _make_run_stub(handlers: list[subprocess.CompletedProcess[str]]) -> tuple[Any, list[list[str]]]:
    calls: list[list[str]] = []
    queue = list(handlers)

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return queue.pop(0)

    return fake_run, calls


def _stream_cfg(popen: Any, run: Any, **overrides: Any) -> EventStreamConfig:
    defaults: dict[str, Any] = {
        "popen": popen,
        "run": run,
        "sleep": lambda _d: None,
        "clock": lambda: 100.0,
        "which": lambda _n: "/usr/bin/gh",
        "subscription_clock": lambda: NOW_TS,
    }
    defaults.update(overrides)
    return EventStreamConfig(**defaults)


def test_subscription_manager_reuses_active_matching_subscription():
    run_stub, calls = _make_run_stub(
        [subprocess.CompletedProcess([], 0, json.dumps([_sub_payload("sub-existing")]), "")]
    )
    mgr = PrSubscriptionManager(
        "octo",
        "demo",
        run=run_stub,
        config=SubscriptionRunnerConfig(which=lambda _n: "/usr/bin/gh", clock=lambda: NOW_TS),
    )

    sub = mgr.ensure_subscription(42)

    assert sub.id == "sub-existing"
    assert calls == [["gh", "event", "subscription", "list", "--json", "id,resourceUrl,eventTypes,expiresAt"]]


@pytest.mark.parametrize(
    "existing_list",
    [
        [],
        [_sub_payload("sub-partial", types=PR_EVENT_TYPES[:3])],
        [_sub_payload("sub-expired", expires_at="2020-01-01T00:00:00Z")],
    ],
)
def test_subscription_manager_creates_subscription_when_missing_incomplete_or_expired(
    existing_list: list[dict[str, Any]],
):
    run_stub, calls = _make_run_stub(
        [
            subprocess.CompletedProcess([], 0, json.dumps(existing_list), ""),
            subprocess.CompletedProcess([], 0, json.dumps(_sub_payload("sub-new")), ""),
        ]
    )
    mgr = PrSubscriptionManager(
        "octo",
        "demo",
        run=run_stub,
        config=SubscriptionRunnerConfig(which=lambda _n: "/usr/bin/gh", clock=lambda: NOW_TS),
    )

    sub = mgr.ensure_subscription(42)

    assert sub.id == "sub-new"
    assert len(calls) == 2
    assert calls[1] == [
        "gh",
        "event",
        "subscription",
        "create",
        "--resource",
        PR_URL,
        "--event",
        ",".join(PR_EVENT_TYPES),
        "--json",
        "id,resourceUrl,eventTypes,expiresAt",
    ]


def test_subscription_manager_delete_and_error_redaction():
    run_stub, calls = _make_run_stub(
        [
            subprocess.CompletedProcess([], 0, "", ""),
            subprocess.CompletedProcess([], 1, "", f"failed {AUTH_HEADER} {SENTINEL_TOKEN}"),
        ]
    )
    mgr = PrSubscriptionManager(
        "octo", "demo", run=run_stub, config=SubscriptionRunnerConfig(which=lambda _n: "/usr/bin/gh")
    )

    mgr.delete_subscription("sub-1")
    assert calls[0] == ["gh", "event", "subscription", "delete", "sub-1"]

    with pytest.raises(PrEventsError) as exc_info:
        mgr.list_subscriptions()
    assert SENTINEL_TOKEN not in exc_info.value.message
    assert AUTH_HEADER not in exc_info.value.message


def test_stream_enforces_attach_then_read_and_yields_typed_events_skipping_malformed(caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.DEBUG)
    timeline: list[str] = []
    valid_event = {
        "type": "com.github.pull_request.review.submitted.v1",
        "id": "evt-1",
        "time": "2026-12-20T10:00:00Z",
        "data": {"number": 42, "api_url": "https://api.github.com/repos/octo/demo/pulls/42", "body": RAW_BODY_MARKER},
    }
    check_event = {
        "type": "com.github.pull_request.check_suite.status.changed.v1",
        "id": "evt-2",
        "conclusion": "success",
        "data": {"url": "https://api.github.com/repos/octo/demo/check-suites/9", "raw": SENTINEL_TOKEN},
    }
    proc = FakePopen(
        stderr_lines=["connecting...\n", "Attached to subscription sub-1\n"],
        stdout_lines=[
            "\n",
            f"not-json {RAW_BODY_MARKER} {SENTINEL_TOKEN}\n",
            "[]\n",
            json.dumps({"type": "missing-id"}) + "\n",
            json.dumps(valid_event) + "\n",
            json.dumps(check_event) + "\n",
        ],
        timeline=timeline,
    )
    run_stub, run_calls = _make_run_stub(
        [
            subprocess.CompletedProcess([], 0, json.dumps([_sub_payload("sub-1")]), ""),
            subprocess.CompletedProcess([], 0, "", ""),
        ]
    )
    rest = StubRestClient(
        [RestResponse(200, {"state": "open", "body": RAW_BODY_MARKER}, '"e1"', False)], timeline=timeline
    )
    popen_calls: list[list[str]] = []

    def fake_popen(argv: list[str], **_kwargs: Any) -> FakePopen:
        popen_calls.append(list(argv))
        return proc

    stream = PrEventStream("octo", "demo", 42, rest, config=_stream_cfg(fake_popen, run_stub, max_reconnects=0))
    events = list(stream.iter_events())
    stream.close()

    assert popen_calls == [["gh", "event", "listen", "--subscription", "sub-1", "--follow"]]
    assert timeline.index("stderr:Attached to subscription sub-1") < timeline.index("rest:get_pr:42")
    assert events == [
        PrEvent(
            "com.github.pull_request.review.submitted.v1",
            "evt-1",
            42,
            "https://api.github.com/repos/octo/demo/pulls/42",
            None,
            "2026-12-20T10:00:00Z",
        ),
        PrEvent(
            "com.github.pull_request.check_suite.status.changed.v1",
            "evt-2",
            42,
            "https://api.github.com/repos/octo/demo/check-suites/9",
            "success",
            None,
        ),
    ]
    assert run_calls[-1] == ["gh", "event", "subscription", "delete", "sub-1"]
    assert RAW_BODY_MARKER not in caplog.text
    assert SENTINEL_TOKEN not in caplog.text
    assert AUTH_HEADER not in caplog.text


def test_stream_reconnects_with_bounded_backoff_and_slow_etag_fallback():
    now, sleeps = [0.0], []
    procs = [
        FakePopen(["Listening on stream\n"], []),
        FakePopen(["Listening on stream\n"], []),
        FakePopen(["Listening on stream\n"], []),
        FakePopen(
            ["Custom READY\n"],
            [json.dumps({"type": "com.github.pull_request.comment.created.v1", "id": "evt-9"}) + "\n"],
        ),
    ]
    run_stub, _ = _make_run_stub([subprocess.CompletedProcess([], 0, json.dumps([_sub_payload("sub-2")]), "")])
    rest = StubRestClient(
        [
            RestResponse(200, {"state": "open"}, '"e1"', False),
            RestResponse(304, {"state": "open"}, '"e1"', True),
            RestResponse(304, {"state": "open"}, '"e1"', True),
        ]
    )

    def fake_sleep(delay: float) -> None:
        sleeps.append(delay)
        now[0] += 65.0

    cfg = _stream_cfg(
        lambda _argv, **_kw: procs.pop(0),
        run_stub,
        sleep=fake_sleep,
        clock=lambda: now[0],
        is_attached=lambda line: "listening" in line.lower() or "READY" in line,
        initial_backoff=1.0,
        max_backoff=3.0,
        fallback_interval=60.0,
        max_reconnects=3,
    )
    events = list(PrEventStream("octo", "demo", 42, rest, config=cfg).iter_events())

    assert sleeps == [1.0, 2.0, 3.0]
    assert len(rest.get_pr_calls) >= 3
    assert [e.event_id for e in events] == ["evt-9"]


def test_stream_deletes_subscription_once_on_merge_via_state_event_and_no_duplicate_on_close():
    state_event = json.dumps({"type": "com.github.pull_request.state.changed.v1", "id": "evt-merge"}) + "\n"
    proc = FakePopen(["Attached\n"], [state_event])
    run_stub, run_calls = _make_run_stub(
        [
            subprocess.CompletedProcess([], 0, json.dumps([_sub_payload("sub-merge")]), ""),
            subprocess.CompletedProcess([], 0, "", ""),
        ]
    )
    rest = StubRestClient(
        [
            RestResponse(200, {"state": "open", "merged": False}, '"e1"', False),
            RestResponse(200, {"state": "closed", "merged": True}, '"e2"', False),
        ]
    )
    stream = PrEventStream("octo", "demo", 42, rest, config=_stream_cfg(lambda _a, **_k: proc, run_stub))

    events = list(stream.iter_events())
    stream.close()

    assert [e.event_id for e in events] == ["evt-merge"]
    delete_calls = [c for c in run_calls if c[:4] == ["gh", "event", "subscription", "delete"]]
    assert delete_calls == [["gh", "event", "subscription", "delete", "sub-merge"]]


def test_stream_deletes_subscription_once_when_fallback_detects_closed_pr():
    now = [0.0]
    proc = FakePopen(["Attached\n"], [])
    run_stub, run_calls = _make_run_stub(
        [
            subprocess.CompletedProcess([], 0, json.dumps([_sub_payload("sub-fb")]), ""),
            subprocess.CompletedProcess([], 0, "", ""),
        ]
    )
    rest = StubRestClient(
        [RestResponse(200, {"state": "open"}, '"e1"', False), RestResponse(200, {"state": "closed"}, '"e2"', False)]
    )

    def advancing_clock() -> float:
        now[0] += 70.0
        return now[0]

    cfg = _stream_cfg(lambda _a, **_k: proc, run_stub, clock=advancing_clock, fallback_interval=60.0)
    stream = PrEventStream("octo", "demo", 42, rest, config=cfg)

    events = list(stream.iter_events())
    stream.close()

    assert events == []
    delete_calls = [c for c in run_calls if c[:4] == ["gh", "event", "subscription", "delete"]]
    assert delete_calls == [["gh", "event", "subscription", "delete", "sub-fb"]]


def test_subscription_manager_leading_blank_stderr_line_preserves_detail():
    run_stub, _ = _make_run_stub([subprocess.CompletedProcess([], 1, "", "\n\nreal sub error\nmore")])
    mgr = PrSubscriptionManager(
        "octo", "demo", run=run_stub, config=SubscriptionRunnerConfig(which=lambda _n: "/usr/bin/gh")
    )
    with pytest.raises(PrEventsError, match="real sub error"):
        mgr.list_subscriptions()


def test_stream_terminates_process_and_keeps_baseline_pending_on_rest_error():
    proc = FakePopen(["Attached\n"], [])
    run_stub, _ = _make_run_stub([subprocess.CompletedProcess([], 0, json.dumps([_sub_payload("sub-err")]), "")])
    rest = StubRestClient([RestClientError("repos/octo/demo/pulls/42", 500, "boom")])
    stream = PrEventStream("octo", "demo", 42, rest, config=_stream_cfg(lambda _a, **_k: proc, run_stub))

    with pytest.raises(RestClientError):
        list(stream.iter_events())

    assert proc.terminated is True
    assert proc.waited is True
    assert stream._baseline_done is False


def test_stream_terminates_process_on_early_break_and_escalates_kill_on_timeout():
    evt = json.dumps({"type": "com.github.pull_request.comment.created.v1", "id": "evt-1"}) + "\n"
    proc = FakePopen(["Attached\n"], [evt, evt], timeout_on_first_wait=True)
    run_stub, _ = _make_run_stub([subprocess.CompletedProcess([], 0, json.dumps([_sub_payload("sub-brk")]), "")])
    rest = StubRestClient([RestResponse(200, {"state": "open"}, '"e1"', False)])
    stream = PrEventStream("octo", "demo", 42, rest, config=_stream_cfg(lambda _a, **_k: proc, run_stub))

    gen = stream.iter_events()
    first = next(gen)
    gen.close()

    assert first.event_id == "evt-1"
    assert proc.terminated is True
    assert proc.killed is True
    assert proc.wait_calls == 2
