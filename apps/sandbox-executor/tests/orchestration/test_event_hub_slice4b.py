from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.rest_client import RestClient, RestClientError, RestResponse
from sandbox_executor.flow.in_flight import InFlightFlow, open_flow_pull_requests
from sandbox_executor.flow.review import loop_iteration
from sandbox_executor.flow.review.loop_iteration_events import event_hub_mergeability_or_probe
from sandbox_executor.orchestration.event_hub_client import BOARD, EventHubClient, EventHubClientError, HubEndpoint
from sandbox_executor.orchestration.slot_card_feed import ProjectCardFeed
from sandbox_executor.orchestration.work_queue import WorkEntry


class _FakeEventHubClient(EventHubClient):
    def __init__(self, *, pr: Any = None, open_prs: Any = None, board: Any = None) -> None:
        super().__init__()
        self._pr, self._open_prs, self._board = pr, open_prs, board
        self.get_pr_calls: list[tuple[int, str | None]] = []
        self.list_open_prs_calls: list[str | None] = []
        self.get_board_calls: list[str | None] = []

    def read_prs(self, pr_number: int | None = None, *, repo: str | None = None) -> dict[str, Any]:
        if pr_number is None:
            self.list_open_prs_calls.append(repo)
            response = self._open_prs
        else:
            self.get_pr_calls.append((pr_number, repo))
            response = self._pr
        if isinstance(response, Exception):
            raise response
        return response

    def call(self, endpoint: HubEndpoint, **params: Any) -> dict[str, Any]:
        assert endpoint is BOARD
        self.get_board_calls.append(params.get("repo"))
        if isinstance(self._board, Exception):
            raise self._board
        return self._board


class _FakeRestClient(RestClient):
    def __init__(self, *, response: RestResponse | None = None, error: Exception | None = None) -> None:
        super().__init__("org", "repo")
        self._response, self._error = response, error
        self.get_pr_calls: list[int] = []

    def get(self, repo_path: str) -> RestResponse:
        number = int(repo_path.removeprefix("pulls/"))
        self.get_pr_calls.append(number)
        if self._error is not None:
            raise self._error
        assert self._response is not None
        return self._response


