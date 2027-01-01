from __future__ import annotations

import json
import math
import queue
import subprocess
import sys
import threading
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli import build_parser
from sandbox_executor.cli.commands.watch_slots_board_reads import BoardReadSchedule
from sandbox_executor.cli.commands.watch_slots_time import seams_measuring_slot_time
from sandbox_executor.orchestration.event_hub_client import EventHubClientError
from sandbox_executor.orchestration.github_budget import BACKOFF_CAUSE, DEFAULT_RESERVE_CALLS, GitHubRequestBudget
from sandbox_executor.orchestration.project_board_rest import RestBoardResult, read_project_board_rest
from sandbox_executor.orchestration.slot_card_feed import ProjectCardFeed, project_items_from_gh
from sandbox_executor.orchestration.slot_orchestrator import OrchestratorSeams, SlotOrchestrator
from sandbox_executor.orchestration.watch_slots_sync import BoardListingCache, PushWakeListener

_PROJECT = ("owner", 2)
_REPO = "owner/repo"
_STATUS_FIELD_ID = 77
_FIELDS_JSON = json.dumps([{"id": _STATUS_FIELD_ID, "name": "Status"}])
_REST_FIELDS_CALL = ["gh", "api", "/orgs/owner/projectsV2/2/fields"]
_REST_ITEMS_CALL = ["gh", "api", "--paginate", f"/orgs/owner/projectsV2/2/items?per_page=100&fields={_STATUS_FIELD_ID}"]


def _rest_item(number: int, status: str = "Ready") -> dict[str, Any]:
    return {
        "id": 1000 + number,
        "content_type": "Issue",
        "content": {
            "number": number,
            "state": "open",
            "repository": {"full_name": _REPO},
            "body": "",
            "labels": [],
        },
        "fields": [{"id": _STATUS_FIELD_ID, "name": "Status", "value": {"name": {"raw": status}}}],
    }


def _listing_item(number: int, status: str = "Ready") -> dict[str, Any]:
    return {
        "status": status,
        "labels": [],
        "content": {"type": "Issue", "number": number, "repository": _REPO, "body": "", "state": "OPEN"},
    }


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _StandInHub:
    def __init__(self, health: Mapping[str, Any] | None) -> None:
        self.health: Mapping[str, Any] | None = health
        self.stream_queues: list[queue.Queue[dict[str, Any] | None]] = []
        self.stream_opened = threading.Event()
        self.connections = 0

    def call(self, method: str, **params: Any) -> dict[str, Any]:
        del method, params
        if self.health is None:
            raise EventHubClientError("hub unavailable")
        return dict(self.health)

    def stream_events(self, *, since: int, repo: str | None = None) -> Iterator[dict[str, Any]]:
        del since, repo
        event_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.stream_queues.append(event_queue)
        self.connections += 1
        self.stream_opened.set()
        while True:
            item = event_queue.get()
            if item is None:
                return
            yield item

    def disconnect(self) -> None:
        self.stream_opened.clear()
        self.stream_queues[-1].put(None)


def _write_stand_in_gh(tools_dir: Path, state_dir: Path) -> None:
    script = f"""#!{sys.executable}
import json
import sys
from pathlib import Path

state = Path({str(state_dir)!r})
call = ["gh", *sys.argv[1:]]
with (state / "calls.log").open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(call) + "\\n")
cfg = json.loads((state / "gh_config.json").read_text(encoding="utf-8"))
if call == {_REST_FIELDS_CALL!r}:
    if cfg.get("rest_fields_err"):
        sys.stderr.write(cfg["rest_fields_err"])
        sys.exit(1)
    print(cfg.get("rest_fields_out", {_FIELDS_JSON!r}))
    sys.exit(0)
if call == {_REST_ITEMS_CALL!r}:
    if cfg.get("rest_items_err"):
        sys.stderr.write(cfg["rest_items_err"])
        sys.exit(1)
    print(cfg["rest_items_out"])
    sys.exit(0)
if call[:3] == ["gh", "project", "item-list"]:
    print(cfg.get("item_list_out", json.dumps({{"items": []}})))
    sys.exit(0)
if call[:3] == ["gh", "api", "rate_limit"]:
    print(str(cfg.get("graphql_remaining", 5000)))
    sys.exit(0)
sys.exit(1)
"""
    gh_path = tools_dir / "gh"
    gh_path.write_text(script, encoding="utf-8")
    gh_path.chmod(0o755)


