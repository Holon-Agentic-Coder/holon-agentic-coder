from __future__ import annotations

import itertools
import re
from collections.abc import Collection, Mapping, Sequence
from pathlib import PurePosixPath

from sandbox_executor.intent_scope_graph import is_test_path, module_name
from sandbox_executor.issue_scope import InferredFile
from sandbox_executor.issue_test_imports import ReachedModules, modules_reached_by_test_file

_TESTS_WORD = re.compile(r"\b(?:test|tests|tested|testing)\b", re.IGNORECASE)
_TESTS_DIRECTORY = "tests"
_SOURCE_ROOT = "src"
# why: brackets, quotes and colons split a tests word from a file name, and # or * keeps it inside a file reference
_PATH_TOKEN = re.compile(r"[\w./\\#?=&%+*@~-]+")
# why: a token that names a Python file below a tests directory asks for tests with no tests word in its prose
_TESTS_DIRECTORY_START = re.compile(rf"(?<![\w.-]){_TESTS_DIRECTORY}/")
_PYTHON_FILE_END = re.compile(r"\.py(?!\w|\.\w)")
# why: a tests word inside any other path or file name names a file and does not ask for tests
_FILE_NAMING_MARK = re.compile(r"\.\w|/(?!\w)")
_TEST_CHANGE_BANS = (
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
)
# why: an apostrophe is typed straight or curly, and either one writes the same ban
_EITHER_APOSTROPHE = "['\u2019]"
_ANY_TEST_CHANGE_BAN = "|".join(
    r"\s+".join(re.escape(word).replace("'", _EITHER_APOSTROPHE) for word in ban.split()) for ban in _TEST_CHANGE_BANS
)
# why: a ban on test changes holds a tests word and asks for no test file; the set is closed, so no negation is guessed
# why: a phrasing that runs into a path or a longer word is part of that name and bans nothing
_TEST_CHANGE_BAN = re.compile(rf"(?<![\w./\\-])(?:{_ANY_TEST_CHANGE_BAN})(?![\w/\\-]|\.\w)", re.IGNORECASE)
_MOST_TEST_FILES_SCOPED_PER_MODULE = 8
_RANKING_RULE = (
    "ranked by test files named after the module first, "
    "then direct imports before package re-exports and importlib calls, then path order"
)


def _names_test_file(token: str) -> bool:
    tests_directory = _TESTS_DIRECTORY_START.search(token)
    return bool(tests_directory and _PYTHON_FILE_END.search(token, tests_directory.end()))


def _asks_for_tests(criterion: str) -> bool:
    # why: each token is searched a fixed number of times, so a long criterion without whitespace stays linear to read
    tokens = _PATH_TOKEN.findall(_TEST_CHANGE_BAN.sub(" ", criterion))
    prose_tokens = (token for token in tokens if not _FILE_NAMING_MARK.search(token))
    return any(map(_names_test_file, tokens)) or any(map(_TESTS_WORD.search, prose_tokens))


def _is_test_file(path: str) -> bool:
    directories = PurePosixPath(path).parts[:-1]
    # why: source modules named like tests exist below src, so there only a tests directory holds test files
    is_source_module = _SOURCE_ROOT in directories and _TESTS_DIRECTORY not in directories
    return is_test_path(path) and not is_source_module


def _is_named_like_a_test(path: str) -> bool:
    file_name = PurePosixPath(path).name
    # why: conftest.py and helper modules sit below a tests directory and hold no tests of their own
    return _is_test_file(path) and (file_name.startswith("test_") or file_name.endswith("_test.py"))


def _tracked_directories(tracked: Collection[str]) -> set[PurePosixPath]:
    return {directory for path in tracked for directory in PurePosixPath(path).parents}


def _tests_directory_without_tracked_tests(source: PurePosixPath) -> PurePosixPath:
    source_directories = source.parts[:-1]
    if _SOURCE_ROOT not in source_directories:
        return PurePosixPath(_TESTS_DIRECTORY)
    last_source_root = len(source_directories) - 1 - source_directories[::-1].index(_SOURCE_ROOT)
    return PurePosixPath(*source_directories[:last_source_root], _TESTS_DIRECTORY)


