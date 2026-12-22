from __future__ import annotations

from typing import Any

import pytest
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
