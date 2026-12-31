from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.orchestration.project_board_rest import read_project_board_rest
from sandbox_executor.orchestration.slot_card_feed import ProjectCardFeed
from sandbox_executor.orchestration.work_queue import WorkEntry

_PROJECT = ("holon-org", 7)
_REPO = "holon-org/holon-repo"
_STATUS_FIELD_ID = 4242
_FIELDS_PAYLOAD = [{"id": 1001, "name": "Title"}, {"id": _STATUS_FIELD_ID, "name": "Status"}]


def _rest_item(number: int, *, status: str | None = "Ready", body: str | None = "", **extra: Any) -> dict[str, Any]:
    status_value = {"name": {"raw": status}} if status is not None else None
    content: dict[str, Any] = {
        "number": number,
        "state": extra.get("state", "open"),
        "repository": {"full_name": extra.get("repo", _REPO)},
        "labels": [{"name": label} for label in (extra.get("labels") or [])],
        "body": body,
    }
    return {
        "id": 9000 + number,
        "content_type": extra.get("content_type", "Issue"),
        "content": content,
        "fields": [{"id": _STATUS_FIELD_ID, "name": "Status", "value": status_value}],
    }


def _listing_item(number: int, *, status: str | None = "Ready", body: str | None = "", **extra: Any) -> dict[str, Any]:
    content: dict[str, Any] = {
        "type": extra.get("content_type", "Issue"),
        "number": number,
        "repository": extra.get("repo", _REPO),
        "state": extra.get("state", "OPEN"),
    }
    if body is not None:
        content["body"] = body
    return {"status": status, "labels": list(extra.get("labels") or []), "content": content}


def _intent_files(intent_dir: Path, entry: WorkEntry) -> tuple[str, str]:
    return str(intent_dir / f"{entry.entry_id}.json"), str(intent_dir / f"{entry.entry_id}.cov")