def _tests_directory(source: PurePosixPath, directories: Collection[PurePosixPath]) -> PurePosixPath:
    beside_ancestors = [ancestor / _TESTS_DIRECTORY for ancestor in source.parents]
    anywhere_shallowest_first = sorted(
        (directory for directory in directories if directory.name == _TESTS_DIRECTORY),
        key=lambda directory: (len(directory.parts), directory.as_posix()),
    )
    for candidate in (*beside_ancestors, *anywhere_shallowest_first):
        if candidate in directories:
            return candidate
    return _tests_directory_without_tracked_tests(source)


def _mirrored_directory(
    tests_directory: PurePosixPath, module: str, directories: Collection[PurePosixPath]
) -> PurePosixPath:
    sub_packages = module.split(".")[1:-1]
    for depth in range(len(sub_packages), 0, -1):
        mirror = tests_directory.joinpath(*sub_packages[:depth])
        if mirror in directories:
            return mirror
    return tests_directory


def _first_free_path(directory: PurePosixPath, module: str, taken_casefolded: Collection[str]) -> str:
    parts = module.split(".")
    stems_growing_by_parent = ["_".join(parts[-count:]) for count in range(1, len(parts) + 1)]
    numbered_stems = (f"{stems_growing_by_parent[-1]}_{number}" for number in itertools.count(2))
    stems = itertools.chain(stems_growing_by_parent, numbered_stems)
    candidates = ((directory / f"test_{stem}.py").as_posix() for stem in stems)
    return next(candidate for candidate in candidates if candidate.casefold() not in taken_casefolded)


def _new_test_file(
    source: str, module: str, directories: Collection[PurePosixPath], taken_casefolded: Collection[str]
) -> InferredFile:
    tests_directory = _tests_directory(PurePosixPath(source), directories)
    mirrored_directory = _mirrored_directory(tests_directory, module, directories)
    new_path = _first_free_path(mirrored_directory, module, taken_casefolded)
    return InferredFile(new_path, f"new test file for {module}, which no tracked test file imports", marked_new=True)


def _is_named_after_module(test: str, module: str) -> bool:
    # why: a package is named by its directory and a private module by its name without the leading underscore
    own_name = module.rsplit(".", 1)[-1].strip("_")
    return bool(own_name) and f"_{own_name}_" in f"_{PurePosixPath(test).stem}_"


def _ranked_importing_tests(module: str, reached_by_test: Mapping[str, ReachedModules]) -> list[InferredFile]:
    # why: a prefix match would give a named package every test that imports only one of its sub-modules
    imports_directly = {
        test: module in reached.directly
        for test, reached in reached_by_test.items()
        if module in reached.directly or module in reached.indirectly
    }
    ranked = sorted(
        imports_directly,
        key=lambda test: (not _is_named_after_module(test, module), not imports_directly[test], test),
    )
    reason = f"tracked test file that imports {module}"
    left_out = len(ranked) - _MOST_TEST_FILES_SCOPED_PER_MODULE
    if left_out > 0:
        cap_rule = f"at most {_MOST_TEST_FILES_SCOPED_PER_MODULE} test files are scoped per module"
        reason = f"{reason}; {cap_rule}; {_RANKING_RULE}; importing test files left out: {left_out}"
    return [InferredFile(test, reason) for test in ranked[:_MOST_TEST_FILES_SCOPED_PER_MODULE]]


def scoped_test_files(
    named_files: Sequence[InferredFile], criteria: Sequence[str], tracked: Collection[str], worktree: str
) -> list[InferredFile]:
    if not any(map(_asks_for_tests, criteria)):
        return []
    reached_by_test = modules_reached_by_test_file(filter(_is_named_like_a_test, tracked), tracked, worktree)
    directories = _tracked_directories(tracked)
    taken_casefolded = {path.casefold() for path in tracked}
    scoped_paths = {file.path for file in named_files}
    added: list[InferredFile] = []
    for file in named_files:
        module = module_name(file.path)
        if module is None or _is_test_file(file.path):
            continue
        ranked_tests = _ranked_importing_tests(module, reached_by_test)
        entries = [test for test in ranked_tests if test.path not in scoped_paths]
        if not ranked_tests:
            entries = [_new_test_file(file.path, module, directories, taken_casefolded)]
        added += entries
        scoped_paths.update(entry.path for entry in entries)
        taken_casefolded.update(entry.path.casefold() for entry in entries)
    return added
