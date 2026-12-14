from __future__ import annotations

import ast
import os
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import PurePosixPath

FULL_SUITE_COMMAND = ("uv", "run", "task", "test")
TARGETED_COMMAND_PREFIX = ("uv", "run", "pytest")
DEFAULT_IMPACTED_TEST_CAP = 100
TOUCH_SET_HEADING = "## Touch Set"
_PRUNED_DIRECTORIES = frozenset(
    {
        ".git",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".venv",
        "__pycache__",
        "build",
        "dist",
        "node_modules",
    }
)


def _is_test_module(path: str) -> bool:
    pure = PurePosixPath(path.replace("\\", "/"))
    return pure.suffix == ".py" and (pure.name.startswith("test_") or pure.name.endswith("_test.py"))


def _is_test_path(path: str) -> bool:
    # why: import scanning widens to any file under a tests/ directory because fixtures and helpers hold the imports
    return "tests" in PurePosixPath(path.replace("\\", "/")).parts[:-1] or _is_test_module(path)


def _is_direct_test_hit(path: str) -> bool:
    # why: a touched conftest.py or tests/ helper collects no tests, so running pytest on it exits 5 and hides the suite
    return path.endswith(".py") and _is_test_module(path)


def touch_set_from_plan(plan_content: str) -> list[str]:
    paths: list[str] = []
    inside_touch_set = False
    for line in plan_content.splitlines():
        heading = line.strip()
        if heading.startswith("## "):
            inside_touch_set = heading == TOUCH_SET_HEADING
            continue
        if not inside_touch_set or not heading.startswith("- "):
            continue
        candidate = heading[2:].strip().strip("`")
        if candidate:
            paths.append(candidate)
    return paths


def _module_dotted_suffixes(source_path: str) -> set[str]:
    parts = PurePosixPath(source_path).with_suffix("").parts
    return {".".join(parts[index:]) for index in range(len(parts))}


def _imported_dotted_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def _imports_any_module(names: Iterable[str], suffixes: set[str]) -> bool:
    # why: suffix.endswith(f".{imported}") matches a deep source path a test imports by its shorter dotted tail
    return any(
        imported == suffix or imported.endswith(f".{suffix}") or suffix.endswith(f".{imported}")
        for imported in names
        for suffix in suffixes
    )


def _candidate_test_files(repo_dir: str) -> list[str]:
    found: list[str] = []
    for directory, dirnames, filenames in os.walk(repo_dir):
        dirnames[:] = sorted(name for name in dirnames if name not in _PRUNED_DIRECTORIES)
        for name in filenames:
            if not name.endswith(".py"):
                continue
            relative = os.path.relpath(os.path.join(directory, name), repo_dir).replace(os.sep, "/")
            if _is_test_path(relative):
                found.append(relative)
    return sorted(found)


def _imports_modified_module(repo_dir: str, test_file: str, suffixes: set[str]) -> bool:
    # why: an unparseable or non-UTF-8 candidate must never abort discovery, it only skips that candidate
    try:
        with open(os.path.join(repo_dir, test_file), encoding="utf-8", errors="replace") as handle:
            tree = ast.parse(handle.read(), filename=test_file)
    except (OSError, SyntaxError, ValueError):
        return False
    return _imports_any_module(_imported_dotted_names(tree), suffixes)


def impacted_test_files(repo_dir: str, touched_paths: Iterable[str], cap: int = DEFAULT_IMPACTED_TEST_CAP) -> list[str]:
    touched = [path for path in touched_paths if path]
    direct = sorted(
        path for path in touched if _is_direct_test_hit(path) and os.path.isfile(os.path.join(repo_dir, path))
    )
    suffixes: set[str] = set()
    for path in touched:
        if path.endswith(".py"):
            suffixes |= _module_dotted_suffixes(path)
    importers = (
        [path for path in _candidate_test_files(repo_dir) if _imports_modified_module(repo_dir, path, suffixes)]
        if suffixes
        else []
    )
    files = sorted(set(direct) | set(importers))
    return [] if len(files) > cap else files


@dataclass(frozen=True)
class ImpactedTestSelection:
    files: tuple[str, ...]
    command: tuple[str, ...]

    @property
    def runs_full_suite(self) -> bool:
        return not self.files


def resolve_impacted_tests(
    repo_dir: str, touched_paths: Iterable[str], cap: int = DEFAULT_IMPACTED_TEST_CAP
) -> ImpactedTestSelection:
    files = impacted_test_files(repo_dir, touched_paths, cap)
    command = FULL_SUITE_COMMAND if not files else (*TARGETED_COMMAND_PREFIX, *files)
    return ImpactedTestSelection(tuple(files), command)