class _RecordingFeedGh:
    def __init__(self, payload: Any) -> None:
        self._payload = payload
        self.calls: list[list[str]] = []

    def __call__(self, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        return subprocess.CompletedProcess(list(args), 0, json.dumps(self._payload), "")


def _intent_files(intent_dir: Path, entry: WorkEntry) -> tuple[str, str]:
    return str(intent_dir / f"{entry.entry_id}.json"), str(intent_dir / f"{entry.entry_id}.cov")


def _ready_board_item(number: int, repo: str = "org/repo") -> dict[str, Any]:
    return {
        "status": "Ready",
        "labels": [],
        "content": {"type": "Issue", "number": number, "repository": repo, "state": "OPEN", "body": ""},
    }


def test_slot_card_feed_open_pr_files_hit_and_fallback(tmp_path: Path) -> None:
    gh = _RecordingFeedGh([{"files": [{"path": "fallback.py"}]}])
    hub = _FakeEventHubClient(
        open_prs={
            "files_by_pr": {"10": [{"filename": "a.py"}]},
            "prs": [{"number": 11, "files": [{"path": "b.py"}]}],
        }
    )
    feed = ProjectCardFeed(gh, ("org", 1), "org/repo", tmp_path, _intent_files, event_client=hub)
    assert feed.read_open_pr_files() == frozenset({"a.py", "b.py"})
    assert gh.calls == []
    assert hub.list_open_prs_calls == ["org/repo"]

    err_hub = _FakeEventHubClient(open_prs=EventHubClientError("down"))
    err_feed = ProjectCardFeed(gh, ("org", 1), "org/repo", tmp_path, _intent_files, event_client=err_hub)
    assert err_feed.read_open_pr_files() == frozenset({"fallback.py"})
    assert len(gh.calls) == 1

    bad_hub = _FakeEventHubClient(open_prs={"unexpected": 1})
    bad_feed = ProjectCardFeed(gh, ("org", 1), "org/repo", tmp_path, _intent_files, event_client=bad_hub)
    assert bad_feed.read_open_pr_files() == frozenset({"fallback.py"})
    assert len(gh.calls) == 2

    partial_hub = _FakeEventHubClient(
        open_prs={
            "files_by_pr": {"10": [{"filename": "a.py"}]},
            "prs": [{"number": 10}, {"number": 11}],
        }
    )
    partial_feed = ProjectCardFeed(gh, ("org", 1), "org/repo", tmp_path, _intent_files, event_client=partial_hub)
    assert partial_feed.read_open_pr_files() == frozenset({"fallback.py"})
    assert len(gh.calls) == 3

    empty_files_hub = _FakeEventHubClient(open_prs={"files_by_pr": {}, "prs": [{"number": 10}]})
    empty_files_feed = ProjectCardFeed(
        gh, ("org", 1), "org/repo", tmp_path, _intent_files, event_client=empty_files_hub
    )
    assert empty_files_feed.read_open_pr_files() == frozenset({"fallback.py"})
    assert len(gh.calls) == 4


def test_slot_card_feed_intent_cards_hit_and_fallback(tmp_path: Path) -> None:
    gh = _RecordingFeedGh({"items": [_ready_board_item(99)]})
    for payload in ({"items": [_ready_board_item(42)]}, {"snapshot": {"items": [_ready_board_item(42)]}}):
        hub = _FakeEventHubClient(board=payload)
        feed = ProjectCardFeed(gh, ("org", 1), "org/repo", tmp_path, _intent_files, event_client=hub)
        cards = feed.read_intent_cards()
        assert [card["entry_id"] for card in cards] == ["42"]
        assert gh.calls == []
        assert hub.get_board_calls == ["org/repo"]

    err_hub = _FakeEventHubClient(board=EventHubClientError("down"))
    err_feed = ProjectCardFeed(gh, ("org", 1), "org/repo", tmp_path, _intent_files, event_client=err_hub)
    assert [card["entry_id"] for card in err_feed.read_intent_cards()] == ["99"]
    assert len(gh.calls) == 1

    missing_hub = _FakeEventHubClient(board={"snapshot": {}})
    missing_feed = ProjectCardFeed(gh, ("org", 1), "org/repo", tmp_path, _intent_files, event_client=missing_hub)
    assert [card["entry_id"] for card in missing_feed.read_intent_cards()] == ["99"]
    assert len(gh.calls) == 2


def test_in_flight_open_flow_prs_event_hub_hit_and_fallback() -> None:
    gh_calls: list[list[str]] = []

    def run_gh(args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
        del cwd
        gh_calls.append(args)
        if args[:2] == ["pr", "list"]:
            payload = [{"number": 7, "headRefName": "I-2-other/P-2-a/E-2-b/_", "baseRefName": "I-2-other/P-2-a/_"}]
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")
        return subprocess.CompletedProcess(args, 0, "diff --git a/gh_only.py b/gh_only.py\n", "")

    hub = _FakeEventHubClient(
        open_prs={
            "prs": [
                {
                    "number": 12,
                    "head": {"ref": "I-2-a/P-2-a/E-2-a/_"},
                    "base": {"ref": "I-2-a/P-2-a/_"},
                },
                {
                    "number": 13,
                    "headRefName": "I-3-b/P-3-b/E-3-b/_",
                    "baseRefName": "I-3-b/P-3-b/_",
                },
                {
                    "number": 14,
                    "head": {"ref": "I-1-own/P-1-a/E-1-a/_"},
                    "base": {"ref": "I-1-own/P-1-a/_"},
                },
            ],
            "files_by_pr": {
                "12": [{"filename": "src/a.py"}],
                "13": [{"path": "src/b.py"}],
            },
        }
    )
    flows = open_flow_pull_requests("/repo", "I-1-own", run_gh, event_client=hub, repo="org/repo")
    assert isinstance(flows, list)
    assert [(f.number, f.changed_files) for f in flows] == [(12, ("src/a.py",)), (13, ("src/b.py",))]
    assert gh_calls == []
    assert hub.list_open_prs_calls == ["org/repo"]

    err_hub = _FakeEventHubClient(open_prs=EventHubClientError("offline"))
    fallback = open_flow_pull_requests("/repo", "I-1-own", run_gh, event_client=err_hub, repo="org/repo")
    assert isinstance(fallback, list)
    assert len(fallback) == 1 and isinstance(fallback[0], InFlightFlow)
    assert fallback[0].number == 7 and fallback[0].changed_files == ("gh_only.py",)
    assert len(gh_calls) >= 1

    gh_calls.clear()
    missing_files_hub = _FakeEventHubClient(
        open_prs={"prs": [{"number": 12, "head": {"ref": "I-2-a/P-2-a/E-2-a/_"}}], "files_by_pr": {}}
    )
    fallback2 = open_flow_pull_requests("/repo", "I-1-own", run_gh, event_client=missing_files_hub, repo="org/repo")
    assert isinstance(fallback2, list) and fallback2[0].number == 7
    assert len(gh_calls) >= 1


def test_adapter_pr_head_sha_hierarchy_and_unknown_option() -> None:
    with pytest.raises(TypeError, match="unexpected keyword argument"):
        GitHubAdapter("/repo", **cast(Any, {"bogus": 1}))

    gh_calls: list[list[str]] = []

    def run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        gh_calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"headRefOid": "sha-gh"}), "")

    hub = _FakeEventHubClient(pr={"pr": {"head": {"sha": "sha-hub"}}})
    rest = _FakeRestClient(response=RestResponse(200, {"head": {"sha": "sha-rest"}}, '"e1"', False))
    adapter = GitHubAdapter(
        "/repo", run=run, which=lambda _: "/usr/bin/gh", event_client=hub, rest_client=rest, repo="org/repo"
    )
    assert adapter.pr_head_sha("42") == "sha-hub"
    assert rest.get_pr_calls == [] and gh_calls == []

    err_hub = _FakeEventHubClient(pr=EventHubClientError("miss"))
    adapter2 = GitHubAdapter(
        "/repo", run=run, which=lambda _: "/usr/bin/gh", event_client=err_hub, rest_client=rest, repo="org/repo"
    )
    assert adapter2.pr_head_sha("42") == "sha-rest"
    assert rest.get_pr_calls == [42] and gh_calls == []

    err_rest = _FakeRestClient(error=RestClientError("pulls/42", 500, "boom"))
    adapter3 = GitHubAdapter(
        "/repo", run=run, which=lambda _: "/usr/bin/gh", event_client=err_hub, rest_client=err_rest, repo="org/repo"
    )
    assert adapter3.pr_head_sha("42") == "sha-gh"
    assert len(gh_calls) == 1

    gh_calls.clear()
    assert adapter.pr_head_sha("feature-branch") == "sha-gh"
    assert adapter.pr_head_sha("²") == "sha-gh"
    assert len(gh_calls) == 2


