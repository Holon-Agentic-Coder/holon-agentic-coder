from __future__ import annotations

import json
import logging
import subprocess
from typing import Any

import pytest
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.pr_body_limit import (
    FILES_IN_SCOPE_HEADING,
    GITHUB_PR_BODY_LIMIT,
    file_list_within_body_limit,
)

DEPENDENCIES = "<!-- dependencies:start -->\n\n## Dependencies\n\n- Blocked by: #1\n\n<!-- dependencies:end -->"
LIMITS = "<!-- accepted-limits:start -->\n## Accepted Limits\n\nNone.\n<!-- accepted-limits:end -->"
GENERATED = "## Summary\nNew.\n\n## References\nNone\n"


class StoredPullRequest:
    def __init__(self, body: str | None, *, event_hub: bool = False) -> None:
        self.body = body
        self.edits: list[list[str]] = []
        self.event_client = self if event_hub else None

    def read_prs(self, pr_number: int | None = None, *, repo: str | None = None) -> dict[str, Any]:
        return {"prs": [{"number": 9, "title": "Old", "state": "open", "headRefName": "feat"}]}

    def __call__(self, argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[1:3] == ["pr", "edit"]:
            self.edits.append(argv)
            if "--body" in argv:
                self.body = argv[argv.index("--body") + 1]
            return subprocess.CompletedProcess(argv, 0, "", "")
        if self.body is None and argv[-1] == "body":
            return subprocess.CompletedProcess(argv, 1, "", "HTTP 502")
        view = {"number": 9, "title": "Old", "state": "OPEN", "body": self.body}
        return subprocess.CompletedProcess(argv, 0, json.dumps(view), "")

    def update(self, generated: str) -> str | None:
        adapter = GitHubAdapter("/repo", run=self, which=lambda _: "/usr/bin/gh", event_client=self.event_client)
        action, number, result = adapter.open_or_update("feat", "main", "Title", generated)
        assert (action, number, result.ok) == ("edit", 9, True)
        return self.body


def _list_of_files(count: int) -> str:
    return "\n".join([FILES_IN_SCOPE_HEADING, *(f"- `src/module_{index:05d}.py`" for index in range(count))])


def _with_file_list(count: int) -> str:
    return f"## Summary\nNew.\n\n{_list_of_files(count)}\n\n## References\nNone\n"


@pytest.mark.parametrize("line_end", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_marked_sections_are_kept_wherever_they_stood(line_end: str) -> None:
    stored = f"{LIMITS}\n\n## Summary\nOld.\n\n{DEPENDENCIES}\n\n## References\nOld\n".replace("\n", line_end)

    assert StoredPullRequest(stored).update(GENERATED) == f"{GENERATED}\n{LIMITS}\n\n{DEPENDENCIES}\n"


def test_repeated_updates_add_nothing() -> None:
    pull_request = StoredPullRequest(f"Old.\n\n{DEPENDENCIES}\n")
    first = pull_request.update(GENERATED)

    assert first == pull_request.update(GENERATED) == f"{GENERATED}\n{DEPENDENCIES}\n"


def test_the_event_hub_view_without_a_body_does_not_drop_a_section() -> None:
    pull_request = StoredPullRequest(f"Old.\n\n{DEPENDENCIES}\n", event_hub=True)

    assert pull_request.update(GENERATED) == f"{GENERATED}\n{DEPENDENCIES}\n"


def test_a_body_that_cannot_be_read_stays_as_it_is(caplog: pytest.LogCaptureFixture) -> None:
    pull_request = StoredPullRequest(None, event_hub=True)

    with caplog.at_level(logging.WARNING):
        pull_request.update(GENERATED)

    assert pull_request.edits == [["gh", "pr", "edit", "feat", "--title", "Title"]]
    assert "could not be read" in caplog.text


@pytest.mark.parametrize(
    "stored",
    [
        "## Dependencies\n\n- unmarked",
        "The block between `<!-- dependencies:start -->` and `<!-- dependencies:end -->` is kept.",
        "<!-- dependencies:start -->\nnever ended",
        "<!-- dependencies:end -->\n<!-- dependencies:start -->",
        "<!-- dependencies:start -->\nended by another name\n<!-- limits:end -->",
    ],
    ids=["no markers", "markers inside a sentence", "no end", "end before start", "another name"],
)
def test_text_that_is_no_marked_section_is_replaced(stored: str) -> None:
    assert StoredPullRequest(stored).update(GENERATED) == GENERATED


def test_an_unended_marker_does_not_swallow_the_text_before_the_next_section() -> None:
    stored = f"<!-- dependencies:start -->\nOld text of the flow.\n\n{DEPENDENCIES}\n"

    assert StoredPullRequest(stored).update(GENERATED) == f"{GENERATED}\n{DEPENDENCIES}\n"


def test_a_section_the_flow_wrote_itself_is_not_added_twice() -> None:
    generated = f"## Summary\nKeep this:\n\n{LIMITS}\n"
    pull_request = StoredPullRequest(f"{generated}\n{DEPENDENCIES}\n")

    assert pull_request.update(generated) == f"{generated}\n{DEPENDENCIES}\n"


def test_a_body_over_the_limit_loses_files_of_the_generated_list_and_no_section() -> None:
    quoting = f"<!-- notes:start -->\n{_list_of_files(3)}\n<!-- notes:end -->"
    generated = file_list_within_body_limit(_with_file_list(5000))

    updated = StoredPullRequest(f"Old.\n\n{DEPENDENCIES}\n\n{quoting}\n").update(generated)

    assert updated is not None and updated.endswith(f"\n{DEPENDENCIES}\n\n{quoting}\n")
    assert len(updated.encode()) <= GITHUB_PR_BODY_LIMIT < len(f"{generated}\n{DEPENDENCIES}\n\n{quoting}\n".encode())
    assert updated.count("- Not listed: ") == 1


def test_a_body_that_cannot_be_shortened_enough_stays_as_it_is(caplog: pytest.LogCaptureFixture) -> None:
    large = f"<!-- notes:start -->\n{'x' * (GITHUB_PR_BODY_LIMIT - 100)}\n<!-- notes:end -->\n"
    pull_request = StoredPullRequest(large)

    with caplog.at_level(logging.WARNING):
        assert pull_request.update(f"## Summary\n{'y' * 200}\n") == large

    assert "too long with its kept sections" in caplog.text
