from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path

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


def _feed(tmp_path: Path, gh: _Gh) -> ProjectCardFeed:
    return ProjectCardFeed(gh, ("owner", 2), _REPO, tmp_path, _intent_files)


def _items_gh(*items: object) -> _Gh:
    return _Gh(json.dumps({"items": list(items), "totalCount": len(items)}))


def test_a_ready_issue_of_the_repo_is_returned_as_a_drafting_card(tmp_path: Path) -> None:
    gh = _items_gh(_item())
    (card,) = _feed(tmp_path, gh).read_intent_cards()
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


def test_items_that_are_not_ready_open_issues_of_the_repo_are_dropped(tmp_path: Path) -> None:
    todo = _item(1, status="Todo")
    pull_request = _item(2, type="PullRequest")
    other_repo = _item(3, repository="other/repo")
    closed = _item(4, state="CLOSED")
    missing_content = {"status": "Ready", "id": "item-5"}
    missing_number = {"status": "Ready", "content": {"type": "Issue", "repository": _REPO}}
    gh = _items_gh(todo, pull_request, other_repo, closed, missing_content, missing_number, "garbage", _item(9))
    assert [card["entry_id"] for card in _feed(tmp_path, gh).read_intent_cards()] == ["9"]


def test_a_parent_card_whose_boxes_all_name_a_slice_is_skipped(tmp_path: Path) -> None:
    parent_body = "## Acceptance\n- [ ] first part (slice: #11)\n- [x] second part (slice: #12)\n"
    mixed_body = "## Acceptance\n- [ ] first part (slice: #11)\n- [ ] own work\n"
    gh = _items_gh(_item(1, body=parent_body), _item(2, body=mixed_body))
    assert [card["entry_id"] for card in _feed(tmp_path, gh).read_intent_cards()] == ["2"]
    assert is_parent_card(parent_body) is True
    assert is_parent_card("no boxes at all") is False
    assert is_parent_card("- [ ] \n") is False


def test_blocked_refs_are_listed_and_struck_refs_are_dropped(tmp_path: Path) -> None:
    body = "Intro #1\n## Blocked\n- #21\n- other/repo#22\n- ~~#23~~ done\n## Notes\n- #24\n"
    gh = _items_gh(_item(body=body))
    (card,) = _feed(tmp_path, gh).read_intent_cards()
    assert card["blocked_by"] == ["#21", "other/repo#22"]
    assert blocked_refs("## Blocked\n~~#5~~\n") == ()


def test_an_existing_intent_gives_scope_files_and_launch_ready(tmp_path: Path) -> None:
    intent_path, coverage_path = _intent_files(tmp_path, WorkEntry(entry_id="7", pick_class=""))
    Path(intent_path).write_text(json.dumps({"slug": "s", "scope": ["pkg/a.py", "pkg/b.py (new)"]}), encoding="utf-8")
    Path(coverage_path).write_text("{}", encoding="utf-8")
    (card,) = _feed(tmp_path, _items_gh(_item())).read_intent_cards()
    assert (card["files"], card["launch_ready"], card["needs_draft"]) == (["pkg/a.py", "pkg/b.py"], True, False)


def test_an_intent_without_coverage_still_needs_a_draft(tmp_path: Path) -> None:
    intent_path, _ = _intent_files(tmp_path, WorkEntry(entry_id="7", pick_class=""))
    Path(intent_path).write_text(json.dumps({"scope": ["pkg/a.py"]}), encoding="utf-8")
    (card,) = _feed(tmp_path, _items_gh(_item())).read_intent_cards()
    assert (card["files"], card["launch_ready"], card["needs_draft"]) == (["pkg/a.py"], False, True)


def test_the_unmet_acceptance_label_marks_the_card(tmp_path: Path) -> None:
    gh = _items_gh(_item(labels=["unmet-acceptance", "bug"]))
    (card,) = _feed(tmp_path, gh).read_intent_cards()
    assert card["acceptance_unmet"] is True


def test_a_gh_failure_or_garbage_output_gives_no_cards(tmp_path: Path) -> None:
    assert _feed(tmp_path, _Gh(json.dumps({"items": [_item()]}), returncode=1)).read_intent_cards() == ()
    assert _feed(tmp_path, _Gh("not json")).read_intent_cards() == ()
    assert _feed(tmp_path, _Gh(json.dumps([_item()]))).read_intent_cards() == ()
    assert _feed(tmp_path, _Gh(json.dumps({"items": "x"}))).read_intent_cards() == ()


def test_a_gh_spawn_error_gives_no_cards(tmp_path: Path) -> None:
    def missing_gh(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("gh")

    feed = ProjectCardFeed(missing_gh, ("owner", 2), _REPO, tmp_path, _intent_files)
    assert feed.read_intent_cards() == ()
    assert feed.read_open_pr_files() is None


def test_open_pull_request_files_are_unioned(tmp_path: Path) -> None:
    payload = [{"files": [{"path": "a.py"}, {"path": "b.py"}]}, {"files": [{"path": "b.py"}]}, {"files": None}]
    gh = _Gh(json.dumps(payload))
    assert _feed(tmp_path, gh).read_open_pr_files() == frozenset({"a.py", "b.py"})
    assert gh.calls == [["pr", "list", "--repo", _REPO, "--state", "open", "--limit", "200", "--json", "files"]]


def test_open_pull_request_files_are_none_on_failure(tmp_path: Path) -> None:
    assert _feed(tmp_path, _Gh("[]", returncode=1)).read_open_pr_files() is None
    assert _feed(tmp_path, _Gh("{}")).read_open_pr_files() is None


def test_finished_flows_are_read_from_flow_state_not_the_feed(tmp_path: Path) -> None:
    assert _feed(tmp_path, _Gh()).read_finished_flows() == ()