def test_adapter_pr_view_number_event_hub_hit_and_fallback() -> None:
    gh_calls: list[list[str]] = []

    def run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        gh_calls.append(cmd)
        return subprocess.CompletedProcess(
            cmd, 0, json.dumps({"number": 55, "title": "Merged PR", "state": "MERGED"}), ""
        )

    hub = _FakeEventHubClient(
        open_prs={
            "prs": [
                {"number": 21, "title": "Active PR", "state": "open", "head": {"ref": "feat/open"}},
                {"number": 22, "title": "Closed PR", "state": "CLOSED", "headRefName": "feat/closed"},
            ]
        }
    )
    adapter = GitHubAdapter("/repo", run=run, which=lambda _: "/usr/bin/gh", event_client=hub, repo="org/repo")
    res = adapter.pr_view_number("feat/open")
    assert res.ok and json.loads(res.stdout) == {"number": 21, "title": "Active PR", "state": "OPEN"}
    assert gh_calls == []

    missed = adapter.pr_view_number("feat/closed")
    assert not missed.ok and len(gh_calls) == 1

    gh_calls.clear()
    err_adapter = GitHubAdapter(
        "/repo",
        run=run,
        which=lambda _: "/usr/bin/gh",
        event_client=_FakeEventHubClient(open_prs=EventHubClientError("down")),
        repo="org/repo",
    )
    err_res = err_adapter.pr_view_number("feat/open")
    assert not err_res.ok and len(gh_calls) == 1


