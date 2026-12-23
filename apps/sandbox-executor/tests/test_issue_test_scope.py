from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from sandbox_executor.issue_scope import InferredFile
from sandbox_executor.issue_test_scope import scoped_test_files

_COVERED = "project/src/pkg/covered.py"
_LONELY = "project/src/pkg/lonely.py"
_PLAIN_IMPORT_TEST = "project/tests/test_plain_import.py"
_PACKAGE_IMPORT_TEST = "project/tests/test_package_import.py"
_NAME_IMPORT_TEST = "project/tests/test_name_import.py"
_SIMILAR_NAMES_TEST = "project/tests/test_similar_names.py"
_NEW_LONELY_TEST = "project/tests/test_lonely.py"
_FIXTURE_FILES = {
    _COVERED: "VALUE = 1\n",
    _LONELY: "VALUE = 2\n",
    "project/src/pkg/covered_extra.py": "VALUE = 3\n",
    _PLAIN_IMPORT_TEST: "import pkg.covered\n",
    _PACKAGE_IMPORT_TEST: "from pkg import covered\n",
    _NAME_IMPORT_TEST: "from pkg.covered import VALUE\n",
    _SIMILAR_NAMES_TEST: "import other.covered\nfrom pkg import covered_extra\n",
}
_COVERED_REASON = "tracked test file that imports pkg.covered"
_LONELY_REASON = "new test file for pkg.lonely, which no tracked test file imports"
_TESTS_CRITERION = "Tests cover the change"
_NEW_LONELY_ENTRY = InferredFile(_NEW_LONELY_TEST, _LONELY_REASON, marked_new=True)


def _write_files(worktree: Path, files: Mapping[str, str]) -> None:
    for name, content in files.items():
        target = worktree / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def _named(path: str) -> InferredFile:
    return InferredFile(path, f"named in the issue text as {path}")


def _scoped(
    worktree: Path,
    named_paths: Sequence[str],
    *,
    criteria: Sequence[str] = (_TESTS_CRITERION,),
    files: Mapping[str, str] = _FIXTURE_FILES,
    tracked_only: Sequence[str] = (),
) -> list[InferredFile]:
    _write_files(worktree, files)
    named_files = [_named(path) for path in named_paths]
    return scoped_test_files(named_files, criteria, [*files, *tracked_only], str(worktree))


def test_each_import_form_scopes_its_test_and_a_similar_module_name_does_not(tmp_path: Path) -> None:
    assert _scoped(tmp_path, [_COVERED]) == [
        InferredFile(_NAME_IMPORT_TEST, _COVERED_REASON),
        InferredFile(_PACKAGE_IMPORT_TEST, _COVERED_REASON),
        InferredFile(_PLAIN_IMPORT_TEST, _COVERED_REASON),
    ]


def test_a_module_no_test_imports_gets_one_entry_marked_new(tmp_path: Path) -> None:
    assert _scoped(tmp_path, [_LONELY]) == [_NEW_LONELY_ENTRY]
    assert _NEW_LONELY_ENTRY.scope_entry == "project/tests/test_lonely.py (new)"


@pytest.mark.parametrize(
    "criterion",
    [
        "the latest draft is kept",
        "the contest is closed",
        "the result is attested",
        "test_helper.py is renamed",
        "pytest collects nothing new",
        "",
    ],
)
def test_a_criterion_without_a_whole_tests_word_adds_nothing(tmp_path: Path, criterion: str) -> None:
    assert _scoped(tmp_path, [_COVERED, _LONELY], criteria=[criterion]) == []


def test_no_criterion_at_all_adds_nothing(tmp_path: Path) -> None:
    assert _scoped(tmp_path, [_COVERED, _LONELY], criteria=[]) == []


@pytest.mark.parametrize(
    "criteria",
    [
        ["a test covers the module"],
        ["the module is tested."],
        ["TESTS PASS"],
        ["unit-testing is in place"],
        ["the latest draft is kept", "Tests cover it"],
    ],
)
def test_one_criterion_with_a_whole_tests_word_adds_the_entry(tmp_path: Path, criteria: list[str]) -> None:
    assert _scoped(tmp_path, [_LONELY], criteria=criteria) == [_NEW_LONELY_ENTRY]


_DEEP = "project/src/pkg/sub/deep.py"
_OUTSIDE_PROJECT = "tools/helper.py"


