from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.git_repository import run_git
from sandbox_executor.intent_assumption_rules import assumption_violations
from sandbox_executor.intent_scope_check import ScopeEntry
from sandbox_executor.issue_assumptions import issue_assumption_fields
from sandbox_executor.issue_scope import InferredFile
from sandbox_executor.issue_test_scope import scoped_test_files
from sandbox_executor.orchestration import run_static_launch_check, slot_card_feed
from sandbox_executor.orchestration.issue_coverage import FULL_SUITE_DECLARED_DEFERRED

from tests.test_slot_job_worker import FakeGh, _job, _run, _writable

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


def _scoped(
    worktree: Path,
    named_paths: Sequence[str],
    *,
    criteria: Sequence[str] = (_TESTS_CRITERION,),
    files: Mapping[str, str] = _FIXTURE_FILES,
    tracked_only: Sequence[str] = (),
) -> list[InferredFile]:
    _write_files(worktree, files)
    named_files = [InferredFile(path, f"named in the issue text as {path}") for path in named_paths]
    return scoped_test_files(named_files, criteria, [*files, *tracked_only], str(worktree))


def test_each_import_form_scopes_its_test_and_a_similar_module_name_does_not(tmp_path: Path) -> None:
    assert _scoped(tmp_path, [_COVERED]) == [
        InferredFile(_NAME_IMPORT_TEST, _COVERED_REASON),
        InferredFile(_PACKAGE_IMPORT_TEST, _COVERED_REASON),
        InferredFile(_PLAIN_IMPORT_TEST, _COVERED_REASON),
    ]


_PACKAGE_INIT = "project/src/pkg/__init__.py"
_PACKAGE_FILES = {
    _PACKAGE_INIT: "VALUE = 0\n",
    "project/src/pkg/sub.py": "VALUE = 1\n",
    "project/tests/test_plain_sub_module.py": "import pkg.sub\n",
    "project/tests/test_sub_module_name.py": "from pkg.sub import VALUE\n",
    "project/tests/test_sub_module_from_package.py": "from pkg import sub\n",
}


def test_a_named_package_init_scopes_only_the_tests_that_import_the_package_itself(tmp_path: Path) -> None:
    tests_of_the_package = {
        "project/tests/test_package_name.py": "from pkg import VALUE\n",
        "project/tests/test_package_name_and_sub_module.py": "from pkg import sub, VALUE\n",
        "project/tests/test_package_star.py": "from pkg import *\n",
        "project/tests/test_plain_package.py": "import pkg\n",
    }
    assert _scoped(tmp_path, [_PACKAGE_INIT], files={**_PACKAGE_FILES, **tests_of_the_package}) == [
        InferredFile(test, "tracked test file that imports pkg") for test in sorted(tests_of_the_package)
    ]


def test_a_relative_import_scopes_its_test_and_one_above_the_top_package_does_not(tmp_path: Path) -> None:
    relative_test = "project/src/pkg/tests/test_relative.py"
    files = {
        _COVERED: "VALUE = 1\n",
        relative_test: "from .. import covered\n",
        "project/tests/test_above_the_top_package.py": "from ... import covered\nfrom ...pkg import covered\n",
    }
    assert _scoped(tmp_path, [_COVERED], files=files) == [InferredFile(relative_test, _COVERED_REASON)]


