from __future__ import annotations

import pytest
from sandbox_executor.issue_intent import IssueIntentError, acceptance_items, intent_from_issue


def _body(*lines: str) -> str:
    return "\n".join(lines)


def test_unticked_items_are_returned_in_order_and_stripped():
    body = _body("## Acceptance", "- [ ] first  ", "- [ ]   second", "- [ ] third\t")
    assert acceptance_items(body) == ["first", "second", "third"]


def test_ticked_plain_bullet_and_other_section_items_are_skipped():
    body = _body(
        "## Scope",
        "- [ ] not acceptance",
        "## Acceptance",
        "- [x] done lower",
        "- [X] done upper",
        "- plain bullet",
        "- [ ] kept",
    )
    assert acceptance_items(body) == ["kept"]


@pytest.mark.parametrize("marker", ["-", "*", "+", "1.", "2)", "10."])
def test_bullet_and_numbered_markers_are_accepted(marker):
    assert acceptance_items(_body("## Acceptance", f"  {marker} [ ] item")) == ["item"]


@pytest.mark.parametrize("line", ["-[ ] no space before box", "- [ ]no space after box", "- [] empty box", "1 [ ] x"])
def test_malformed_checkbox_lines_are_skipped(line):
    assert acceptance_items(_body("## Acceptance", line)) == []


def test_section_ends_at_the_next_heading():
    body = _body("## Acceptance", "- [ ] inside", "### Notes", "- [ ] after")
    assert acceptance_items(body) == ["inside"]


@pytest.mark.parametrize("heading", ["## acceptance criteria", "### ACCEPTANCE", "# Acceptance", "###### Acceptance"])
def test_acceptance_heading_is_matched_case_insensitively_at_any_level(heading):
    assert acceptance_items(_body(heading, "- [ ] item")) == ["item"]


def test_fenced_items_and_headings_are_skipped_and_section_continues_after_the_fence():
    body = _body("## Acceptance", "- [ ] before", "```md", "# heading in fence", "- [ ] fenced", "```", "- [ ] after")
    assert acceptance_items(body) == ["before", "after"]


def test_crlf_bodies_parse_cleanly():
    assert acceptance_items("## Acceptance\r\n- [ ] one\r\n- [ ] two\r\n") == ["one", "two"]


@pytest.mark.parametrize(
    "body",
    [
        _body("## Goal", "- [ ] item"),
        _body("## Acceptance", "- [x] done"),
        "",
    ],
)
def test_no_heading_or_no_unticked_item_gives_an_empty_list(body):
    assert acceptance_items(body) == []


def test_intent_from_issue_returns_exactly_the_three_keys():
    body = _body("## Acceptance", "- [ ] a", "- [x] b", "- [ ] c")
    issue = {"number": 7, "title": "  Seed the intent  ", "body": body}
    intent = intent_from_issue(issue)
    assert set(intent) == {"work_item", "goal", "acceptance_criteria"}
    assert intent == {"work_item": 7, "goal": "Seed the intent", "acceptance_criteria": ["a", "c"]}


@pytest.mark.parametrize("title", ["", "   ", None])
def test_blank_title_is_refused(title):
    with pytest.raises(IssueIntentError, match="the issue has no title"):
        intent_from_issue({"number": 7, "title": title, "body": _body("## Acceptance", "- [ ] a")})


def test_body_without_unticked_acceptance_checkbox_is_refused():
    with pytest.raises(IssueIntentError, match="no unticked acceptance checkbox under its Acceptance heading"):
        intent_from_issue({"number": 7, "title": "t", "body": _body("## Acceptance", "- [x] done")})
