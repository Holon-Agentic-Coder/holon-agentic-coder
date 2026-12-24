from __future__ import annotations

import pytest
from sandbox_executor.flow.github.pr_links import (
    IssueReference,
    PullRequestLinks,
    link_lines,
    parse_issue_reference,
    pull_request_links,
    qualify_issue_reference,
    repo_name_from_pull_request_url,
    superseded_by_sentence,
)

ORIGIN = "Holon-Agentic-Coder/holon-agentic-coder"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("#7", IssueReference(None, None, 7)),
        (" holon-coherence#12 ", IssueReference(None, "holon-coherence", 12)),
        ("Holon-Agentic-Coder/holon.agentic_coder#3", IssueReference("Holon-Agentic-Coder", "holon.agentic_coder", 3)),
    ],
)
def test_parse_accepts_the_three_forms(text, expected):
    assert parse_issue_reference(text) == expected


@pytest.mark.parametrize(
    "text",
    ["0", "7", "#0", "#-3", "a/b/c#1", "owner/#1", "/repo#1", "", "   ", "https://github.com/o/r/issues/1", "#1x"],
)
def test_parse_rejects_other_values_naming_the_forms(text):
    with pytest.raises(ValueError, match=r"<repo>#<number>, <owner>/<repo>#<number> or #<number>"):
        parse_issue_reference(text)


@pytest.mark.parametrize(
    ("text", "origin", "expected"),
    [
        ("octo/widgets#5", None, "octo/widgets#5"),
        ("octo/widgets#5", ORIGIN, "octo/widgets#5"),
        ("holon-coherence#5", ORIGIN, "Holon-Agentic-Coder/holon-coherence#5"),
        ("#5", ORIGIN, "Holon-Agentic-Coder/holon-agentic-coder#5"),
    ],
)
def test_qualify_uses_the_origin_only_when_the_owner_is_missing(text, origin, expected):
    assert qualify_issue_reference(parse_issue_reference(text), origin) == expected


@pytest.mark.parametrize("text", ["#5", "widgets#5"])
def test_qualify_without_origin_names_the_fix(text):
    with pytest.raises(ValueError, match=r"add a github.com 'origin' remote.*--issue <owner>/<repo>#<number>"):
        qualify_issue_reference(parse_issue_reference(text), None)


def test_links_are_sorted_deduplicated_and_positive():
    links = pull_request_links("octo/widgets#5", [12, 5, 5, 0, -1, True, "9"])
    assert links == PullRequestLinks(closing_issue="octo/widgets#5", superseded=(5, 12))
    assert not links.is_empty


@pytest.mark.parametrize("closing_issue", [None, "", "#5", "widgets#5", 5, "octo/widgets#0"])
def test_links_drop_a_non_canonical_issue(closing_issue):
    links = pull_request_links(closing_issue, [])
    assert links.closing_issue is None
    assert links.is_empty


def test_link_lines_put_the_closing_line_last():
    links = pull_request_links("octo/widgets#5", [12, 5])
    assert link_lines(links, []) == ["Supersedes #5", "Supersedes #12", "Closes octo/widgets#5"]


def test_link_lines_skip_identical_existing_lines():
    links = pull_request_links("octo/widgets#5", [5])
    assert link_lines(links, ["Supersedes #5", "Closes #5"]) == ["Closes octo/widgets#5"]


def test_link_lines_skip_the_closed_work_item_of_the_origin():
    links = pull_request_links(f"{ORIGIN}#42", [5], ORIGIN)
    assert link_lines(links, [], 42) == ["Supersedes hac#5"]
    assert link_lines(links, [], 7) == ["Supersedes hac#5", f"Closes {ORIGIN}#42"]
    assert link_lines(pull_request_links(f"{ORIGIN}#42", []), [], 42) == [f"Closes {ORIGIN}#42"]


@pytest.mark.parametrize(
    ("origin", "short"),
    [
        ("Holon-Agentic-Coder/holon-agentic-coder", "hac"),
        ("Holon-Agentic-Coder/holon-coherence", "coh"),
        ("octo/widgets", "widgets"),
    ],
)
def test_link_lines_name_the_origin_short_repo(origin, short):
    links = pull_request_links(None, [12, 5, 5, 0], origin)
    assert link_lines(links, []) == [f"Supersedes {short}#5", f"Supersedes {short}#12"]


def test_link_lines_without_origin_keep_the_bare_form():
    assert link_lines(pull_request_links(None, [5], None), []) == ["Supersedes #5"]


def test_link_lines_skip_an_existing_short_line():
    links = pull_request_links(None, [5, 12], ORIGIN)
    assert link_lines(links, ["Supersedes hac#5"]) == ["Supersedes hac#12"]


def test_link_lines_skip_the_closed_work_item_whatever_the_slug_casing():
    links = pull_request_links(f"{ORIGIN.lower()}#42", [], ORIGIN)
    assert link_lines(links, [], 42) == []


def test_link_lines_are_empty_without_links():
    assert link_lines(pull_request_links(None, []), ["anything"]) == []


@pytest.mark.parametrize(
    ("name", "short"),
    [("holon-agentic-coder", "hac"), ("holon-coherence", "coh"), ("widgets", "widgets")],
)
def test_the_link_lines_shorten_known_repository_names(name, short):
    url = f"https://github.com/octo/{name}/pull/9"
    assert link_lines(pull_request_links(None, [5], f"octo/{name}"), []) == [f"Supersedes {short}#5"]
    assert superseded_by_sentence(7, url) == f"Superseded by {short}#7: {url}"


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://github.com/octo/widgets/pull/9", "widgets"),
        ("https://gitlab.com/octo/widgets/pull/9", None),
        ("https://github.com/octo/widgets/issues/9", None),
        (None, None),
    ],
)
def test_repo_name_from_pull_request_url(url, name):
    assert repo_name_from_pull_request_url(url) == name


@pytest.mark.parametrize(
    ("url", "sentence"),
    [
        (
            "https://github.com/Holon-Agentic-Coder/holon-agentic-coder/pull/77",
            "Superseded by hac#77: https://github.com/Holon-Agentic-Coder/holon-agentic-coder/pull/77",
        ),
        (
            "https://github.com/Holon-Agentic-Coder/holon-coherence/pull/77",
            "Superseded by coh#77: https://github.com/Holon-Agentic-Coder/holon-coherence/pull/77",
        ),
        (
            "https://github.com/octo/widgets/pull/77",
            "Superseded by widgets#77: https://github.com/octo/widgets/pull/77",
        ),
        (None, "Superseded by #77"),
        ("https://example.com/octo/widgets/pull/77", "Superseded by #77"),
    ],
)
def test_superseded_by_sentence(url, sentence):
    assert superseded_by_sentence(77, url) == sentence