def _setup_cli_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gh_config: dict[str, Any]
) -> tuple[Path, Path]:
    work = tmp_path / "work"
    intent_dir = work / "intents"
    intent_dir.mkdir(parents=True)
    tools = tmp_path / "tools"
    tools.mkdir()
    state = tmp_path / "gh-state"
    state.mkdir()
    (state / "gh_config.json").write_text(json.dumps(gh_config), encoding="utf-8")
    _write_stand_in_gh(tools, state)
    (work / "slots.json").write_text(
        json.dumps([{"slot_id": "slot-1", "agent": "a", "model": "m", "runner_class": "local", "env_var_names": []}]),
        encoding="utf-8",
    )
    monkeypatch.setenv("PATH", str(tools))
    return work, state


def _run_watch_slots_cli(work: Path, *extra: str) -> int:
    args = build_parser().parse_args(
        [
            "watch-slots",
            "--slot-table",
            str(work / "slots.json"),
            "--card-project",
            "owner/2",
            "--card-repo",
            _REPO,
            "--job-command",
            f"{sys.executable} -c 'import sys; sys.exit(1)'",
            "--intent-dir",
            str(work / "intents"),
            "--target-worktree",
            str(work),
            "--flow-state-dir",
            str(work / "flow-state"),
            "--grace-seconds",
            "0",
            "--json",
            *extra,
        ]
    )
    return int(args._run(args))


def _recorded_calls(state: Path) -> list[list[str]]:
    return [json.loads(line) for line in (state / "calls.log").read_text(encoding="utf-8").splitlines()]


def test_once_and_status_read_board_through_rest_without_item_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    work, state = _setup_cli_workspace(tmp_path, monkeypatch, {"rest_items_out": json.dumps([_rest_item(41)])})
    before = sorted(str(path.relative_to(work)) for path in work.rglob("*"))

    assert _run_watch_slots_cli(work, "--status") == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["queue"] == [{"entry_id": "41", "pick_class": "drafting", "reason": "waiting"}]
    assert sorted(str(path.relative_to(work)) for path in work.rglob("*")) == before
    assert _recorded_calls(state) == [_REST_FIELDS_CALL, _REST_ITEMS_CALL]

    (state / "calls.log").unlink()
    assert _run_watch_slots_cli(work, "--once") == 0
    once_out = json.loads(capsys.readouterr().out)
    assert "slots" in once_out
    calls = _recorded_calls(state)
    assert _REST_FIELDS_CALL in calls
    assert _REST_ITEMS_CALL in calls
    assert not any(call[:3] == ["gh", "project", "item-list"] for call in calls)