@pytest.mark.parametrize(
    ("named_path", "tracked_only", "new_path"),
    [
        pytest.param(_DEEP, ["project/tests/sub/test_other.py"], "project/tests/sub/test_deep.py", id="mirrored"),
        pytest.param(_DEEP, [], "project/tests/test_deep.py", id="mirror-not-tracked"),
        pytest.param(
            "project/src/pkg/sub/inner/deepest.py",
            ["project/tests/sub/test_other.py"],
            "project/tests/sub/test_deepest.py",
            id="deepest-tracked-mirror",
        ),
        pytest.param(_LONELY, [_NEW_LONELY_TEST], "project/tests/test_pkg_lonely.py", id="collision"),
        pytest.param(_LONELY, ["project/tests/Test_Lonely.py"], "project/tests/test_pkg_lonely.py", id="letter-case"),
        pytest.param(
            _LONELY,
            [_NEW_LONELY_TEST, "project/tests/test_pkg_lonely.py"],
            "project/tests/test_pkg_lonely_2.py",
            id="second-collision",
        ),
        pytest.param(
            _LONELY,
            [_NEW_LONELY_TEST, "project/tests/test_pkg_lonely.py", "project/tests/test_pkg_lonely_2.py"],
            "project/tests/test_pkg_lonely_3.py",
            id="third-collision",
        ),
        pytest.param(_OUTSIDE_PROJECT, ["tests/test_root.py"], "tests/test_helper.py", id="nearest-ancestor-tests"),
        pytest.param(_OUTSIDE_PROJECT, [], "project/tests/test_helper.py", id="shallowest-tracked-tests"),
        pytest.param(
            _OUTSIDE_PROJECT,
            ["another/tests/test_other.py", "deep/down/tests/test_other.py"],
            "another/tests/test_helper.py",
            id="alphabetical-among-shallowest",
        ),
    ],
)
def test_a_new_test_file_follows_the_tracked_layout_and_collides_with_no_tracked_path(
    tmp_path: Path, named_path: str, tracked_only: list[str], new_path: str
) -> None:
    files = {**_FIXTURE_FILES, named_path: "VALUE = 4\n"}
    entries = _scoped(tmp_path, [named_path], files=files, tracked_only=tracked_only)
    assert [(entry.path, entry.marked_new) for entry in entries] == [(new_path, True)]


@pytest.mark.parametrize(
    ("source", "new_path"),
    [
        ("src/pkg/lonely.py", "tests/test_lonely.py"),
        ("project/src/pkg/lonely.py", "project/tests/test_lonely.py"),
        ("tools/helper.py", "tests/test_helper.py"),
        ("helper.py", "tests/test_helper.py"),
    ],
)
def test_a_repository_with_no_tracked_tests_directory_gets_tests_beside_the_source_root(
    tmp_path: Path, source: str, new_path: str
) -> None:
    entries = _scoped(tmp_path, [source], files={source: "VALUE = 1\n"})
    assert [(entry.path, entry.marked_new) for entry in entries] == [(new_path, True)]


def test_two_named_modules_with_the_same_file_name_get_two_different_new_paths(tmp_path: Path) -> None:
    other_lonely = "project/src/other/lonely.py"
    entries = _scoped(tmp_path, [_LONELY, other_lonely], files={**_FIXTURE_FILES, other_lonely: "VALUE = 5\n"})
    assert entries == [
        _NEW_LONELY_ENTRY,
        InferredFile(
            "project/tests/test_other_lonely.py",
            "new test file for other.lonely, which no tracked test file imports",
            marked_new=True,
        ),
    ]


def test_a_named_test_file_and_a_named_markdown_file_add_no_entry(tmp_path: Path) -> None:
    files = {**_FIXTURE_FILES, "project/README.md": "# Project\n"}
    assert _scoped(tmp_path, [_PLAIN_IMPORT_TEST, "project/README.md"], files=files) == []


def test_an_importing_test_the_card_already_names_is_not_added_again(tmp_path: Path) -> None:
    assert _scoped(tmp_path, [_PLAIN_IMPORT_TEST, _COVERED]) == [
        InferredFile(_NAME_IMPORT_TEST, _COVERED_REASON),
        InferredFile(_PACKAGE_IMPORT_TEST, _COVERED_REASON),
    ]


def test_a_test_importing_two_named_modules_keeps_the_reason_of_the_first(tmp_path: Path) -> None:
    both_test = "project/tests/test_both.py"
    files = {_COVERED: "VALUE = 1\n", _LONELY: "VALUE = 2\n", both_test: "from pkg import covered, lonely\n"}
    assert _scoped(tmp_path, [_LONELY, _COVERED], files=files) == [
        InferredFile(both_test, "tracked test file that imports pkg.lonely")
    ]


def test_a_source_module_named_like_a_test_is_not_read_as_an_importing_test(tmp_path: Path) -> None:
    files = {**_FIXTURE_FILES, "project/src/pkg/test_slots.py": "from pkg import lonely\n"}
    assert _scoped(tmp_path, [_LONELY], files=files) == [_NEW_LONELY_ENTRY]


def test_a_named_source_module_named_like_a_test_gets_test_files_as_a_source(tmp_path: Path) -> None:
    slots_source = "project/src/pkg/test_slots.py"
    slots_test = "project/tests/test_slot_rows.py"
    files = {**_FIXTURE_FILES, slots_source: "ROWS = []\n", slots_test: "from pkg.test_slots import ROWS\n"}
    assert _scoped(tmp_path, [slots_source], files=files) == [
        InferredFile(slots_test, "tracked test file that imports pkg.test_slots")
    ]


def test_a_tracked_symlink_to_an_importing_file_outside_the_worktree_is_not_read(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    _write_files(tmp_path, {"outside/test_elsewhere.py": "import pkg.lonely\n"})
    _write_files(worktree, _FIXTURE_FILES)
    linked_test = "project/tests/test_linked.py"
    (worktree / linked_test).symlink_to(tmp_path / "outside" / "test_elsewhere.py")
    assert _scoped(worktree, [_LONELY], tracked_only=[linked_test]) == [_NEW_LONELY_ENTRY]


def test_a_test_file_with_a_syntax_error_is_not_counted_as_an_importing_test(tmp_path: Path) -> None:
    files = {**_FIXTURE_FILES, "project/tests/test_broken.py": "import pkg.lonely\ndef (:\n"}
    assert _scoped(tmp_path, [_LONELY], files=files) == [_NEW_LONELY_ENTRY]
