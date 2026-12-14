from __future__ import annotations

import ast
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

FULL_SUITE_COMMAND = "uv run task test"
PYTEST_COMMAND_PREFIX = ("uv", "run", "pytest")
MAX_TARGETED_TESTS = 50
SKIPPED_DIRECTORY_NAMES = frozenset(
    {".git", ".venv", "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", "build", "dist"}
)


@dataclass(frozen=True)
class ImpactedTests:
    test_paths: tuple[str, ...] = ()

    def has_targeted_tests(self) -> bool:
        return bool(self.test_paths)

    def pytest_argv(self) -> list[str]:
        return [*PYTEST_COMMAND_PREFIX, *self.test_paths]

    def pytest_command(self) -> str:
        if not self.has_targeted_tests():
            return FULL_SUITE_COMMAND
        return " ".join(self.pytest_argv())


def discover_impacted_tests(
    repo_dir: str, plan_data: dict[str, Any], intent_data: dict[str, Any], max_paths: int = MAX_TARGETED_TESTS
) -> ImpactedTests:
    root = Path(repo_dir)
    touch_paths = _touch_set_paths(plan_data, intent_data)
    direct_tests = {path for path in touch_paths if _is_test_path(path) and (root / path).is_file()}
    source_modules = _source_module_names(root, touch_paths)
    importing_tests = _test_files_importing_modules(root, source_modules)
    resolved = sorted(direct_tests | importing_tests)
    if len(resolved) > max_paths:
        return ImpactedTests()
    return ImpactedTests(tuple(resolved))


def _touch_set_paths(plan_data: dict[str, Any], intent_data: dict[str, Any]) -> list[str]:
    rows = (
        plan_data.get("touch_set"),
        intent_data.get("touch_set"),
        plan_data.get("scope"),
        intent_data.get("scope"),
    )
    paths: list[str] = []
    for row in rows:
        for candidate in _candidates_from_row(row):
            if candidate not in paths:
                paths.append(candidate)
    return paths


def _candidates_from_row(row: Any) -> list[str]:
    if not isinstance(row, list):
        return []
    candidates: list[str] = []
    for item in row:
        text = item if isinstance(item, str) else item.get("path") if isinstance(item, dict) else None
        normalized = _normalize_path_candidate(text) if isinstance(text, str) else None
        if normalized is not None:
            candidates.append(normalized)
    return candidates


def _normalize_path_candidate(entry: str) -> str | None:
    head = entry.partition(" (")[0].strip()
    tokens = head.split()
    candidate = tokens[0] if tokens else ""
    return candidate if _looks_like_repo_path(candidate) else None


def _looks_like_repo_path(candidate: str) -> bool:
    return "/" in candidate or candidate.endswith(".py")


def _is_test_path(candidate: str) -> bool:
    name = Path(candidate).name
    return candidate.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _is_source_path(candidate: str) -> bool:
    return candidate.endswith(".py") and not _is_test_path(candidate)


def _source_module_names(root: Path, touch_paths: list[str]) -> set[str]:
    modules: set[str] = set()
    for relative in touch_paths:
        if not _is_source_path(relative) or not (root / relative).is_file():
            continue
        modules.update(_module_names(root, Path(relative)))
    return modules


def _module_names(root: Path, relative: Path) -> set[str]:
    parts = relative.with_suffix("").parts
    names = {".".join(parts)}
    if "src" in parts:
        names.add(".".join(parts[parts.index("src") + 1 :]))
    return {name for name in names if name}


def _test_files_importing_modules(root: Path, modules: set[str]) -> set[str]:
    if not modules:
        return set()
    importing: set[str] = set()
    for test_file in _candidate_test_files(root):
        if _test_file_imports_any(test_file, modules):
            importing.add(test_file.relative_to(root).as_posix())
    return importing


def _candidate_test_files(root: Path) -> list[Path]:
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            name for name in dirnames if name not in SKIPPED_DIRECTORY_NAMES and not name.startswith(".")
        )
        for filename in sorted(filenames):
            if filename.startswith("test_") or filename.endswith("_test.py"):
                found.append(Path(dirpath) / filename)
    return found


def _test_file_imports_any(test_file: Path, modules: set[str]) -> bool:
    try:
        tree = ast.parse(test_file.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError, ValueError):
        return False
    file_parts = test_file.with_suffix("").parts
    return any(name in modules for name in _imported_dotted_names(tree, file_parts))


def _imported_dotted_names(tree: ast.AST, file_parts: tuple[str, ...]) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.update(_import_from_names(node, file_parts))
    return names


def _import_from_names(node: ast.ImportFrom, file_parts: tuple[str, ...]) -> set[str]:
    resolved = _resolve_relative_package(file_parts, node.level, node.module)
    if resolved is None:
        return set()
    return {resolved, *(f"{resolved}.{alias.name}" for alias in node.names)}


def _resolve_relative_package(file_parts: tuple[str, ...], level: int, module: str | None) -> str | None:
    if level == 0:
        return module
    base = file_parts[: max(len(file_parts) - level, 0)]
    components = (*base, *module.split(".")) if module else base
    return ".".join(components) if components else None