def test_loop_iteration_events_mergeability_and_wiring(monkeypatch: pytest.MonkeyPatch) -> None:
    probe_calls: list[int] = []

    def check_fn() -> dict[str, Any]:
        probe_calls.append(1)
        return {"mergeable": "MERGEABLE", "merge_state_status": "CLEAN", "source": "github_cli"}

    merged_hub = _FakeEventHubClient(pr={"pr": {"number": 88, "state": "closed", "merged": True}})
    merged = event_hub_mergeability_or_probe(check_fn, event_client=merged_hub, repo="org/repo", pr_number=88)
    assert merged["pr_state"] == "MERGED" and merged["pr_number"] == 88 and probe_calls == []

    closed_hub = _FakeEventHubClient(pr={"pr": {"number": 89, "state": "closed", "merged": False}})
    closed = event_hub_mergeability_or_probe(check_fn, event_client=closed_hub, repo="org/repo", pr_number=89)
    assert closed["pr_state"] == "CLOSED" and closed["pr_number"] == 89 and probe_calls == []

    dirty_hub = _FakeEventHubClient(
        pr={"pr": {"number": 90, "state": "open", "mergeable": False, "mergeable_state": "dirty"}}
    )
    dirty = event_hub_mergeability_or_probe(check_fn, event_client=dirty_hub, repo="org/repo", pr_number=90)
    assert dirty["mergeable"] == "CONFLICTING" and dirty["merge_state_status"] == "DIRTY"
    assert dirty["is_dirty"] is True and dirty["pr_state"] == "OPEN" and probe_calls == []

    unknown_hub = _FakeEventHubClient(pr={"pr": {"number": 91, "state": "open", "mergeable": None}})
    assert (
        event_hub_mergeability_or_probe(check_fn, event_client=unknown_hub, repo="org/repo", pr_number=91)["source"]
        == "github_cli"
    )
    assert len(probe_calls) == 1

    err_hub = _FakeEventHubClient(pr=EventHubClientError("down"))
    assert (
        event_hub_mergeability_or_probe(check_fn, event_client=err_hub, repo="org/repo", pr_number=91)["source"]
        == "github_cli"
    )
    assert event_hub_mergeability_or_probe(check_fn, event_client=None, pr_number=91)["source"] == "github_cli"
    assert event_hub_mergeability_or_probe(check_fn, event_client=merged_hub, pr_number=None)["source"] == "github_cli"
    assert len(probe_calls) == 4

    check_called: list[int] = []
    monkeypatch.setattr(
        loop_iteration, "check_pr_mergeability", lambda *a, **kw: (check_called.append(1), check_fn())[1]
    )
    logs: list[str] = []
    rt = cast(
        Any,
        SimpleNamespace(
            repo_dir="/repo",
            review_target="feat/x",
            target_branch="main",
            proxy_env=None,
            github=SimpleNamespace(available=True),
            effective_dry_run=False,
            context=SimpleNamespace(log=logs.append),
            event_client=merged_hub,
            repo="org/repo",
        ),
    )
    state = cast(Any, SimpleNamespace(pr_res={"pr_number": 88}, resolved_target=None, iteration=1))
    assert loop_iteration._sync_mergeability_guarded(rt, state, None) == (True, 88)
    assert check_called == []
    assert any("already merged" in line for line in logs)