def test_push_mode_hub_reads_on_board_events_and_connections_not_push_events() -> None:
    clock = _FakeClock()
    hub = _StandInHub({"latest_seq": 1, "webhook": {"mode": "push", "repo": _REPO}})
    listener = PushWakeListener(hub=hub, repo=_REPO)
    schedule = BoardReadSchedule(60.0, clock=clock)
    budget = GitHubRequestBudget(read_json=lambda key: None, remaining_calls=lambda: 5000)
    board_reads: list[int] = []
    board_cards = [10]

    def read_rest() -> RestBoardResult:
        board_reads.append(len(board_reads) + 1)
        return RestBoardResult(items=[_listing_item(n) for n in board_cards])

    cache = BoardListingCache(lambda args: subprocess.CompletedProcess(list(args), 0, "", ""), budget, math.inf, clock)

    assert [
        item["content"]["number"] for item in (cache.read_board(read_rest, lambda: None, lambda _: None) or [])
    ] == [10]
    assert len(board_reads) == 1

    board_cards.append(11)
    woken = listener.wait(60.0, clock.advance)
    assert woken is True
    assert schedule.should_read_after_wait(listener, woken) is True
    cache.invalidate()
    assert [
        item["content"]["number"] for item in (cache.read_board(read_rest, lambda: None, lambda _: None) or [])
    ] == [10, 11]
    assert len(board_reads) == 2

    for index in range(10):
        clock.advance(15.0)
        event_type = "push" if index % 2 == 0 else "pull_request"
        hub.stream_queues[-1].put({"source": "webhook", "event_type": event_type})
        woken = listener.wait(60.0, clock.advance)
        assert woken is True
        if schedule.should_read_after_wait(listener, woken):
            cache.invalidate()
        cache.read_board(read_rest, lambda: None, lambda _: None)
    assert len(board_reads) == 2

    for board_event in (
        {"source": "webhook", "event_type": "projects_v2_item"},
        {"source": "webhook", "event_type": "issues"},
        {"source": "hub", "event_type": "board.updated"},
    ):
        clock.advance(5.0)
        hub.stream_queues[-1].put(board_event)
        woken = listener.wait(60.0, clock.advance)
        assert woken is True
        assert schedule.should_read_after_wait(listener, woken) is True
        cache.invalidate()
        cache.read_board(read_rest, lambda: None, lambda _: None)
    assert len(board_reads) == 5
    hub.disconnect()


def test_push_mode_hub_reads_on_mixed_batch_reconnect_freed_slot_and_own_change() -> None:
    clock = _FakeClock()
    hub = _StandInHub({"latest_seq": 1, "webhook": {"mode": "push", "repo": _REPO}})
    listener = PushWakeListener(hub=hub, repo=_REPO)
    schedule = BoardReadSchedule(60.0, clock=clock)
    budget = GitHubRequestBudget(read_json=lambda key: None, remaining_calls=lambda: 5000)
    board_reads: list[int] = []
    board_cards = [10]

    def read_rest() -> RestBoardResult:
        board_reads.append(len(board_reads) + 1)
        return RestBoardResult(items=[_listing_item(n) for n in board_cards])

    cache = BoardListingCache(lambda args: subprocess.CompletedProcess(list(args), 0, "", ""), budget, math.inf, clock)

    cache.read_board(read_rest, lambda: None, lambda _: None)
    assert listener.wait(60.0, clock.advance) is True
    assert schedule.should_read_after_wait(listener, True) is True

    hub.stream_queues[-1].put({"source": "webhook", "event_type": "projects_v2_item"})
    hub.stream_queues[-1].put({"source": "webhook", "event_type": "push"})
    woken = listener.wait(60.0, clock.advance)
    assert woken is True
    assert schedule.should_read_after_wait(listener, woken) is True
    cache.invalidate()
    cache.read_board(read_rest, lambda: None, lambda _: None)
    assert len(board_reads) == 2

    board_cards.append(12)
    hub.disconnect()
    listener.wait(0.05, lambda _: None)
    assert listener.wait(60.0, clock.advance) is True
    assert schedule.should_read_after_wait(listener, True) is True
    cache.invalidate()
    assert [
        item["content"]["number"] for item in (cache.read_board(read_rest, lambda: None, lambda _: None) or [])
    ] == [10, 12]
    assert len(board_reads) == 3

    cache.note_slot_free(False)
    cache.invalidate()
    cache.read_board(read_rest, lambda: None, lambda _: None)
    assert len(board_reads) == 3

    cache.note_slot_free(True)
    cache.read_board(read_rest, lambda: None, lambda _: None)
    assert len(board_reads) == 4

    wrapped_gh = cache.invalidating(lambda args: subprocess.CompletedProcess(list(args), 0, "", ""))
    wrapped_gh(["project", "item-edit"])
    cache.read_board(read_rest, lambda: None, lambda _: None)
    assert len(board_reads) == 5
    hub.disconnect()