def _make_gh(
    fields_response: subprocess.CompletedProcess[str],
    items_response: subprocess.CompletedProcess[str],
) -> tuple[list[list[str]], Any]:
    calls: list[list[str]] = []

    def runner(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        recorded = list(args)
        calls.append(recorded)
        if recorded == ["api", "/orgs/holon-org/projectsV2/7/fields"]:
            return fields_response
        if recorded == [
            "api",
            "--paginate",
            f"/orgs/holon-org/projectsV2/7/items?per_page=100&fields={_STATUS_FIELD_ID}",
        ]:
            return items_response
        raise AssertionError(f"unexpected gh call: {recorded}")

    return calls, runner


def _feed_from_items(
    items: list[dict[str, Any]], tmp_path: Path, only_cards: frozenset[int] | None = None
) -> tuple[list[str], tuple[dict[str, object], ...]]:
    reports: list[str] = []

    def gh(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        assert args[:2] == ["project", "item-list"]
        return subprocess.CompletedProcess(
            ["gh"], 0, stdout=json.dumps({"items": items, "totalCount": len(items)}), stderr=""
        )

    feed = ProjectCardFeed(
        gh=gh,
        project=_PROJECT,
        repo=_REPO,
        intent_dir=tmp_path,
        intent_files=_intent_files,
        only_cards=only_cards,
        report=reports.append,
    )
    return reports, feed.read_intent_cards()


@pytest.mark.parametrize("joined", [True, False])
def test_multipage_board_preserves_all_cards_in_two_api_calls(joined: bool) -> None:
    page1 = [_rest_item(11, body="first"), _rest_item(12, status="In Progress")]
    page2 = [_rest_item(13, labels=["unmet-acceptance"]), _rest_item(14, body=None)]
    payload = json.dumps(page1 + page2) if joined else f"{json.dumps(page1)}\n{json.dumps(page2)}"
    calls, gh = _make_gh(
        subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps(_FIELDS_PAYLOAD), stderr=""),
        subprocess.CompletedProcess(["gh"], 0, stdout=payload, stderr=""),
    )

    result = read_project_board_rest(gh, _PROJECT)

    assert result.refusal_reason is None
    assert result.items is not None
    assert [item["content"]["number"] for item in result.items] == [11, 12, 13, 14]
    assert result.items[2]["labels"] == ["unmet-acceptance"]
    assert result.items[3]["content"]["body"] == ""
    assert calls == [
        ["api", "/orgs/holon-org/projectsV2/7/fields"],
        ["api", "--paginate", f"/orgs/holon-org/projectsV2/7/items?per_page=100&fields={_STATUS_FIELD_ID}"],
    ]


def test_skips_non_ready_closed_prs_drafts_unreadable_and_other_repo_items(tmp_path: Path) -> None:
    draft_item = {
        "id": 9901,
        "content_type": "DraftIssue",
        "content": None,
        "fields": [{"id": _STATUS_FIELD_ID, "name": "Status", "value": {"name": {"raw": "Ready"}}}],
    }
    unreadable_content = {
        "id": 9902,
        "content_type": "Issue",
        "fields": [{"id": _STATUS_FIELD_ID, "name": "Status", "value": {"name": {"raw": "Ready"}}}],
    }
    missing_body = {
        "id": 9903,
        "content_type": "Issue",
        "content": {"number": 20, "state": "open", "repository": {"full_name": _REPO}, "labels": []},
        "fields": [{"id": _STATUS_FIELD_ID, "name": "Status", "value": {"name": {"raw": "Ready"}}}],
    }
    raw_items = [
        _rest_item(1, status="Todo"),
        _rest_item(2, status="Ready", state="closed"),
        _rest_item(3, status="Ready", content_type="PullRequest"),
        draft_item,
        unreadable_content,
        _rest_item(4, status="Ready", repo="other-org/other-repo"),
        _rest_item(5, status="Ready", body=None),
        missing_body,
    ]
    _, gh = _make_gh(
        subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps(_FIELDS_PAYLOAD), stderr=""),
        subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps(raw_items), stderr=""),
    )

    result = read_project_board_rest(gh, _PROJECT)

    assert result.refusal_reason is None
    assert result.items is not None
    _, cards = _feed_from_items(result.items, tmp_path)
    assert [card["entry_id"] for card in cards] == ["5", "20"]


def test_parity_between_rest_and_project_item_list_with_and_without_only_cards(tmp_path: Path) -> None:
    parent_body = "- [ ] First part (slice: a)\n- [ ] Second part (slice: b)"
    blocked_body = "## Blocked\n- #99\n- ~~#88~~"
    ready_body = "Implement feature"
    (tmp_path / "101.json").write_text(json.dumps({"scope": ["src/a.py (new)"]}), encoding="utf-8")
    (tmp_path / "101.cov").write_text("ok", encoding="utf-8")

    rest_items = [
        _rest_item(101, status="Ready", body=ready_body, labels=["unmet-acceptance"]),
        _rest_item(102, status="Ready", body=parent_body),
        _rest_item(103, status="Ready", body=blocked_body),
        _rest_item(104, status="Todo", body="waiting"),
        _rest_item(105, status="Ready", state="closed", body="done"),
        _rest_item(106, status="Ready", body=None),
    ]
    listing_items = [
        _listing_item(101, status="Ready", body=ready_body, labels=["unmet-acceptance"]),
        _listing_item(102, status="Ready", body=parent_body),
        _listing_item(103, status="Ready", body=blocked_body),
        _listing_item(104, status="Todo", body="waiting"),
        _listing_item(105, status="Ready", state="CLOSED", body="done"),
        _listing_item(106, status="Ready", body=None),
    ]
    _, gh = _make_gh(
        subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps(_FIELDS_PAYLOAD), stderr=""),
        subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps(rest_items), stderr=""),
    )
    rest_result = read_project_board_rest(gh, _PROJECT)
    assert rest_result.items is not None

    _, rest_cards = _feed_from_items(rest_result.items, tmp_path)
    _, listing_cards = _feed_from_items(listing_items, tmp_path)
    assert rest_cards == listing_cards
    assert [card["entry_id"] for card in rest_cards] == ["101", "103", "106"]
    assert rest_cards[0]["acceptance_unmet"] is True
    assert rest_cards[1]["blocked_by"] == ["#99"]

    selected = frozenset({101, 102, 103, 104, 105, 999})
    rest_reports, rest_only = _feed_from_items(rest_result.items, tmp_path, only_cards=selected)
    listing_reports, listing_only = _feed_from_items(listing_items, tmp_path, only_cards=selected)
    assert rest_only == listing_only
    assert rest_reports == listing_reports
    assert rest_reports == [
        "watch-slots: --card 102 not picked: parent card",
        "watch-slots: --card 103 not picked: blocked by #99",
        "watch-slots: --card 104 not picked: status is Todo, not Ready",
        "watch-slots: --card 105 not picked: not an open issue",
        "watch-slots: --card 999 not picked: not on the project",
    ]


