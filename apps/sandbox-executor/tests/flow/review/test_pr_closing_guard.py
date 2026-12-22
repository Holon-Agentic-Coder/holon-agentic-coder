from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.flow.github.watch_merges import MergeWatchError
from sandbox_executor.flow.review import pr_closing_guard
from sandbox_executor.flow.review.pr_closing_guard import (
    foreign_closing_issues,
    guard_closing_issue,
    refusal_message,
)
from sandbox_executor.transient_infra import is_transient_infra_failure

LAUNCHED = "octo/hac#12"
ORIGIN = "octo/hac"
KEYWORDS = ("close", "closes", "closed", "fix", "fixes", "fixed", "resolve", "resolves", "resolved")


@pytest.mark.parametrize("keyword", KEYWORDS)
@pytest.mark.parametrize("spelling", [str.lower, str.title, str.upper])
@pytest.mark.parametrize("colon", ["", ":"])
def test_every_closing_keyword_closing_another_issue_is_foreign(keyword, spelling, colon):
    body = f"## Linked Issue\n\n{spelling(keyword)}{colon} #7\n"

    assert foreign_closing_issues(body, LAUNCHED, ORIGIN) == ["octo/hac#7"]


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ("#7", "octo/hac#7"),
        ("hac#7", "octo/hac#7"),
        ("other#7", "octo/other#7"),
        ("octo/hac#7", "octo/hac#7"),
        ("acme/tools#12", "acme/tools#12"),
        ("https://github.com/octo/hac/issues/7", "octo/hac#7"),
        ("http://github.com/octo/hac/issues/7", "octo/hac#7"),
    ],
)
def test_every_reference_form_is_qualified_with_the_origin(reference, expected):
    assert foreign_closing_issues(f"Closes {reference}", LAUNCHED, ORIGIN) == [expected]


@pytest.mark.parametrize(
    "reference",
    ["#12", "hac#12", "octo/hac#12", "OCTO/HAC#12", "https://github.com/octo/hac/issues/12", "HAC#12"],
)
def test_closing_only_the_launched_issue_is_not_foreign(reference):
    assert foreign_closing_issues(f"Fixes {reference}\n", LAUNCHED, ORIGIN) == []


@pytest.mark.parametrize(
    "body",
    [
        "Refs #7",
        "Supersedes #7",
        "Related to #7",
        "prefix #7",
        "disclosed #7",
        "un-fixed #7",
        "path/closes #7",
        "Closes #12, #7",
        "Closes #0",
        "Closes\n",
        "",
    ],
)
def test_non_closing_words_and_embedded_keywords_are_ignored(body):
    assert foreign_closing_issues(body, LAUNCHED, ORIGIN) == []


def test_several_foreign_issues_are_reported_once_in_order_of_appearance():
    body = "Closes #9\nFixes octo/hac#3\nresolved #9\nCloses OCTO/HAC#3\nCloses #12\nFixed acme/x#1"

    assert foreign_closing_issues(body, LAUNCHED, ORIGIN) == ["octo/hac#9", "octo/hac#3", "acme/x#1"]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("Closes #12", []),
        ("Closes #7", ["#7"]),
        ("Closes hac#12", []),
        ("Closes HAC#12", []),
        ("Closes other#12", ["other#12"]),
        ("Closes octo/hac#12", []),
        ("Closes acme/hac#12", ["acme/hac#12"]),
    ],
)
def test_an_unknown_origin_compares_bare_references_by_number(body, expected):
    assert foreign_closing_issues(body, LAUNCHED, None) == expected


def test_refusal_message_names_both_issues_and_is_not_transient():
    message = refusal_message(LAUNCHED, ["octo/hac#7", "acme/x#1"])

    assert LAUNCHED in message
    assert "octo/hac#7" in message
    assert "acme/x#1" in message
    assert not is_transient_infra_failure(message)