@pytest.mark.parametrize(
    "health",
    [
        None,
        {"latest_seq": 1},
        {"latest_seq": 1, "webhook": {"mode": "fallback", "repo": _REPO}},
        {"latest_seq": 1, "webhook": {"mode": "disabled", "repo": _REPO}},
        {"latest_seq": 1, "webhook": {"mode": "starting", "repo": _REPO}},
        {"latest_seq": 1, "webhook": {"mode": "push"}},
        {"latest_seq": 1, "webhook": {"repo": _REPO}},
        {"latest_seq": 1, "webhook": {"mode": "push", "repo": "other/repo"}},
    ],
)
def test_non_push_or_mismatched_hub_keeps_poll_timer_and_ignores_early_push_wakes(
    health: Mapping[str, Any] | None,
) -> None:
    clock = _FakeClock()
    hub = _StandInHub(health)
    listener = PushWakeListener(hub=hub, repo=_REPO)
    schedule = BoardReadSchedule(60.0, clock=clock)

    if health is not None:
        hub.call("health")
        listener.wait(0.01, lambda _: None)
        assert hub.stream_opened.wait(timeout=1.0)
        clock.advance(20.0)
        hub.stream_queues[-1].put({"source": "webhook", "event_type": "push"})
        woken = listener.wait(60.0, clock.advance)
        assert woken is True
        assert schedule.should_read_after_wait(listener, woken) is False
        clock.advance(40.0)
        hub.stream_queues[-1].put({"source": "webhook", "event_type": "push"})
        woken = listener.wait(60.0, clock.advance)
        assert woken is True
        assert schedule.should_read_after_wait(listener, woken) is True
        hub.disconnect()
    else:
        woken = listener.wait(60.0, clock.advance)
        assert woken is False
        assert schedule.should_read_after_wait(listener, woken) is True


def test_hub_mode_transitions_between_push_and_fallback_without_closing_stream() -> None:
    clock = _FakeClock()
    hub = _StandInHub({"latest_seq": 1, "webhook": {"mode": "push", "repo": _REPO}})
    listener = PushWakeListener(hub=hub, repo=_REPO)
    schedule = BoardReadSchedule(60.0, clock=clock)

    assert listener.wait(60.0, clock.advance) is True
    assert schedule.should_read_after_wait(listener, True) is True

    clock.advance(120.0)
    hub.stream_queues[-1].put({"source": "webhook", "event_type": "push"})
    assert listener.wait(60.0, clock.advance) is True
    assert schedule.should_read_after_wait(listener, True) is False

    hub.health = {"latest_seq": 1, "webhook": {"mode": "fallback", "repo": _REPO}}
    hub.stream_queues[-1].put({"source": "webhook", "event_type": "push"})
    assert listener.wait(60.0, clock.advance) is True
    assert schedule.should_read_after_wait(listener, True) is True

    hub.health = {"latest_seq": 1, "webhook": {"mode": "push", "repo": _REPO}}
    clock.advance(120.0)
    hub.stream_queues[-1].put({"source": "webhook", "event_type": "push"})
    assert listener.wait(60.0, clock.advance) is True
    assert schedule.should_read_after_wait(listener, True) is True

    clock.advance(120.0)
    hub.stream_queues[-1].put({"source": "webhook", "event_type": "push"})
    assert listener.wait(60.0, clock.advance) is True
    assert schedule.should_read_after_wait(listener, True) is False
    hub.disconnect()


