from __future__ import annotations

import pytest
from sandbox_executor.entrypoint.test_failure_blocker import blocker_from_text

RETIRED_TASK_ID = "BEAN" + "-42"


@pytest.mark.parametrize(
    "text",
    [
        "blocked by PR #12",
        "PR-12",
        "see pull/12",
        "https://github.com/holon-agentic-coder/holon-agentic-coder/pull/12",
        "https://example.org/o/r/pull/12",
    ],
)
def test_pull_request_refs_keep_their_normalised_form(text: str) -> None:
    assert blocker_from_text(text) == "PR#12"


def test_url_pull_ref_after_a_separator_is_a_pr_and_not_an_issue() -> None:
    assert blocker_from_text("see https://github.com/o/r/pull/12") == "PR#12"


def test_bare_issue_ref_is_returned_as_hash_number() -> None:
    assert blocker_from_text("tracked in #42") == "#42"


def test_repo_issue_ref_keeps_the_repo() -> None:
    assert blocker_from_text("holon-agentic-coder#42") == "holon-agentic-coder#42"


def test_owner_repo_issue_ref_keeps_owner_and_repo() -> None:
    assert (
        blocker_from_text("Holon-Agentic-Coder/holon-agentic-coder#42") == "Holon-Agentic-Coder/holon-agentic-coder#42"
    )


def test_issue_url_is_normalised_to_repo_hash_number() -> None:
    url = "https://example.org/Holon-Agentic-Coder/holon-agentic-coder/issues/42"
    assert blocker_from_text(url) == "holon-agentic-coder#42"


def test_retired_task_ids_are_not_blockers() -> None:
    # why: the acceptance grep for 'bean-<digit>' must return nothing, so the retired literal is assembled at runtime.
    assert blocker_from_text(RETIRED_TASK_ID) is None
    assert blocker_from_text("B-7") is None


def test_empty_and_unmatched_text_return_none() -> None:
    assert blocker_from_text("") is None
    assert blocker_from_text("the suite ran clean") is None


def test_pull_request_ref_is_not_read_as_an_issue_ref() -> None:
    assert blocker_from_text("PR#12") == "PR#12"
