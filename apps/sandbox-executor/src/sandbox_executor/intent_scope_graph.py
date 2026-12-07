# why: intent-check runs before launch, so git is only queried with ls-files and log and nothing is written.
from __future__ import annotations

import ast
import json
from collections import Counter
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath

from sandbox_executor.git import is_metadata_path, run_git

CO_CHANGE_COMMIT_LIMIT = 200
CO_CHANGE_THRESHOLD = 3
_COMMIT_SEPARATOR = "\x1e"
MODULE_BUDGETS_PATH = "holon-config/hygiene/module_budgets.json"
MIN_MODULE_HEADROOM = 40
TEST_FILE_WARN_LINES = 900
_COMPANION_RULES: tuple[tuple[str, tuple[str, ...], str, str], ...] = (
    (
        ".github/workflows",
        (".yml", ".yaml"),
        ".github/workflows/README.md",
        "GitHub workflow index README",
    ),
    (
        ".github/workflows",
        (".yml", ".yaml"),
        "apps/sandbox-executor/tests/test_ci_bookkeeping_wiring.py",
        "GitHub workflow wiring test",
    ),
)


def module_name(path: str) -> str | None:
    pure = PurePosixPath(path)
    if pure.suffix != ".py":
        return None
    parts = list(pure.with_suffix("").parts)
    if "src" in parts:
        parts = parts[len(parts) - parts[::-1].index("src") :]
    elif "tests" in parts:
        parts = parts[parts.index("tests") :]
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts) or None


def is_test_path(path: str) -> bool:
    pure = PurePosixPath(path)
    if pure.suffix != ".py":
        return False
    return pure.name.startswith("test_") or pure.name.endswith("_test.py") or "tests" in pure.parts[:-1]


def is_self_doc_guard_test(path: str) -> bool:
    if not is_test_path(path):
        return False
    stem = PurePosixPath(path).stem.lower()
    return (stem.startswith("test_") or stem.endswith("_test")) and ("self_doc" in stem or "comment_guard" in stem)


def python_files(worktree: str) -> list[str]:
    result = run_git(["ls-files", "-z", "--", "*.py"], cwd=worktree, check=False)
    if result.returncode != 0:
        return []
    return sorted(name for name in result.stdout.split("\0") if name)


def build_module_index(files: Iterable[str]) -> dict[str, str]:
    index: dict[str, str] = {}
    for path in files:
        name = module_name(path)
        if name and not is_test_path(path):
            index[name] = path
    return index


def _resolve_from(own: str, is_package: bool, module: str | None, level: int) -> str | None:
    if level == 0:
        return module
    package = own.split(".") if own else []
    if not is_package:
        package = package[:-1]
    if level - 1 > len(package):
        return None
    anchor = package[: len(package) - (level - 1)]
    return ".".join([*anchor, *(module.split(".") if module else [])]) or None


def _parse_tree(worktree: str, path: str) -> ast.Module | None:
    try:
        return ast.parse(Path(worktree, path).read_bytes(), filename=path)
    except (OSError, SyntaxError, ValueError):
        return None


def parse_python_trees(worktree: str, paths: Iterable[str]) -> dict[str, ast.Module]:
    return {path: tree for path in paths if (tree := _parse_tree(worktree, path)) is not None}


def imported_modules(worktree: str, path: str) -> set[str]:
    tree = _parse_tree(worktree, path)
    if tree is None:
        return set()
    own = module_name(path) or ""
    is_package = PurePosixPath(path).name == "__init__.py"
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = _resolve_from(own, is_package, node.module, node.level)
            if base:
                names.add(base)
                names.update(f"{base}.{alias.name}" for alias in node.names if alias.name != "*")
    return names


def _imports_module(imports: Iterable[str], module: str) -> bool:
    return any(name == module or name.startswith(f"{module}.") for name in imports)