class _RecordingCreate:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.result = {"attempted": True, "success": True, "action": "create", "pr_number": 5}

    def __call__(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append((args, kwargs))
        return self.result


def _pin_origin(monkeypatch, origin: str = ORIGIN) -> list[str | None]:
    seen: list[str | None] = []

    def fake_repo_from_remote(worktree: str | None = None) -> str:
        seen.append(worktree)
        return origin

    monkeypatch.setattr(pr_closing_guard, "repo_from_remote", fake_repo_from_remote)
    return seen


def test_guard_refuses_a_foreign_body_without_calling_create(monkeypatch):
    seen = _pin_origin(monkeypatch)
    create = _RecordingCreate()
    guarded = guard_closing_issue(create, SimpleNamespace(closing_issue=LAUNCHED, target_worktree="/work/tree"))

    result = guarded("/repo", "feature/x", "main", "title", "Closes #7", None, github=None)

    assert create.calls == []
    assert seen == ["/work/tree"]
    assert result == {
        "attempted": True,
        "success": False,
        "action": "refused",
        "pr_number": None,
        "output": refusal_message(LAUNCHED, ["octo/hac#7"]),
        "pr_url": None,
    }


@pytest.mark.parametrize(
    ("closing_issue", "args", "kwargs"),
    [
        (LAUNCHED, ("/repo", "feature/x", "main", "title", "Closes #12\nRefs #7", None), {"github": None}),
        (LAUNCHED, ("/repo", "feature/x"), {"title": "t", "body": "Closes octo/hac#12", "github": None}),
        (None, ("/repo", "feature/x", "main", "title", "Closes #7", None), {"github": None}),
    ],
)
def test_guard_delegates_unchanged_when_nothing_foreign_is_closed(monkeypatch, closing_issue, args, kwargs):
    _pin_origin(monkeypatch)
    create = _RecordingCreate()
    guarded = guard_closing_issue(create, SimpleNamespace(closing_issue=closing_issue, target_worktree="/work/tree"))

    assert guarded(*args, **kwargs) is create.result
    assert create.calls == [(args, kwargs)]


def test_guard_reads_a_keyword_body_and_refuses_it(monkeypatch):
    _pin_origin(monkeypatch)
    create = _RecordingCreate()
    guarded = guard_closing_issue(create, SimpleNamespace(closing_issue=LAUNCHED, target_worktree="/work/tree"))

    result = guarded("/repo", "feature/x", body="Resolves #7")

    assert create.calls == []
    assert result["action"] == "refused"


def test_a_body_without_closing_keywords_resolves_no_origin(monkeypatch):
    seen = _pin_origin(monkeypatch)
    create = _RecordingCreate()

    guarded = guard_closing_issue(create, SimpleNamespace(closing_issue=LAUNCHED, target_worktree="/work/tree"))
    guarded("/repo", "b", "main", "t", "Refs #7", None)

    assert seen == []
    assert len(create.calls) == 1


@pytest.mark.parametrize("error", [MergeWatchError("no origin"), OSError("git missing")])
def test_an_unreadable_origin_still_compares_bare_numbers(monkeypatch, error):
    def failing_repo_from_remote(worktree: str | None = None) -> str:
        raise error

    monkeypatch.setattr(pr_closing_guard, "repo_from_remote", failing_repo_from_remote)
    create = _RecordingCreate()
    guarded = guard_closing_issue(create, SimpleNamespace(closing_issue=LAUNCHED, target_worktree="/work/tree"))

    refused = guarded("/repo", "b", "main", "t", "Closes #7", None)
    delegated = guarded("/repo", "b", "main", "t", "Closes #12", None)

    assert refused["output"] == refusal_message(LAUNCHED, ["#7"])
    assert delegated is create.result
    assert len(create.calls) == 1


def test_a_missing_target_worktree_never_reads_the_origin(monkeypatch):
    seen = _pin_origin(monkeypatch)
    create = _RecordingCreate()
    guarded = guard_closing_issue(create, SimpleNamespace(closing_issue=LAUNCHED, target_worktree=None))

    result = guarded("/repo", "b", "main", "t", "Closes #7", None)

    assert seen == []
    assert result["output"] == refusal_message(LAUNCHED, ["#7"])
