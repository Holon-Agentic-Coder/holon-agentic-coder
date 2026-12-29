from __future__ import annotations

import subprocess
from pathlib import Path

from sandbox_executor.intent_payload_rules import scope_path
from sandbox_executor.intent_scope_check import ScopeEntry
from sandbox_executor.issue_scope import NEW_FILE_MARKER, InferredFile, infer_scope, scope_fields, tracked_paths

TRACKED = ["src/widget.py", "src/util/helper.py", "docs/readme.md"]
EXISTING_FILE = InferredFile("src/widget.py", "named in the issue text as src/widget.py")
NEW_FILE = InferredFile("tests/test_widget.py", "new test file for widget", marked_new=True)


def _repository(tmp_path: Path, files: dict[str, str]) -> str:
    worktree = tmp_path / "repo"
    worktree.mkdir()
    subprocess.run(["git", "init", "-q", str(worktree)], check=True)
    for name, content in files.items():
        target = worktree / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(worktree), "add", *files], check=True)
    return str(worktree)


def test_exact_tracked_path_is_returned_with_the_naming_reason():
    files = infer_scope("Fix src/widget.py please", TRACKED)
    assert files == [InferredFile("src/widget.py", "named in the issue text as src/widget.py")]


def test_unique_trailing_path_component_sequence_resolves_to_the_tracked_path():
    files = infer_scope("Fix util/helper.py please", TRACKED)
    assert files == [
        InferredFile(
            "src/util/helper.py", "named in the issue text as util/helper.py, the only tracked file with that name"
        )
    ]


def test_ambiguous_trailing_path_component_sequence_yields_nothing():
    tracked = ["src/widget.py", "other/widget.py"]
    assert infer_scope("Fix widget.py please", tracked) == []


def test_directory_and_untracked_tokens_yield_nothing():
    assert infer_scope("See docs/ and README and missing/file.py", TRACKED) == []


def test_a_token_mentioned_twice_is_listed_once_at_its_first_mention():
    body = "\n".join(["src/util/helper.py first", "src/widget.py second", "src/util/helper.py again"])
    files = infer_scope(body, TRACKED)
    assert [file.path for file in files] == ["src/util/helper.py", "src/widget.py"]


def test_wrapping_backticks_quotes_brackets_punctuation_and_leading_dot_slash_are_stripped():
    body = 'See `["src/widget.py"]` and ./docs/readme.md!'
    files = infer_scope(body, TRACKED)
    assert [file.path for file in files] == ["src/widget.py", "docs/readme.md"]


def test_a_token_inside_a_fenced_code_block_is_scanned():
    body = "```\nsrc/widget.py\n```"
    files = infer_scope(body, TRACKED)
    assert files == [InferredFile("src/widget.py", "named in the issue text as src/widget.py")]


def test_scope_fields_returns_an_empty_shape_for_no_files():
    assert scope_fields([]) == {}


def test_scope_fields_returns_the_scope_and_one_reason_per_file():
    files = [InferredFile("src/widget.py", "named in the issue text as src/widget.py")]
    assert scope_fields(files) == {
        "scope": ["src/widget.py"],
        "scope_reasons": {"src/widget.py": "named in the issue text as src/widget.py"},
    }


def test_scope_fields_marks_a_new_file_in_the_scope_and_in_its_reason_key():
    assert NEW_FILE_MARKER == " (new)"
    assert scope_fields([EXISTING_FILE, NEW_FILE]) == {
        "scope": ["src/widget.py", "tests/test_widget.py (new)"],
        "scope_reasons": {
            "src/widget.py": "named in the issue text as src/widget.py",
            "tests/test_widget.py (new)": "new test file for widget",
        },
    }


def test_the_marked_scope_entry_is_read_back_as_the_bare_path_by_the_marker_readers():
    marked_entry = scope_fields([NEW_FILE])["scope"][0]
    assert ScopeEntry.parse(marked_entry) == ScopeEntry(path="tests/test_widget.py", marked_new=True)
    assert scope_path(marked_entry) == "tests/test_widget.py"
    unmarked_entry = scope_fields([EXISTING_FILE])["scope"][0]
    assert ScopeEntry.parse(unmarked_entry) == ScopeEntry(path="src/widget.py", marked_new=False)


def test_tracked_paths_lists_the_index_of_a_temporary_repository(tmp_path):
    worktree = _repository(tmp_path, {"src/widget.py": "x\n", "src/util/helper.py": "y\n"})
    assert sorted(tracked_paths(worktree)) == ["src/util/helper.py", "src/widget.py"]


def test_tracked_paths_outside_a_repository_returns_an_empty_list(tmp_path):
    bare = tmp_path / "bare"
    bare.mkdir()
    assert tracked_paths(str(bare)) == []
    assert tracked_paths(str(tmp_path / "missing")) == []