def importing_tests(imports_by_path: Mapping[str, set[str]], module: str) -> list[str]:
    return sorted(
        path for path, imports in imports_by_path.items() if is_test_path(path) and _imports_module(imports, module)
    )


def _indexed_prefix(index: Mapping[str, str], name: str) -> str | None:
    parts = name.split(".")
    for end in range(len(parts), 0, -1):
        candidate = ".".join(parts[:end])
        if candidate in index:
            return candidate
    return None


def imported_sources(index: Mapping[str, str], imports: Iterable[str]) -> list[str]:
    resolved = {found for name in imports if (found := _indexed_prefix(index, name))}
    specific = {name for name in resolved if not any(other.startswith(f"{name}.") for other in resolved)}
    return sorted(index[name] for name in specific)


def reexporting_init(worktree: str, path: str) -> str | None:
    pure = PurePosixPath(path)
    module = module_name(path)
    if pure.name == "__init__.py" or module is None:
        return None
    init = (pure.parent / "__init__.py").as_posix()
    if not Path(worktree, init).is_file():
        return None
    return init if module in imported_modules(worktree, init) else None


def _is_type_checking_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _walk_runtime_expr(node: ast.AST) -> Iterable[ast.AST]:
    yield node
    if not isinstance(node, ast.Lambda):
        for child in ast.iter_child_nodes(node):
            yield from _walk_runtime_expr(child)


def _walk_runtime_field(value: object) -> Iterable[ast.AST]:
    if isinstance(value, list):
        for item in value:
            yield from _walk_runtime_field(item)
    elif isinstance(value, ast.stmt):
        yield from _walk_runtime_stmts((value,))
    elif isinstance(value, (ast.ExceptHandler, ast.match_case)):
        header = value.type if isinstance(value, ast.ExceptHandler) else value.guard
        yield from _walk_runtime_expr(header) if header is not None else ()
        yield from _walk_runtime_stmts(value.body)
    elif isinstance(value, ast.AST):
        yield from _walk_runtime_expr(value)


def _walk_runtime_stmts(stmts: Iterable[ast.stmt]) -> Iterable[ast.AST]:
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(stmt, ast.If) and _is_type_checking_guard(stmt.test):
            yield from _walk_runtime_stmts(stmt.orelse)
            continue
        yield stmt
        for _, value in ast.iter_fields(stmt):
            yield from _walk_runtime_field(value)


def _dotted_name(node: ast.AST) -> str | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join(reversed([*parts, node.id])) if isinstance(node, ast.Name) else None


def _import_from_bindings(node: ast.ImportFrom, own: str, is_pkg: bool, target: str) -> tuple[list[str], list[str]]:
    base = _resolve_from(own, is_pkg, node.module, node.level)
    if not base:
        return [], []
    entries = [(a.name, a.asname or a.name) for a in node.names if a.name != "*"]
    matched_symbols = [bound for _, bound in entries if base == target]
    matched_modules = [bound for name, bound in entries if f"{base}.{name}" == target]
    return matched_symbols, matched_modules


def _runtime_bindings(tree: ast.Module, path: str, target: str) -> tuple[set[str], set[str]]:
    own, is_pkg = module_name(path) or "", PurePosixPath(path).name == "__init__.py"
    symbols: set[str] = set()
    modules: set[str] = set()
    for node in _walk_runtime_stmts(tree.body):
        if isinstance(node, ast.Import):
            modules.update(a.asname or a.name for a in node.names if a.name == target)
        elif isinstance(node, ast.ImportFrom):
            matched_symbols, matched_modules = _import_from_bindings(node, own, is_pkg, target)
            symbols.update(matched_symbols)
            modules.update(matched_modules)
    return symbols, modules


def _references_binding(node: ast.AST, symbols: set[str], modules: set[str]) -> bool:
    name = _dotted_name(node)
    return name is not None and (name in symbols or any(name.startswith(f"{p}.") for p in symbols | modules))