@pytest.mark.parametrize(
    ("fields_resp", "items_resp", "expected_fragment"),
    [
        (
            subprocess.CompletedProcess(
                ["gh"], 1, stdout="", stderr="gh: Resource not accessible by integration (HTTP 403)"
            ),
            subprocess.CompletedProcess(["gh"], 0, stdout="", stderr=""),
            "HTTP 403",
        ),
        (
            subprocess.CompletedProcess(["gh"], 1, stdout="", stderr="gh: Not Found (HTTP 404)"),
            subprocess.CompletedProcess(["gh"], 0, stdout="", stderr=""),
            "HTTP 404",
        ),
        (
            subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps(_FIELDS_PAYLOAD), stderr=""),
            subprocess.CompletedProcess(["gh"], 1, stdout="", stderr="gh: Internal Server Error (HTTP 500)"),
            "HTTP 500",
        ),
        (
            subprocess.CompletedProcess(["gh"], 0, stdout="<html>bad gateway</html>", stderr=""),
            subprocess.CompletedProcess(["gh"], 0, stdout="", stderr=""),
            "invalid JSON",
        ),
        (
            subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps(_FIELDS_PAYLOAD), stderr=""),
            subprocess.CompletedProcess(["gh"], 0, stdout="not json", stderr=""),
            "invalid or truncated JSON",
        ),
        (
            subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps(_FIELDS_PAYLOAD), stderr=""),
            subprocess.CompletedProcess(["gh"], 0, stdout='[{"id": 1}', stderr=""),
            "invalid or truncated JSON",
        ),
        (
            subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps(_FIELDS_PAYLOAD), stderr=""),
            subprocess.CompletedProcess(["gh"], 0, stdout=f'{json.dumps([_rest_item(1)])}\n[{{"id": 2', stderr=""),
            "invalid or truncated JSON",
        ),
        (
            subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps([{"id": 1, "name": "Title"}]), stderr=""),
            subprocess.CompletedProcess(["gh"], 0, stdout="", stderr=""),
            "Status field not found",
        ),
        (
            subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps(_FIELDS_PAYLOAD), stderr=""),
            subprocess.CompletedProcess(
                ["gh"],
                0,
                stdout=json.dumps([{"id": 1, "content_type": "Issue", "content": {"number": 1}}]),
                stderr="",
            ),
            "missing Status column",
        ),
        (
            subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps(_FIELDS_PAYLOAD), stderr=""),
            subprocess.CompletedProcess(
                ["gh"],
                0,
                stdout=json.dumps(
                    [
                        {
                            "id": 1,
                            "content_type": "Issue",
                            "content": {"number": 1},
                            "fields": [{"id": 1001, "name": "Title"}],
                        }
                    ]
                ),
                stderr="",
            ),
            "missing Status column",
        ),
    ],
)
def test_refusals_never_return_empty_or_partial_board(
    fields_resp: subprocess.CompletedProcess[str],
    items_resp: subprocess.CompletedProcess[str],
    expected_fragment: str,
) -> None:
    _, gh = _make_gh(fields_resp, items_resp)

    result = read_project_board_rest(gh, _PROJECT)

    assert result.items is None
    assert result.refusal_reason is not None
    assert expected_fragment in result.refusal_reason


