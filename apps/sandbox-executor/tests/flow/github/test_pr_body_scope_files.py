from __future__ import annotations

import re
from typing import Any, NamedTuple

import pytest
from sandbox_executor.flow.github.pr_body_limit import GITHUB_PR_BODY_LIMIT
from sandbox_executor.flow.github.pr_links import PullRequestLinks, pull_request_links
from sandbox_executor.flow.github.pr_metadata import generate_semantic_pr_metadata

_BASE_INTENT: dict[str, Any] = {
    "title": "List declared files",
    "description": "Name the files the change is about.",
    "goal": "- Add a files section",
}

_BOOKKEEPING_BLOCK = (
    "<details>\n"
    "<summary>Bookkeeping files</summary>\n"
    "\n"
    "Changes under `plans/`, `executions/` and `holon-knowledge/` are the flow's own plan, execution notes and"
    " ledger rows; review the files above first.\n"
    "\n"
    "</details>\n"
)


def test_required_files_are_listed_in_order_between_key_changes_and_references() -> None:
    _, body = generate_semantic_pr_metadata(
        {**_BASE_INTENT, "required_files": ["src/a.py", "tests/b.py"], "scope": ["src/only_scope.py"]}
    )

    expected = (
        "## Key Changes\n- Add a files section\n\n"
        "## Files in Scope\n- `src/a.py`\n- `tests/b.py`\n\n" + _BOOKKEEPING_BLOCK + "\n## References\n"
    )
    assert expected in body
    assert "only_scope.py" not in body


def test_bookkeeping_block_follows_the_list_with_the_exact_lines() -> None:
    _, body = generate_semantic_pr_metadata({**_BASE_INTENT, "required_files": ["src/a.py"]})

    assert "- `src/a.py`\n\n" + _BOOKKEEPING_BLOCK in body


def test_scope_is_used_without_required_files_and_new_marks_and_duplicates_are_dropped() -> None:
    _, body = generate_semantic_pr_metadata(
        {**_BASE_INTENT, "scope": ["x.py", "y.py (new)", "y.py", "X.py (NEW) ", "x.py"]}
    )

    assert "## Files in Scope\n- `x.py`\n- `y.py`\n- `X.py`\n\n<details>" in body


def test_new_mark_inside_a_path_is_kept() -> None:
    _, body = generate_semantic_pr_metadata({**_BASE_INTENT, "scope": ["docs/a (new) b.md"]})

    assert "- `docs/a (new) b.md`\n" in body


def test_empty_required_files_falls_back_to_scope() -> None:
    _, body = generate_semantic_pr_metadata(
        {**_BASE_INTENT, "required_files": [], "scope": ["src/from_scope.py (new)"]}
    )

    assert "## Files in Scope\n- `src/from_scope.py`\n\n<details>" in body


@pytest.mark.parametrize(
    "declared",
    [
        {},
        {"required_files": []},
        {"scope": "a.py"},
        {"scope": None},
        {"required_files": ["", "  ", " (new) "]},
        {"required_files": [None, 3]},
    ],
)
def test_body_is_unchanged_without_declared_files(declared: dict[str, Any]) -> None:
    _, body = generate_semantic_pr_metadata({**_BASE_INTENT, **declared})

    assert body == generate_semantic_pr_metadata(dict(_BASE_INTENT))[1]
    assert "Files in Scope" not in body
    assert "Bookkeeping files" not in body


def test_title_is_unchanged_by_declared_files() -> None:
    declared = {**_BASE_INTENT, "required_files": ["src/a.py"], "scope": ["src/a.py (new)"]}

    assert generate_semantic_pr_metadata(declared)[0] == generate_semantic_pr_metadata(dict(_BASE_INTENT))[0]


