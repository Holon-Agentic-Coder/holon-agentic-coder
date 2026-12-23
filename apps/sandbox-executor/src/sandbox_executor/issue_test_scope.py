from __future__ import annotations

import ast
import importlib.util
import itertools
import re
from collections.abc import Collection, Sequence
from pathlib import Path, PurePosixPath

from sandbox_executor.intent_scope_graph import is_test_path, module_name, parse_python_trees
from sandbox_executor.issue_scope import InferredFile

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


def _names_test_file(token: str) -> bool:
    tests_directory = _TESTS_DIRECTORY_START.search(token)
    return bool(tests_directory and _PYTHON_FILE_END.search(token, tests_directory.end()))


def _asks_for_tests(criterion: str) -> bool:
    # why: each token is searched a fixed number of times, so a long criterion without whitespace stays linear to read
    tokens = _PATH_TOKEN.findall(criterion)
    prose_tokens = (token for token in tokens if not _FILE_NAMING_MARK.search(token))
    return any(map(_names_test_file, tokens)) or any(map(_TESTS_WORD.search, prose_tokens))


def _is_test_file(path: str) -> bool:
    directories = PurePosixPath(path).parts[:-1]
    # why: source modules named like tests exist below src, so there only a tests directory holds test files
    is_source_module = _SOURCE_ROOT in directories and _TESTS_DIRECTORY not in directories
    return is_test_path(path) and not is_source_module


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


def _from_import_base(node: ast.ImportFrom, importer: str) -> str | None:
    if not node.level:
        return node.module
    package = module_name((PurePosixPath(importer).parent / "__init__.py").as_posix())
    try:
        return importlib.util.resolve_name("." * node.level + (node.module or ""), package)
    except ImportError:
        return None


def _imported_names(tree: ast.Module, importer: str, tracked_modules: Collection[str]) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and (base := _from_import_base(node, importer)):
            members = (f"{base}.{alias.name}" for alias in node.names)
            # why: a name imported from a package can be one of its sub-modules, and then the package is not imported
            names.update(member if member in tracked_modules else base for member in members)
    return names


def _imports_by_test_file(tracked: Collection[str], worktree: str) -> dict[str, set[str]]:
    # why: a tracked symlink can point outside the worktree, and no file outside it is read
    test_files = [path for path in tracked if _is_test_file(path) and not Path(worktree, path).is_symlink()]
    tracked_modules = {module for path in tracked if (module := module_name(path))}
    trees = parse_python_trees(worktree, test_files)
    return {path: _imported_names(tree, path, tracked_modules) for path, tree in trees.items()}


def _new_test_file(
    source: str, module: str, directories: Collection[PurePosixPath], taken_casefolded: Collection[str]
) -> InferredFile:
    tests_directory = _tests_directory(PurePosixPath(source), directories)
    mirrored_directory = _mirrored_directory(tests_directory, module, directories)
    new_path = _first_free_path(mirrored_directory, module, taken_casefolded)
    return InferredFile(new_path, f"new test file for {module}, which no tracked test file imports", marked_new=True)


def scoped_test_files(
    named_files: Sequence[InferredFile], criteria: Sequence[str], tracked: Collection[str], worktree: str
) -> list[InferredFile]:
    if not any(map(_asks_for_tests, criteria)):
        return []
    imports_by_test = _imports_by_test_file(tracked, worktree)
    directories = _tracked_directories(tracked)
    taken_casefolded = {path.casefold() for path in tracked}
    scoped_paths = {file.path for file in named_files}
    added: list[InferredFile] = []
    for file in named_files:
        module = module_name(file.path)
        if module is None or _is_test_file(file.path):
            continue
        # why: a prefix match would give a named package every test that imports only one of its sub-modules
        importing = sorted(test for test, imports in imports_by_test.items() if module in imports)
        reason = f"tracked test file that imports {module}"
        entries = [InferredFile(test, reason) for test in importing if test not in scoped_paths]
        if not importing:
            entries = [_new_test_file(file.path, module, directories, taken_casefolded)]
        added += entries
        scoped_paths.update(entry.path for entry in entries)
        taken_casefolded.update(entry.path.casefold() for entry in entries)
    return added
