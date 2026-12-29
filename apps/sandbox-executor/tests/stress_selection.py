import ast
import os
from collections.abc import Iterable
from pathlib import Path

HAZARD_TOKENS = (
    "get_workspace_dir",
    "cleanup_repo_dir",
    "rmtree",
    "expanduser",
    "Path.home",
    '"HOME"',
    "'HOME'",
    "holon-sandbox",
    "HOLON_TARGET_WORKTREE",
)

SOURCE_SUBDIR = os.path.join("apps", "sandbox-executor", "src")

TESTS_PACKAGE = "tests"

EXCLUDED_DIRS = frozenset({"e2e", "__pycache__"})


def _module_names(root: Path, prefix: str) -> dict[str, Path]:
    names: dict[str, Path] = {}
    for path in sorted(root.rglob("*.py")):
        parts = list(path.relative_to(root).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        names[".".join([prefix, *parts] if prefix else parts)] = path
    return names


def referenced_names(source: str) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.isascii():
            names.add(node.value)
    expanded: set[str] = set()
    for name in names:
        while name:
            expanded.add(name)
            name = name.rpartition(".")[0]
    return expanded


def hazard_modules(source_root: Path, tests_root: Path) -> set[str]:
    candidates = _module_names(source_root, "") | _module_names(tests_root, TESTS_PACKAGE)
    hazards: set[str] = set()
    for name, path in candidates.items():
        if path.name.startswith("test_") or path.name == "conftest.py":
            continue
        source = path.read_text()
        if any(token in source for token in HAZARD_TOKENS):
            hazards.add(name)
    return hazards


def select_modules(test_files: Iterable[Path], hazards: set[str]) -> list[Path]:
    selected = []
    for path in test_files:
        source = path.read_text()
        if any(token in source for token in HAZARD_TOKENS) or referenced_names(source) & hazards:
            selected.append(path)
    return selected


def canary_selection(repo_root: str, tests_dir: str) -> list[str]:
    root = Path(repo_root)
    tests_root = root / tests_dir
    test_files = [
        path
        for path in sorted(tests_root.rglob("test_*.py"))
        if not EXCLUDED_DIRS & set(path.relative_to(tests_root).parts[:-1])
    ]
    hazards = hazard_modules(root / SOURCE_SUBDIR, tests_root)
    selected = [str(path.relative_to(root)) for path in select_modules(test_files, hazards)]
    if not selected:
        raise RuntimeError(f"the canary selection rule selected no test module under {tests_root}")
    return selected