def test_starting_to_push_transition_without_reconnect_triggers_single_catch_up_read() -> None:
    clock = _FakeClock()
    hub = _StandInHub({"latest_seq": 1, "webhook": {"mode": "starting", "repo": _REPO}})
    listener = PushWakeListener(hub=hub, repo=_REPO)
    schedule = BoardReadSchedule(60.0, clock=clock)

    listener.wait(0.01, lambda _: None)
    assert hub.stream_opened.wait(timeout=1.0)
    clock.advance(20.0)
    hub.stream_queues[-1].put({"source": "webhook", "event_type": "push"})
    assert listener.wait(60.0, clock.advance) is True
    assert schedule.should_read_after_wait(listener, True) is False

    hub.health = {"latest_seq": 1, "webhook": {"mode": "push", "repo": _REPO}}
    clock.advance(10.0)
    hub.stream_queues[-1].put({"source": "webhook", "event_type": "push"})
    assert listener.wait(60.0, clock.advance) is True
    assert schedule.should_read_after_wait(listener, True) is True

    clock.advance(120.0)
    hub.stream_queues[-1].put({"source": "webhook", "event_type": "push"})
    assert listener.wait(60.0, clock.advance) is True
    assert schedule.should_read_after_wait(listener, True) is False
    hub.disconnect()


def test_wait_only_stand_in_listener_invalidates_after_poll_interval_timeout() -> None:
    class WaitOnlyListener:
        def __init__(self, outcomes: list[tuple[bool, float]]) -> None:
            self._outcomes = list(outcomes)

        def wait(self, seconds: float, sleep: Any) -> bool:
            woken, elapsed = self._outcomes.pop(0)
            if elapsed:
                sleep(elapsed)
            return woken

    clock = _FakeClock()
    schedule = BoardReadSchedule(60.0, clock=clock)
    listener = WaitOnlyListener([(False, 0.0), (False, 60.0), (True, 5.0), (False, 60.0)])

    assert schedule.should_read_after_wait(listener, listener.wait(60.0, clock.advance)) is False
    assert schedule.should_read_after_wait(listener, listener.wait(60.0, clock.advance)) is True
    assert schedule.should_read_after_wait(listener, listener.wait(60.0, clock.advance)) is True
    assert schedule.should_read_after_wait(listener, listener.wait(60.0, clock.advance)) is True


def test_rest_refusal_reports_redacted_once_falls_back_with_quota_and_retries_next_due_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    token = "ghp_" + "C" * 36
    work, state = _setup_cli_workspace(
        tmp_path,
        monkeypatch,
        {
            "rest_fields_err": f"gh: HTTP 404 Not Found Authorization: Bearer {token}\n",
            "item_list_out": json.dumps({"items": [_listing_item(55)]}),
        },
    )

    assert _run_watch_slots_cli(work, "--status") == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["queue"] == [{"entry_id": "55", "pick_class": "drafting", "reason": "waiting"}]
    assert "REST board read refused" in captured.err
    assert token not in captured.err
    assert any(call[:3] == ["gh", "project", "item-list"] for call in _recorded_calls(state))


def test_rest_refusal_deduplicates_keeps_board_respects_quota_and_does_not_repeat_early() -> None:
    clock = _FakeClock()
    remaining = [5000]
    budget = GitHubRequestBudget(read_json=lambda key: None, remaining_calls=lambda: remaining[0])
    cache = BoardListingCache(lambda args: subprocess.CompletedProcess(list(args), 0, "", ""), budget, math.inf, clock)
    reports: list[str] = []
    rest_calls = 0
    fallback_calls = 0
    rest_mode = ["refuse_403"]

    def read_rest() -> RestBoardResult:
        nonlocal rest_calls
        rest_calls += 1
        if rest_mode[0] == "refuse_403":
            return RestBoardResult(items=None, refusal_reason="HTTP 403 Forbidden")
        if rest_mode[0] == "refuse_500":
            return RestBoardResult(items=None, refusal_reason="HTTP 500 Server Error")
        return RestBoardResult(items=[_listing_item(99)])

    def read_fallback() -> list[Any] | None:
        nonlocal fallback_calls
        fallback_calls += 1
        if rest_mode[0] == "refuse_500":
            return None
        return [_listing_item(88)]

    first = cache.read_board(read_rest, read_fallback, reports.append)
    assert first == [_listing_item(88)]
    assert (rest_calls, fallback_calls) == (1, 1)
    assert len(reports) == 1
    assert "HTTP 403 Forbidden" in reports[0]

    second = cache.read_board(read_rest, read_fallback, reports.append)
    assert second == [_listing_item(88)]
    assert (rest_calls, fallback_calls) == (1, 1)

    cache.invalidate()
    third = cache.read_board(read_rest, read_fallback, reports.append)
    assert third == [_listing_item(88)]
    assert (rest_calls, fallback_calls) == (2, 2)
    assert len(reports) == 1

    rest_mode[0] = "refuse_500"
    cache.invalidate()
    fourth = cache.read_board(read_rest, read_fallback, reports.append)
    assert fourth == [_listing_item(88)]
    assert len(reports) == 2
    assert "HTTP 500 Server Error" in reports[1]

    remaining[0] = DEFAULT_RESERVE_CALLS - 1
    cache.invalidate()
    fifth = cache.read_board(read_rest, read_fallback, reports.append)
    assert fifth == [_listing_item(88)]
    assert cache.quota_skip_cause() == BACKOFF_CAUSE
    assert fallback_calls == 3

    rest_mode[0] = "ok"
    cache.invalidate()
    sixth = cache.read_board(read_rest, read_fallback, reports.append)
    assert sixth == [_listing_item(99)]
    assert cache.quota_skip_cause() is None


