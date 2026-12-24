from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from sandbox_executor.orchestration.slot_card_feed import ProjectCardFeed, blocked_refs, is_parent_card
from sandbox_executor.orchestration.work_queue import WorkEntry

_REPO = "owner/repo"


def _intent_files(intent_dir: Path, entry: WorkEntry) -> tuple[str, str]:
    return str(intent_dir / f"intent-{entry.entry_id}.json"), str(intent_dir / f"coverage-{entry.entry_id}.json")


def _item(
    number: int = 7, *, status: str = "Ready", labels: Sequence[str] = (), **content: object
) -> dict[str, object]:
    issue = {"type": "Issue", "number": number, "repository": _REPO, "body": "", "title": f"card {number}", **content}
    return {"id": f"item-{number}", "status": status, "labels": list(labels), "content": issue}


class _Gh:
    def __init__(self, stdout: str = "", returncode: int = 0) -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.calls: list[list[str]] = []

    def __call__(self, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        return subprocess.CompletedProcess(list(args), self.returncode, self.stdout, "")


class _BoardGh:
    def __init__(self, size: int, *, second_answer: tuple[str, int] | None = None, growth: int = 0) -> None:
        self.items = [_item(number, status="Todo") for number in range(1, size)] + [_item(size)]
        self.second_answer = second_answer
        self.growth = growth
        self.limits: list[int] = []

    def __call__(self, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        limit = int(args[args.index("--limit") + 1])
        self.limits.append(limit)
        if len(self.limits) == 2:
            if self.second_answer is not None:
                stdout, returncode = self.second_answer
                return subprocess.CompletedProcess(list(args), returncode, stdout, "")
            size = len(self.items)
            self.items += [_item(number, status="Todo") for number in range(size + 1, size + self.growth + 1)]
        stdout = json.dumps({"items": self.items[:limit], "totalCount": len(self.items)})
        return subprocess.CompletedProcess(list(args), 0, stdout, "")


def _cards_of(tmp_path: Path, *items: object) -> tuple[dict[str, object], ...]:
    gh = _Gh(json.dumps({"items": list(items), "totalCount": len(items)}))
    return ProjectCardFeed(gh, ("owner", 2), _REPO, tmp_path, _intent_files).read_intent_cards()


def test_a_ready_issue_of_the_repo_is_returned_as_a_drafting_card(tmp_path: Path) -> None:
    gh = _Gh(json.dumps({"items": [_item()], "totalCount": 1}))
    (card,) = ProjectCardFeed(gh, ("owner", 2), _REPO, tmp_path, _intent_files).read_intent_cards()
    assert card == {
        "entry_id": "7",
        "files": [],
        "launch_ready": False,
        "needs_draft": True,
        "acceptance_unmet": False,
        "blocked_by": [],
        "attempt_count": 0,
    }
    assert gh.calls == [["project", "item-list", "2", "--owner", "owner", "--format", "json", "--limit", "200"]]


def test_a_ready_issue_of_the_repo_is_returned_as_a_drafting_card_with_its_body(tmp_path: Path) -> None:
    gh = _Gh(json.dumps({"items": [_item(body="the card body", updatedAt="2026-12-24T00:00:00Z")], "totalCount": 1}))
    (card,) = ProjectCardFeed(gh, ("owner", 2), _REPO, tmp_path, _intent_files).read_intent_cards()
    assert "updated_at" not in card
    assert card == {
        "entry_id": "7",
        "body": "the card body",
        "files": [],
        "launch_ready": False,
        "needs_draft": True,
        "acceptance_unmet": False,
        "blocked_by": [],
        "attempt_count": 0,
    }
    assert gh.calls == [["project", "item-list", "2", "--owner", "owner", "--format", "json", "--limit", "200"]]


def test_items_that_are_not_ready_open_issues_of_the_repo_are_dropped(tmp_path: Path) -> None:
    todo = _item(1, status="Todo")
    pull_request = _item(2, type="PullRequest")
    other_repo = _item(3, repository="other/repo")
    closed = _item(4, state="CLOSED")
    missing_content = {"status": "Ready", "id": "item-5"}
    missing_number = {"status": "Ready", "content": {"type": "Issue", "repository": _REPO}}
    dropped = (todo, pull_request, other_repo, closed, missing_content, missing_number, "garbage")
    assert [card["entry_id"] for card in _cards_of(tmp_path, *dropped, _item(9))] == ["9"]


def test_a_parent_card_whose_boxes_all_name_a_slice_is_skipped(tmp_path: Path) -> None:
    parent_body = "## Acceptance\n- [ ] first part (slice: #11)\n- [x] second part (slice: #12)\n"
    mixed_body = "## Acceptance\n- [ ] first part (slice: #11)\n- [ ] own work\n"
    cards = _cards_of(tmp_path, _item(1, body=parent_body), _item(2, body=mixed_body))
    assert [card["entry_id"] for card in cards] == ["2"]
    assert is_parent_card(parent_body) is True
    assert is_parent_card("no boxes at all") is False
    assert is_parent_card("- [ ] \n") is False


def test_blocked_refs_are_listed_and_struck_refs_are_dropped(tmp_path: Path) -> None:
    body = "Intro #1\n## Blocked\n- #21\n- other/repo#22\n- ~~#23~~ done\n## Notes\n- #24\n"
    (card,) = _cards_of(tmp_path, _item(body=body))
    assert card["blocked_by"] == ["#21", "other/repo#22"]
    assert blocked_refs("## Blocked\n~~#5~~\n") == ()


def test_an_existing_intent_gives_scope_files_and_launch_ready(tmp_path: Path) -> None:
    intent_path, coverage_path = _intent_files(tmp_path, WorkEntry(entry_id="7", pick_class=""))
    Path(intent_path).write_text(json.dumps({"slug": "s", "scope": ["pkg/a.py", "pkg/b.py (new)"]}), encoding="utf-8")
    Path(coverage_path).write_text("{}", encoding="utf-8")
    (card,) = _cards_of(tmp_path, _item())
    assert (card["files"], card["launch_ready"], card["needs_draft"]) == (["pkg/a.py", "pkg/b.py"], True, False)


def test_an_intent_without_coverage_still_needs_a_draft(tmp_path: Path) -> None:
    intent_path, _ = _intent_files(tmp_path, WorkEntry(entry_id="7", pick_class=""))
    Path(intent_path).write_text(json.dumps({"scope": ["pkg/a.py"]}), encoding="utf-8")
    (card,) = _cards_of(tmp_path, _item())
    assert (card["files"], card["launch_ready"], card["needs_draft"]) == (["pkg/a.py"], False, True)


def test_the_unmet_acceptance_label_marks_the_card(tmp_path: Path) -> None:
    (card,) = _cards_of(tmp_path, _item(labels=["unmet-acceptance", "bug"]))
    assert card["acceptance_unmet"] is True


def test_a_gh_failure_or_garbage_output_gives_no_cards(tmp_path: Path) -> None:
    failed = _Gh(json.dumps({"items": [_item()]}), returncode=1)
    garbage = (_Gh("not json"), _Gh(json.dumps([_item()])), _Gh(json.dumps({"items": "x"})))
    for gh in (failed, *garbage):
        assert ProjectCardFeed(gh, ("owner", 2), _REPO, tmp_path, _intent_files).read_intent_cards() == ()


def test_a_gh_spawn_error_gives_no_cards(tmp_path: Path) -> None:
    def missing_gh(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("gh")

    feed = ProjectCardFeed(missing_gh, ("owner", 2), _REPO, tmp_path, _intent_files)
    assert feed.read_intent_cards() == ()
    assert feed.read_open_pr_files() is None


def test_open_pull_request_files_are_unioned(tmp_path: Path) -> None:
    payload = [{"files": [{"path": "a.py"}, {"path": "b.py"}]}, {"files": [{"path": "b.py"}]}, {"files": None}]
    gh = _Gh(json.dumps(payload))
    feed = ProjectCardFeed(gh, ("owner", 2), _REPO, tmp_path, _intent_files)
    assert feed.read_open_pr_files() == frozenset({"a.py", "b.py"})
    assert gh.calls == [["pr", "list", "--repo", _REPO, "--state", "open", "--limit", "200", "--json", "files"]]


def test_open_pull_request_files_are_none_on_failure(tmp_path: Path) -> None:
    for gh in (_Gh("[]", returncode=1), _Gh("{}")):
        assert ProjectCardFeed(gh, ("owner", 2), _REPO, tmp_path, _intent_files).read_open_pr_files() is None


def test_finished_flows_are_read_from_flow_state_not_the_feed(tmp_path: Path) -> None:
    assert ProjectCardFeed(_Gh(), ("owner", 2), _REPO, tmp_path, _intent_files).read_finished_flows() == ()


def test_only_cards_returns_named_ready_cards_without_reading_other_cards(tmp_path: Path) -> None:
    looked_up: list[str] = []

    def recording_intent_files(intent_dir: Path, entry: WorkEntry) -> tuple[str, str]:
        looked_up.append(entry.entry_id)
        return _intent_files(intent_dir, entry)

    reports: list[str] = []
    gh = _Gh(json.dumps({"items": [_item(10), _item(20), _item(30), _item(40)], "totalCount": 4}))
    feed = ProjectCardFeed(
        gh,
        ("owner", 2),
        _REPO,
        tmp_path,
        recording_intent_files,
        only_cards=frozenset({20, 40}),
        report=reports.append,
    )
    cards = feed.read_intent_cards()
    assert cards == (
        {
            "entry_id": "20",
            "files": [],
            "launch_ready": False,
            "needs_draft": True,
            "acceptance_unmet": False,
            "blocked_by": [],
            "attempt_count": 0,
        },
        {
            "entry_id": "40",
            "files": [],
            "launch_ready": False,
            "needs_draft": True,
            "acceptance_unmet": False,
            "blocked_by": [],
            "attempt_count": 0,
        },
    )
    assert looked_up == ["20", "40"]
    assert reports == []


def test_only_cards_reports_each_unpicked_reason_once_across_passes(tmp_path: Path) -> None:
    looked_up: list[str] = []

    def recording_intent_files(intent_dir: Path, entry: WorkEntry) -> tuple[str, str]:
        looked_up.append(entry.entry_id)
        return _intent_files(intent_dir, entry)

    parent_body = "## Acceptance\n- [ ] part one (slice: #91)\n"
    blocked_body = "## Blocked\n- #21\n- other/repo#22\n"
    items = [
        _item(1, status="Todo"),
        _item(3, state="CLOSED"),
        _item(4, repository="other/repo"),
        _item(5, body=parent_body),
        _item(6, body=blocked_body),
        _item(99),
    ]
    gh = _Gh(json.dumps({"items": items, "totalCount": len(items)}))
    reports: list[str] = []
    feed = ProjectCardFeed(
        gh,
        ("owner", 2),
        _REPO,
        tmp_path,
        recording_intent_files,
        only_cards=frozenset({1, 2, 3, 4, 5, 6}),
        report=reports.append,
    )
    assert feed.read_intent_cards() == ()
    assert feed.read_intent_cards() == ()
    assert looked_up == []
    assert reports == [
        "watch-slots: --card 1 not picked: status is Todo, not Ready",
        "watch-slots: --card 2 not picked: not on the project",
        "watch-slots: --card 3 not picked: not an open issue",
        "watch-slots: --card 4 not picked: not on the project",
        "watch-slots: --card 5 not picked: parent card",
        "watch-slots: --card 6 not picked: blocked by #21, other/repo#22",
    ]


def test_unfiltered_feed_retains_blocked_cards_and_emits_no_reports(tmp_path: Path) -> None:
    reports: list[str] = []
    items = [_item(10), _item(11, body="## Blocked\n- #21\n")]
    gh = _Gh(json.dumps({"items": items, "totalCount": len(items)}))
    feed = ProjectCardFeed(gh, ("owner", 2), _REPO, tmp_path, _intent_files, only_cards=None, report=reports.append)
    cards = feed.read_intent_cards()
    assert [(card["entry_id"], card["blocked_by"]) for card in cards] == [("10", []), ("11", ["#21"])]
    assert reports == []


@pytest.mark.parametrize("only_cards", [None, frozenset({250})])
def test_a_card_beyond_the_first_limit_is_picked(tmp_path: Path, only_cards: frozenset[int] | None) -> None:
    gh = _BoardGh(250)
    reports: list[str] = []
    feed = ProjectCardFeed(gh, ("owner", 2), _REPO, tmp_path, _intent_files, only_cards, reports.append)
    assert [card["entry_id"] for card in feed.read_intent_cards()] == ["250"]
    assert gh.limits == [200, 250]
    assert reports == []


@pytest.mark.parametrize("only_cards", [None, frozenset({1, 250})])
@pytest.mark.parametrize(
    ("second_answer", "growth"),
    [
        pytest.param((json.dumps({"items": [_item(250)], "totalCount": 250}), 1), 0, id="failed"),
        pytest.param(("not json", 0), 0, id="not-json"),
        pytest.param((json.dumps({"totalCount": 250}), 0), 0, id="without-items"),
        pytest.param(None, 5, id="cut-off-by-growth"),
    ],
)
def test_an_incomplete_second_listing_gives_no_cards_and_no_report(
    tmp_path: Path, second_answer: tuple[str, int] | None, growth: int, only_cards: frozenset[int] | None
) -> None:
    gh = _BoardGh(250, second_answer=second_answer, growth=growth)
    reports: list[str] = []
    feed = ProjectCardFeed(gh, ("owner", 2), _REPO, tmp_path, _intent_files, only_cards, reports.append)
    assert feed.read_intent_cards() == ()
    assert gh.limits == [200, 250]
    assert reports == []


def test_a_second_listing_that_ends_below_its_limit_is_used(tmp_path: Path) -> None:
    short_listing = json.dumps({"items": [_item(number) for number in range(1, 241)], "totalCount": 250})
    gh = _BoardGh(250, second_answer=(short_listing, 0))
    cards = ProjectCardFeed(gh, ("owner", 2), _REPO, tmp_path, _intent_files).read_intent_cards()
    assert len(cards) == 240
    assert gh.limits == [200, 250]


def test_a_listing_without_a_total_count_is_used_as_it_is(tmp_path: Path) -> None:
    gh = _Gh(json.dumps({"items": [_item(number) for number in range(1, 201)]}))
    cards = ProjectCardFeed(gh, ("owner", 2), _REPO, tmp_path, _intent_files).read_intent_cards()
    assert len(cards) == 200
    assert len(gh.calls) == 1