_ORIGIN = "holon-run/holon-agentic-coder"
_LINKED_INTENT: dict[str, Any] = {**_BASE_INTENT, "work_item": 1906}
_PLAN_METADATA: dict[str, Any] = {
    "plan_id": "P-1798034161-CLA-CF5.2",
    "ev": 53.3625,
    "agent": "claude-agent",
    "model": "claude-fable-5-2",
}
_PLAN_METADATA_BLOCK = (
    "## Plan & Validation Metadata\n"
    "- **Plan ID:** `P-1798034161-CLA-CF5.2`\n"
    "- **Expected Value (EV):** `53.36`\n"
    "- **Agent:** `claude-agent`\n"
    "- **Model:** `claude-fable-5-2`\n"
)
_LINKS_CLOSING_ANOTHER_ISSUE = pull_request_links("other-owner/other-repo#77", [1901, 1902], _ORIGIN)
_LINKS_CLOSING_THE_WORK_ITEM = pull_request_links(f"{_ORIGIN}#1906", [1901, 1902], _ORIGIN)
_NOT_LISTED = re.compile(
    r"^- Not listed: (\d+) more files? \(the full list exceeds GitHub's pull request body limit\)$", re.MULTILINE
)
_QUOTED_FILE_LIST = "## Files in Scope\n- `quoted/one.py`\n- `quoted/two.py`"


class _RenderedFileList(NamedTuple):
    text_before: str
    listed_paths: list[str]
    not_listed: int
    text_after: str


def _declared_paths(count: int) -> list[str]:
    return [f"apps/sandbox-executor/src/sandbox_executor/flow/stages/module_{index:05d}.py" for index in range(count)]


def _linked_body(
    paths: list[str], links: PullRequestLinks | None = _LINKS_CLOSING_ANOTHER_ISSUE, **intent_overrides: Any
) -> str:
    intent = {**_LINKED_INTENT, "required_files": paths, **intent_overrides}
    return generate_semantic_pr_metadata(intent, _PLAN_METADATA, links=links)[1]


def _unbounded_body(paths: list[str], description: str) -> str:
    one_path_body = _linked_body(paths[:1], description=description)
    every_bullet = "\n".join(f"- `{path}`" for path in paths)
    return one_path_body.replace(f"- `{paths[0]}`", every_bullet)


def _rendered_file_list(body: str) -> _RenderedFileList:
    text_before, _, from_first_bullet = body.rpartition("## Files in Scope\n")
    file_list, _, text_after = from_first_bullet.partition("\n\n")
    bullets = file_list.split("\n")
    stated = _NOT_LISTED.fullmatch(bullets[-1])
    path_bullets = bullets[:-1] if stated else bullets
    listed_paths = [bullet.removeprefix("- `").removesuffix("`") for bullet in path_bullets]
    return _RenderedFileList(text_before, listed_paths, int(stated[1]) if stated else 0, text_after)


def test_an_oversized_scope_is_listed_up_to_the_limit_and_states_how_many_files_are_left_out() -> None:
    paths = _declared_paths(3000)

    body = _linked_body(paths)

    rendered = _rendered_file_list(body)
    assert len(body.encode()) <= GITHUB_PR_BODY_LIMIT
    assert len(body) <= 65536
    assert len(rendered.listed_paths) >= 1
    assert rendered.listed_paths == paths[: len(rendered.listed_paths)]
    assert rendered.not_listed == 3000 - len(rendered.listed_paths)
    assert len(_NOT_LISTED.findall(body)) == 1