def test_a_named_package_init_that_only_sub_module_tests_reach_gets_one_entry_marked_new(tmp_path: Path) -> None:
    assert _scoped(tmp_path, [_PACKAGE_INIT], files=_PACKAGE_FILES) == [
        InferredFile(
            "project/tests/test_pkg.py", "new test file for pkg, which no tracked test file imports", marked_new=True
        )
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
        "No file under tests/ changes",
        "src/testing/helpers.py keeps its name",
        "docs/how-to-test.md is updated",
        "docs/how-to-test-it.md is updated",
        "docs/how-to-test-things.md is updated",
        "docs/my-test-plan.md is updated",
        "test-plan.md is updated",
        "test-unit.yml is unchanged",
        "docs/guide.md#testing is updated",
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
        ["Tests/docs are updated"],
        ["Code/tests are updated"],
        ["Add tests/docs for the new flag"],
        ["the change is tested/verified"],
        ["Add [tests](docs/testing.md) for the flag"],
        ["covered by project/tests/test_lonely.py"],
        ["asserted in tests/test_lonely.py (new)"],
        ["tests/test_helper.py is renamed."],
        ["tests/test_lonely.py::test_value passes"],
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
    other_reason = "new test file for other.lonely, which no tracked test file imports"
    other_entry = InferredFile("project/tests/test_other_lonely.py", other_reason, marked_new=True)
    assert entries == [_NEW_LONELY_ENTRY, other_entry]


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


def test_a_package_re_export_and_a_literal_import_module_call_scope_their_tests(tmp_path: Path) -> None:
    re_export_test = "project/tests/test_re_export.py"
    import_module_test = "project/tests/test_import_module.py"
    files = {
        **_FIXTURE_FILES,
        _PACKAGE_INIT: "from .lonely import VALUE\nfrom .covered_extra import VALUE as EXTRA\n",
        re_export_test: "from pkg import VALUE\n",
        import_module_test: 'import importlib\n\nLONELY = importlib.import_module("pkg.lonely")\n',
        "project/tests/test_unrelated_name.py": "from pkg import EXTRA\n",
    }
    lonely_reason = "tracked test file that imports pkg.lonely"
    assert _scoped(tmp_path, [_LONELY], files=files) == [
        InferredFile(import_module_test, lonely_reason),
        InferredFile(re_export_test, lonely_reason),
    ]


def test_a_module_only_conftest_and_helper_modules_import_gets_one_entry_marked_new(tmp_path: Path) -> None:
    files = {
        **_FIXTURE_FILES,
        "project/tests/conftest.py": "import pkg.lonely\n",
        "project/tests/lonely_helpers.py": "from pkg import lonely\n",
        "project/tests/support/__init__.py": "from pkg.lonely import VALUE\n",
    }
    assert _scoped(tmp_path, [_LONELY], files=files) == [_NEW_LONELY_ENTRY]


@pytest.mark.parametrize("named_path", ["project/tests/conftest.py", "project/tests/lonely_helpers.py"])
def test_a_named_conftest_or_helper_below_a_tests_directory_is_no_source_module(
    tmp_path: Path, named_path: str
) -> None:
    files = {**_FIXTURE_FILES, named_path: "import pkg.lonely\n"}
    assert _scoped(tmp_path, [named_path], files=files) == []


def test_a_test_file_named_with_the_test_suffix_is_scoped(tmp_path: Path) -> None:
    suffix_test = "project/tests/lonely_test.py"
    files = {**_FIXTURE_FILES, suffix_test: "import pkg.lonely\n"}
    assert _scoped(tmp_path, [_LONELY], files=files) == [
        InferredFile(suffix_test, "tracked test file that imports pkg.lonely")
    ]


_RANKED = "project/src/pkg/ranked.py"
_RANKED_SOURCES = {_RANKED: "VALUE = 1\n", _PACKAGE_INIT: "from .ranked import VALUE\n"}
_DIRECT_IMPORT = "import pkg.ranked\n"
_RE_EXPORT_IMPORT = "from pkg import VALUE\n"
_IMPORTLIB_CALL = 'import importlib\n\nRANKED = importlib.import_module("pkg.ranked")\n'
_IMPORTING_TESTS_IN_RANK_ORDER = {
    "project/tests/sub/test_ranked_values.py": _DIRECT_IMPORT,
    "project/tests/test_values_of_ranked.py": "from pkg.ranked import VALUE\n",
    "project/tests/ranked_test.py": _RE_EXPORT_IMPORT,
    "project/tests/test_ranked.py": _IMPORTLIB_CALL,
    "project/tests/test_z_direct.py": _DIRECT_IMPORT,
    "project/tests/z/test_direct.py": f"{_IMPORTLIB_CALL}{_DIRECT_IMPORT}",
    "project/tests/z/test_from_package.py": "from pkg import ranked\n",
    "project/tests/test_a_re_export.py": _RE_EXPORT_IMPORT,
    "project/tests/test_b_importlib.py": _IMPORTLIB_CALL,
    "project/tests/test_c_re_export.py": _RE_EXPORT_IMPORT,
    "project/tests/test_unranked.py": _RE_EXPORT_IMPORT,
}
_RANKED_FILES = {**_RANKED_SOURCES, **_IMPORTING_TESTS_IN_RANK_ORDER}
_FIRST_EIGHT_RANKED_TESTS = list(_IMPORTING_TESTS_IN_RANK_ORDER)[:8]
_RANKED_REASON = "tracked test file that imports pkg.ranked"


def _capped_reason(module: str, left_out: int) -> str:
    return (
        f"tracked test file that imports {module}; at most 8 test files are scoped per module; "
        "ranked by test files named after the module first, "
        "then direct imports before package re-exports and importlib calls, then path order; "
        f"importing test files left out: {left_out}"
    )


_CAPPED_RANKED_REASON = _capped_reason("pkg.ranked", left_out=3)


def test_more_importing_tests_than_the_cap_scope_the_first_eight_by_rank_and_state_the_rule(tmp_path: Path) -> None:
    assert _scoped(tmp_path, [_RANKED], files=_RANKED_FILES) == [
        InferredFile(test, _CAPPED_RANKED_REASON) for test in _FIRST_EIGHT_RANKED_TESTS
    ]


def test_exactly_as_many_importing_tests_as_the_cap_keep_the_plain_reason(tmp_path: Path) -> None:
    eight_tests = {test: _IMPORTING_TESTS_IN_RANK_ORDER[test] for test in _FIRST_EIGHT_RANKED_TESTS}
    assert _scoped(tmp_path, [_RANKED], files={**_RANKED_SOURCES, **eight_tests}) == [
        InferredFile(test, _RANKED_REASON) for test in _FIRST_EIGHT_RANKED_TESTS
    ]


def test_a_ranked_test_the_card_already_names_counts_towards_the_cap_and_is_not_added_again(tmp_path: Path) -> None:
    already_named = _FIRST_EIGHT_RANKED_TESTS[4]
    remaining_ranked_tests = [test for test in _FIRST_EIGHT_RANKED_TESTS if test != already_named]
    assert _scoped(tmp_path, [already_named, _RANKED], files=_RANKED_FILES) == [
        InferredFile(test, _CAPPED_RANKED_REASON) for test in remaining_ranked_tests
    ]


def test_two_named_modules_are_capped_independently(tmp_path: Path) -> None:
    crowded = "project/src/pkg/crowded.py"
    crowded_tests = [f"project/tests/crowd/test_importer_{number}.py" for number in range(1, 10)]
    files = {**_RANKED_FILES, crowded: "VALUE = 2\n", **dict.fromkeys(crowded_tests, "import pkg.crowded\n")}
    crowded_reason = _capped_reason("pkg.crowded", left_out=1)
    assert _scoped(tmp_path, [_RANKED, crowded], files=files) == [
        *(InferredFile(test, _CAPPED_RANKED_REASON) for test in _FIRST_EIGHT_RANKED_TESTS),
        *(InferredFile(test, crowded_reason) for test in crowded_tests[:8]),
    ]


@pytest.mark.parametrize(
    ("named_path", "module", "named_after_the_module"),
    [
        pytest.param("project/src/pkg/_hidden.py", "pkg._hidden", "project/tests/test_hidden.py", id="private-module"),
        pytest.param(_PACKAGE_INIT, "pkg", "project/tests/test_pkg.py", id="package"),
    ],
)
def test_a_test_named_after_a_private_module_or_a_package_ranks_before_an_earlier_path(
    tmp_path: Path, named_path: str, module: str, named_after_the_module: str
) -> None:
    earlier_path = "project/tests/test_a_first_by_path.py"
    files = {named_path: "VALUE = 1\n", **dict.fromkeys([earlier_path, named_after_the_module], f"import {module}\n")}
    reason = f"tracked test file that imports {module}"
    assert _scoped(tmp_path, [named_path], files=files) == [
        InferredFile(named_after_the_module, reason),
        InferredFile(earlier_path, reason),
    ]


_TEST_CHANGE_BANS = [
    "no test files change",
    "no tests change",
    "no changes to tests",
    "tests are unchanged",
    "tests stay unchanged",
    "do not change tests",
    "without changing tests",
    "don't change tests",
    "do not change the tests",
    "don't change the tests",
    "never change tests",
    "no test changes",
    "no test file changes",
    "no tests changed",
    "tests are not changed",
    "no test file is changed",
    "no test files are changed",
    "no tests are changed",
    "tests do not change",
    "tests remain unchanged",
    "don't modify tests",
    "leave the tests untouched",
    "tests must not be changed",
    "no tests are modified",
    "do not touch any tests",
    "no changes to the tests",
    "tests aren't changed",
]
_SENTENCES_AROUND_A_BAN = ["{ban}", "{ban}.", "The flag is renamed and {ban}", "The flag is renamed ({ban})"]


@pytest.mark.parametrize("ban", _TEST_CHANGE_BANS)
@pytest.mark.parametrize("sentence", _SENTENCES_AROUND_A_BAN)
@pytest.mark.parametrize("letter_case", [str.lower, str.upper, str.title])
def test_a_criterion_that_only_forbids_test_changes_adds_nothing(
    tmp_path: Path, ban: str, sentence: str, letter_case: Callable[[str], str]
) -> None:
    criterion = sentence.format(ban=letter_case(ban))
    assert _scoped(tmp_path, [_COVERED, _LONELY], criteria=[criterion]) == []


def test_a_ban_with_any_whitespace_between_its_words_adds_nothing(tmp_path: Path) -> None:
    criteria = ["No  tests\tchange", "Tests stay\nunchanged."]
    assert _scoped(tmp_path, [_COVERED, _LONELY], criteria=criteria) == []


@pytest.mark.parametrize(
    "criterion",
    [
        "don\u2019t change tests",
        "Don\u2019t change the tests.",
        "Don\u2019t modify tests",
        "Tests aren\u2019t changed.",
    ],
)
def test_a_ban_typed_with_a_curly_apostrophe_adds_nothing(tmp_path: Path, criterion: str) -> None:
    assert _scoped(tmp_path, [_COVERED, _LONELY], criteria=[criterion]) == []


@pytest.mark.parametrize(
    "criteria",
    [
        pytest.param(["dont change tests"], id="contraction-without-apostrophe"),
        pytest.param(["tests should not change"], id="wording-outside-the-closed-set"),
        pytest.param(["don't change tests/test_lonely.py"], id="contraction-running-into-a-test-path"),
        pytest.param(["No tests changed, but a new test covers the flag"], id="longer-ban-and-ask-in-one-criterion"),
        pytest.param(["the piano tests change"], id="word-ending-in-the-first-word"),
        pytest.param(["do not change tests/test_lonely.py"], id="ban-running-into-a-test-path"),
        pytest.param(["project/tests are unchanged"], id="ban-starting-inside-a-path"),
        pytest.param(["no tests change-over"], id="ban-running-into-a-hyphenated-word"),
        pytest.param(["No tests change", "A test covers the flag"], id="second-criterion-asks"),
        pytest.param(["No tests change, but a new test covers the flag"], id="ban-and-ask-in-one-criterion"),
        pytest.param(["No tests change except tests/test_lonely.py"], id="ban-except-a-named-test-file"),
        pytest.param(["Don't modify tests/test_lonely.py"], id="new-ban-running-into-a-test-path"),
        pytest.param(
            ["Leave the tests untouched, but a new test covers the flag"], id="new-ban-and-ask-in-one-criterion"
        ),
        pytest.param(
            ["No changes to the tests", "A test covers the flag"], id="new-ban-and-a-second-criterion-that-asks"
        ),
        pytest.param(["tests must not be modified"], id="new-wording-outside-the-closed-set"),
    ],
)
def test_a_near_miss_of_a_ban_or_a_further_ask_for_tests_still_adds_the_entry(
    tmp_path: Path, criteria: list[str]
) -> None:
    assert _scoped(tmp_path, [_LONELY], criteria=criteria) == [_NEW_LONELY_ENTRY]


_TESTS_CARD_CRITERION = "Tests cover both modules"
_PLAIN_CARD_CRITERION = "Both modules keep their values"
_NAMED_SCOPE = [_COVERED, _LONELY]
_IMPORTING_TESTS = [_NAME_IMPORT_TEST, _PACKAGE_IMPORT_TEST, _PLAIN_IMPORT_TEST]
_COVERAGE_BESIDE_THE_CRITERIA = {"excluded": {}, "full_suite": FULL_SUITE_DECLARED_DEFERRED}


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    worktree = tmp_path / "repository"
    _write_files(worktree, _FIXTURE_FILES)
    run_git(["init", "-q"], cwd=str(worktree))
    run_git(["add", *_FIXTURE_FILES], cwd=str(worktree))
    return worktree


def _drafted(tmp_path: Path, repository: Path, criterion: str) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    body = f"Change {_COVERED} and {_LONELY}.\n\n## Acceptance\n- [ ] {criterion}\n"
    job = _job(tmp_path)
    result = _run(
        job, repository, FakeGh(issue={"state": "OPEN", "title": "Card that changes two modules", "body": body})
    )
    assert result.ok, result.detail
    intent_path, coverage_path = _writable(job)
    intent, coverage = (json.loads(path.read_text(encoding="utf-8")) for path in (intent_path, coverage_path))
    return intent_path, intent, coverage


def test_a_draft_for_a_card_asking_for_tests_scopes_importing_tests_and_a_new_test_file(
    tmp_path: Path, repository: Path
) -> None:
    _intent_path, intent, coverage = _drafted(tmp_path, repository, _TESTS_CARD_CRITERION)
    assert intent["scope"] == [*_NAMED_SCOPE, *_IMPORTING_TESTS, "project/tests/test_lonely.py (new)"]
    assert intent["required_files"] == _NAMED_SCOPE
    assert sorted(intent["scope_reasons"]) == sorted(intent["scope"])
    assert [intent["scope_reasons"][test] for test in _IMPORTING_TESTS] == [_COVERED_REASON] * 3
    assert intent["scope_reasons"]["project/tests/test_lonely.py (new)"] == _LONELY_REASON
    assert intent["scope_reasons"][_COVERED] == f"named in the issue text as {_COVERED}"
    assert coverage == {_TESTS_CARD_CRITERION: _TESTS_CARD_CRITERION, **_COVERAGE_BESIDE_THE_CRITERIA}


def test_the_draft_with_a_new_test_file_passes_the_static_check_of_the_readiness_gate(
    tmp_path: Path, repository: Path
) -> None:
    intent_path, intent, _coverage = _drafted(tmp_path, repository, _TESTS_CARD_CRITERION)
    report = run_static_launch_check(intent_path, repository)
    assert (report.ok, report.errors) == (True, ())
    assert ScopeEntry.parse(intent["scope"][-1]) == ScopeEntry(path=_NEW_LONELY_TEST, marked_new=True)
    assert slot_card_feed._intent_scope(str(intent_path)) == [*_NAMED_SCOPE, *_IMPORTING_TESTS, _NEW_LONELY_TEST]
    assert assumption_violations(intent) == []


def test_the_drafted_assumptions_do_not_claim_that_the_new_test_file_exists(tmp_path: Path, repository: Path) -> None:
    _intent_path, intent, _coverage = _drafted(tmp_path, repository, _TESTS_CARD_CRITERION)
    new_file_statements = [entry for entry in intent["assumptions"] if _NEW_LONELY_TEST in entry["statement"]]
    assert [entry["statement"] for entry in new_file_statements] == [
        f"{_NEW_LONELY_TEST} is a new file this change adds: {_LONELY_REASON}"
    ]
    validations = {entry["assumption_id"]: entry for entry in intent["assumption_validation"]}
    new_file_validation = validations[new_file_statements[0]["id"]]
    assert new_file_validation["method"].startswith(f"git ls-files lists no {_NEW_LONELY_TEST} on the target branch")
    assert new_file_validation["when"].startswith("Stage 1 for absence")
    assert not any(f"lists {_NEW_LONELY_TEST}" in entry["method"] for entry in validations.values())
    methods = [entry["method"] for entry in validations.values()]
    for importing_test in _IMPORTING_TESTS:
        assert sum(f"git ls-files lists {importing_test} on the target branch" in method for method in methods) == 1
    assumption_fields = ("assumptions", "assumption_validation", "assumption_risk")
    texts = [str(value) for name in assumption_fields for entry in intent[name] for value in entry.values()]
    assert not any("(new)" in text for text in texts)


def test_a_draft_for_a_card_not_asking_for_tests_keeps_the_previous_shape(tmp_path: Path, repository: Path) -> None:
    _intent_path, intent, coverage = _drafted(tmp_path, repository, _PLAIN_CARD_CRITERION)
    named_files = [InferredFile(path, f"named in the issue text as {path}") for path in _NAMED_SCOPE]
    assert intent["scope"] == intent["required_files"] == _NAMED_SCOPE
    assert intent["scope_reasons"] == {file.path: file.reason for file in named_files}
    previous_assumptions = issue_assumption_fields(named_files, [_PLAIN_CARD_CRITERION])
    assert {name: intent[name] for name in previous_assumptions} == previous_assumptions
    assert coverage == {_PLAIN_CARD_CRITERION: _PLAIN_CARD_CRITERION, **_COVERAGE_BESIDE_THE_CRITERIA}


def test_a_draft_for_a_module_with_more_importing_tests_than_the_cap_states_the_rule_in_its_assumptions(
    tmp_path: Path, repository: Path
) -> None:
    _write_files(repository, _RANKED_FILES)
    run_git(["add", *_RANKED_FILES], cwd=str(repository))
    intent_path, intent, _coverage = _drafted(tmp_path, repository, f"Tests cover {_RANKED}")
    assert _RANKED in intent["scope"]
    assert [entry for entry in intent["scope"] if entry in _IMPORTING_TESTS_IN_RANK_ORDER] == _FIRST_EIGHT_RANKED_TESTS
    statements = [entry["statement"] for entry in intent["assumptions"]]
    statements_about_ranked_tests = [statement for statement in statements if _RANKED_REASON in statement]
    assert statements_about_ranked_tests == [
        f"{test} is a file this change belongs in: {_CAPPED_RANKED_REASON}" for test in _FIRST_EIGHT_RANKED_TESTS
    ]
    assert assumption_violations(intent) == []
    report = run_static_launch_check(intent_path, repository)
    assert (report.ok, report.errors) == (True, ())