def test_gh_spawn_error_returns_redacted_refusal() -> None:
    token = "ghp_" + "A" * 36

    def failing_gh(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        del args
        raise OSError(f"cannot run gh with Authorization: Bearer {token}\nsecond line")

    result = read_project_board_rest(failing_gh, _PROJECT)

    assert result.items is None
    assert result.refusal_reason is not None
    assert token not in result.refusal_reason
    assert "\n" not in result.refusal_reason


def test_refusal_redacts_credentials_from_gh_stderr() -> None:
    token = "ghp_" + "B" * 36
    stderr = f"gh: HTTP 401 Authorization: Bearer {token}\ndetail line"
    _, gh = _make_gh(
        subprocess.CompletedProcess(["gh"], 1, stdout="", stderr=stderr),
        subprocess.CompletedProcess(["gh"], 0, stdout="", stderr=""),
    )

    result = read_project_board_rest(gh, _PROJECT)

    assert result.items is None
    assert result.refusal_reason is not None
    assert token not in result.refusal_reason
    assert "\n" not in result.refusal_reason


def test_repository_url_fallback_and_rest_parity(tmp_path: Path) -> None:
    def rest_issue_with_url(
        number: int,
        repository_url: str | None,
        *,
        status: str = "Ready",
        body: str = "",
        labels: list[str] | None = None,
    ) -> dict[str, Any]:
        content: dict[str, Any] = {
            "number": number,
            "state": "open",
            "labels": [{"name": label} for label in (labels or [])],
            "body": body,
        }
        if repository_url is not None:
            content["repository_url"] = repository_url
        return {
            "id": 9500 + number,
            "content_type": "Issue",
            "content": content,
            "fields": [{"id": _STATUS_FIELD_ID, "name": "Status", "value": {"name": {"raw": status}}}],
        }

    rest_items = [
        rest_issue_with_url(
            201, f"https://api.github.com/repos/{_REPO}", body="github api", labels=["unmet-acceptance"]
        ),
        rest_issue_with_url(202, f"https://ghe.example.com/api/v3/repos/{_REPO}/", body="enterprise url"),
        rest_issue_with_url(203, "https://api.github.com/repos/other-org/other-repo", body="other repo"),
        rest_issue_with_url(204, "https://api.github.com/users/holon-org", body="invalid url"),
        rest_issue_with_url(205, f"https://api.github.com/repos/{_REPO}", status="Todo", body="not ready"),
        rest_issue_with_url(206, None, body="missing repo"),
    ]
    listing_items = [
        _listing_item(201, body="github api", labels=["unmet-acceptance"]),
        _listing_item(202, body="enterprise url"),
        _listing_item(203, repo="other-org/other-repo", body="other repo"),
        _listing_item(205, status="Todo", body="not ready"),
    ]
    _, gh = _make_gh(
        subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps(_FIELDS_PAYLOAD), stderr=""),
        subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps(rest_items), stderr=""),
    )

    result = read_project_board_rest(gh, _PROJECT)

    assert result.refusal_reason is None
    assert result.items is not None
    assert [item["content"]["repository"] for item in result.items] == [
        _REPO,
        _REPO,
        "other-org/other-repo",
        None,
        _REPO,
        None,
    ]
    _, rest_cards = _feed_from_items(result.items, tmp_path)
    _, listing_cards = _feed_from_items(listing_items, tmp_path)
    assert rest_cards == listing_cards
    assert [card["entry_id"] for card in rest_cards] == ["201", "202"]
    assert rest_cards[0]["acceptance_unmet"] is True