def test_successful_rest_read_with_low_graphql_quota_fills_no_slot_and_records_backoff_cause(tmp_path: Path) -> None:
    table = tmp_path / "slots.json"
    table.write_text(
        json.dumps([{"slot_id": "slot-1", "agent": "a", "model": "m", "runner_class": "local", "env_var_names": []}]),
        encoding="utf-8",
    )
    intent_dir = tmp_path / "intents"
    intent_dir.mkdir()
    (intent_dir / "41.json").write_text("{}", encoding="utf-8")
    (intent_dir / "41.cov").write_text("{}", encoding="utf-8")

    def gh(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        recorded = list(args)
        if recorded == ["api", "/orgs/owner/projectsV2/2/fields"]:
            return subprocess.CompletedProcess(recorded, 0, _FIELDS_JSON, "")
        if recorded == ["api", "--paginate", f"/orgs/owner/projectsV2/2/items?per_page=100&fields={_STATUS_FIELD_ID}"]:
            return subprocess.CompletedProcess(recorded, 0, json.dumps([_rest_item(41)]), "")
        raise AssertionError(f"unexpected gh call: {recorded}")

    budget = GitHubRequestBudget(read_json=lambda key: None, remaining_calls=lambda: DEFAULT_RESERVE_CALLS - 1)
    cache = BoardListingCache(gh, budget, math.inf)
    feed = ProjectCardFeed(
        gh,
        _PROJECT,
        _REPO,
        intent_dir,
        lambda directory, entry: (str(directory / f"{entry.entry_id}.json"), str(directory / f"{entry.entry_id}.cov")),
        read_board_items=lambda: cache.read_board(
            lambda: read_project_board_rest(gh, _PROJECT),
            lambda: project_items_from_gh(gh, _PROJECT),
            lambda _: None,
        ),
    )
    state_dir = tmp_path / "state"
    base_seams = OrchestratorSeams(
        read_intent_cards=feed.read_intent_cards,
        read_open_pr_files=lambda: frozenset(),
        budget=budget,
        slot_free=cache.note_slot_free,
        board_changed=cache.invalidate,
        card_read_idle_cause=cache.quota_skip_cause,
    )
    orchestrator = SlotOrchestrator(
        slot_table_path=table,
        state_dir=state_dir,
        lease_dir=tmp_path / "leases",
        grace_seconds=0,
        seams=seams_measuring_slot_time(base_seams, state_dir, 60.0),
    )

    payload = orchestrator.run_pass()

    assert payload["slots"][0]["state"] == "open"
    assert budget.idle_cause == BACKOFF_CAUSE
    observation = json.loads((state_dir / "slot-idle-observations.json").read_text(encoding="utf-8"))
    assert observation["idle"]["slot-1"] == BACKOFF_CAUSE