@pytest.mark.parametrize(
    ("links", "issue_link", "closing_lines"),
    [
        (
            _LINKS_CLOSING_ANOTHER_ISSUE,
            "Refs #1906",
            "Supersedes hac#1901\nSupersedes hac#1902\nCloses other-owner/other-repo#77",
        ),
        (_LINKS_CLOSING_THE_WORK_ITEM, "Closes #1906", "Supersedes hac#1901\nSupersedes hac#1902"),
    ],
    ids=["another_issue_closed", "work_item_closed"],
)
def test_an_oversized_scope_keeps_every_other_section_in_full(
    links: PullRequestLinks, issue_link: str, closing_lines: str
) -> None:
    paths = _declared_paths(3000)

    shortened = _rendered_file_list(_linked_body(paths, links))

    complete = _rendered_file_list(_linked_body(paths[:3], links))
    assert complete.not_listed == 0
    assert shortened.not_listed > 0
    assert shortened.text_before == complete.text_before
    assert shortened.text_after == complete.text_after
    assert shortened.text_before == (
        "## Summary\nName the files the change is about.\n\n**Goal:**\n- Add a files section\n\n"
        f"## Linked Issue\n\n{issue_link}\n\n"
        "## Key Changes\n- Add a files section\n\n"
    )
    assert shortened.text_after == (
        _BOOKKEEPING_BLOCK + "\n## References\nNone\n\n" + _PLAN_METADATA_BLOCK + "\n" + closing_lines
    )


@pytest.mark.parametrize("scope_size", [1, 100, 3000, 50_000])
def test_the_body_is_within_the_limit_for_any_scope_size(scope_size: int) -> None:
    paths = _declared_paths(scope_size)

    body = _linked_body(paths)

    rendered = _rendered_file_list(body)
    assert len(body.encode()) <= GITHUB_PR_BODY_LIMIT
    assert len(rendered.listed_paths) + rendered.not_listed == scope_size
    assert (rendered.not_listed == 0) == (scope_size <= 100)


def test_a_body_of_exactly_the_limit_is_complete_and_one_more_character_shortens_the_list() -> None:
    paths = _declared_paths(600)
    room_for_description = GITHUB_PR_BODY_LIMIT - len(_unbounded_body(paths, "").encode())
    description_to_the_limit = "x" * (room_for_description - len("\n\n"))

    at_the_limit = _linked_body(paths, description=description_to_the_limit)
    one_over = _linked_body(paths, description=description_to_the_limit + "x")

    assert len(at_the_limit.encode()) == GITHUB_PR_BODY_LIMIT
    assert at_the_limit == _unbounded_body(paths, description_to_the_limit)
    shortened = _rendered_file_list(one_over)
    assert len(one_over.encode()) <= GITHUB_PR_BODY_LIMIT
    assert shortened.not_listed > 0
    assert shortened.listed_paths == paths[: 600 - shortened.not_listed]


def test_a_non_ascii_description_is_kept_and_the_body_is_bounded_by_its_encoded_size() -> None:
    description = "Résumé détaillé des fichiers concernés 🚀 — ça dépasse." * 300
    assert len(description.encode()) > len(description)

    body = _linked_body(_declared_paths(3000), description=description)

    assert len(body.encode()) <= GITHUB_PR_BODY_LIMIT
    assert f"## Summary\n{description}\n\n**Goal:**" in body
    assert _rendered_file_list(body).not_listed > 0


def test_a_description_that_quotes_the_heading_keeps_its_quoted_bullets() -> None:
    paths = _declared_paths(3000)

    body = _linked_body(paths, description=f"The section looks like this:\n\n{_QUOTED_FILE_LIST}")

    rendered = _rendered_file_list(body)
    assert len(body.encode()) <= GITHUB_PR_BODY_LIMIT
    assert f"The section looks like this:\n\n{_QUOTED_FILE_LIST}\n\n**Goal:**" in body
    assert len(_NOT_LISTED.findall(body)) == 1
    assert rendered.listed_paths == paths[: 3000 - rendered.not_listed]


def test_without_declared_files_an_oversized_description_is_not_shortened() -> None:
    quoted_bullets = "\n".join(f"- `{path}`" for path in _declared_paths(1000))
    oversized_description = f"{_QUOTED_FILE_LIST}\n{quoted_bullets}"

    body = _linked_body([], description=oversized_description)

    assert len(body.encode()) > GITHUB_PR_BODY_LIMIT
    assert body == _linked_body([], description="placeholder").replace("placeholder", oversized_description)
    assert _NOT_LISTED.search(body) is None