def _has_import_time_call(tree: ast.Module, symbols: set[str], modules: set[str]) -> bool:
    return any(
        _references_binding(node.func if isinstance(node, ast.Call) else node.value, symbols, modules)
        for node in _walk_runtime_stmts(tree.body)
        if isinstance(node, (ast.Call, ast.Subscript))
    )


def import_time_callers(trees: Mapping[str, ast.Module], module: str, listed_path: str) -> list[str]:
    return sorted(
        path
        for path, tree in trees.items()
        if path != listed_path
        and not is_test_path(path)
        and any(bindings := _runtime_bindings(tree, path, module))
        and _has_import_time_call(tree, *bindings)
    )


def _imports_private_symbol(tree: ast.Module, path: str, module: str) -> bool:
    own, is_pkg = module_name(path) or "", PurePosixPath(path).name == "__init__.py"
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        if _resolve_from(own, is_pkg, node.module, node.level) != module:
            continue
        for alias in node.names:
            name = alias.name
            if name != "*" and name.startswith("_") and not (name.startswith("__") and name.endswith("__")):
                return True
    return False


def private_symbol_importers(trees: Mapping[str, ast.Module], module: str, listed_path: str) -> list[str]:
    return sorted(
        path
        for path, tree in trees.items()
        if path != listed_path and not is_test_path(path) and _imports_private_symbol(tree, path, module)
    )


def _commit_file_sets(log_output: str) -> list[set[str]]:
    chunks = log_output.split(_COMMIT_SEPARATOR)
    return [files for chunk in chunks if (files := {line.strip() for line in chunk.splitlines() if line.strip()})]


def _pair_counts(commits: Iterable[set[str]], listed: set[str]) -> Counter[tuple[str, str]]:
    counts: Counter[tuple[str, str]] = Counter()
    for files in commits:
        for source in files & listed:
            counts.update((partner, source) for partner in files - listed)
    return counts


def co_changed(
    worktree: str,
    listed: Iterable[str],
    limit: int = CO_CHANGE_COMMIT_LIMIT,
    threshold: int = CO_CHANGE_THRESHOLD,
) -> dict[str, tuple[int, str]]:
    args = ["-c", "core.quotePath=false", "log", "-n", str(limit), "--no-merges", "--no-renames", "--name-only"]
    result = run_git([*args, "--format=%x1e"], cwd=worktree, check=False)
    if result.returncode != 0:
        return {}
    counts = _pair_counts(_commit_file_sets(result.stdout), set(listed))
    best: dict[str, tuple[int, str]] = {}
    for (partner, source), count in sorted(counts.items()):
        if count < threshold or is_metadata_path(partner) or not Path(worktree, partner).exists():
            continue
        if count > best.get(partner, (0, ""))[0]:
            best[partner] = (count, source)
    return best


def rule_companions(path: str) -> list[tuple[str, str]]:
    pure = PurePosixPath(path)
    parent_dir = pure.parent.as_posix()
    suffix = pure.suffix.lower()
    return [
        (companion, reason)
        for parent, suffixes, companion, reason in _COMPANION_RULES
        if parent_dir == parent and suffix in suffixes and companion != path
    ]


def load_module_budgets(worktree: str) -> tuple[int, dict[str, int]] | None:
    budget_file = Path(worktree, MODULE_BUDGETS_PATH)
    if not budget_file.is_file():
        return None
    try:
        payload = json.loads(budget_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    default_max = payload.get("default_max_lines")
    raw_overrides = payload.get("overrides", {})
    if type(default_max) is not int or not isinstance(raw_overrides, dict):
        return None
    if not all(isinstance(key, str) and type(val) is int for key, val in raw_overrides.items()):
        return None
    return default_max, dict(raw_overrides)


def line_count(worktree: str, path: str) -> int | None:
    target = Path(worktree, path)
    if not target.is_file():
        return None
    try:
        return len(target.read_text(encoding="utf-8").splitlines())
    except (OSError, UnicodeDecodeError):
        return None
