from __future__ import annotations

import ast
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from sandbox_executor.git import run_git


@dataclass(frozen=True)
class ModuleIndex:
    paths: frozenset[str]
    by_dotted: dict[str, tuple[str, ...]]

    def resolve(self, dotted: str, importer_path: str) -> str | None:
        candidates = self.by_dotted.get(dotted, ())
        if not candidates:
            return None
        importer_parts = PurePosixPath(importer_path).parts
        return max(
            sorted(candidates), key=lambda path: _shared_prefix_length(PurePosixPath(path).parts, importer_parts)
        )

    def path_under(self, stem: PurePosixPath) -> str | None:
        for candidate in (f"{stem}.py", f"{stem}/__init__.py"):
            if candidate in self.paths:
                return candidate
        return None


@dataclass(frozen=True)
class SymbolImport:
    module_path: str
    name: str
    local_name: str
    line: int


@dataclass(frozen=True)
class ImportBindings:
    module_aliases: dict[str, str] = field(default_factory=dict)
    symbol_imports: tuple[SymbolImport, ...] = ()

    def symbol_module(self, local_name: str) -> str | None:
        found = next((item for item in self.symbol_imports if item.local_name == local_name), None)
        return found.module_path if found else None


def _shared_prefix_length(left: tuple[str, ...], right: tuple[str, ...]) -> int:
    length = 0
    for left_part, right_part in zip(left, right, strict=False):
        if left_part != right_part:
            break
        length += 1
    return length


def _is_import_root(parts: list[str], start: int, paths: frozenset[str]) -> bool:
    if start == 0:
        return True
    if "/".join([*parts[:start], "__init__.py"]) in paths or parts[start] in sys.stdlib_module_names:
        return False
    # why: under a src/ layout only the src/ directory is on sys.path, so PEP 420 package interiors are not roots
    src_ends = [index + 1 for index, part in enumerate(parts[:-1]) if part == "src"]
    return start <= src_ends[-1] if src_ends else True


def _module_names(path: str, paths: frozenset[str]) -> list[str]:
    parts = path.removesuffix(".py").split("/")
    parts = parts[:-1] if parts[-1] == "__init__" else parts
    return [".".join(parts[start:]) for start in range(len(parts)) if _is_import_root(parts, start, paths)]


def build_module_index(python_paths: Iterable[str]) -> ModuleIndex:
    paths = frozenset(path for path in python_paths if path.endswith(".py"))
    by_dotted: dict[str, list[str]] = {}
    for path in sorted(paths):
        for dotted in _module_names(path, paths):
            by_dotted.setdefault(dotted, []).append(path)
    return ModuleIndex(paths, {dotted: tuple(found) for dotted, found in by_dotted.items()})


def module_index(worktree: str, sha: str, extra_paths: Iterable[str]) -> ModuleIndex:
    result = run_git(["ls-tree", "-r", "--name-only", sha], cwd=worktree, check=False)
    if result.returncode != 0:
        raise ValueError(f"cannot list the files at {sha} in {worktree}: {result.stderr.strip()}")
    return build_module_index([*result.stdout.splitlines(), *extra_paths])


def _locate(index: ModuleIndex, node: ast.ImportFrom, importer_path: str, member: str | None) -> str | None:
    dotted_parts = [part for part in (node.module, member) if part]
    if node.level == 0:
        return index.resolve(".".join(dotted_parts), importer_path)
    parents = PurePosixPath(importer_path).parents
    if node.level > len(parents):
        return None
    return index.path_under(parents[node.level - 1].joinpath(*".".join(dotted_parts).split(".")))


def _bind_import(node: ast.Import, importer_path: str, index: ModuleIndex, aliases: dict[str, str]) -> None:
    for alias in node.names:
        if alias.asname:
            target = index.resolve(alias.name, importer_path)
            if target:
                aliases[alias.asname] = target
            continue
        parts = alias.name.split(".")
        for end in range(1, len(parts) + 1):
            chain = ".".join(parts[:end])
            target = index.resolve(chain, importer_path)
            if target:
                aliases[chain] = target


def _bind_import_from(
    node: ast.ImportFrom, importer_path: str, index: ModuleIndex, aliases: dict[str, str]
) -> list[SymbolImport]:
    module_path = _locate(index, node, importer_path, None)
    symbols: list[SymbolImport] = []
    for alias in node.names:
        local_name = alias.asname or alias.name
        submodule = _locate(index, node, importer_path, alias.name)
        if submodule:
            aliases[local_name] = submodule
        elif module_path:
            symbols.append(SymbolImport(module_path, alias.name, local_name, node.lineno))
    return symbols


def parse_source(source: str) -> ast.Module | None:
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError):
        return None


def import_bindings(tree: ast.Module | None, importer_path: str, index: ModuleIndex) -> ImportBindings:
    aliases: dict[str, str] = {}
    symbols: list[SymbolImport] = []
    for node in ast.walk(tree) if tree else ():
        if isinstance(node, ast.Import):
            _bind_import(node, importer_path, index, aliases)
        elif isinstance(node, ast.ImportFrom):
            symbols.extend(_bind_import_from(node, importer_path, index, aliases))
    return ImportBindings(aliases, tuple(symbols))


def dotted_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = dotted_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else None
    return None


def module_of_expression(node: ast.AST, bindings: ImportBindings) -> str | None:
    dotted = dotted_name(node)
    return bindings.module_aliases.get(dotted) if dotted else None


def modules_named_by(node: ast.AST, bindings: ImportBindings) -> set[str]:
    modules: set[str] = set()
    for child in ast.walk(node):
        module_path = module_of_expression(child, bindings)
        if module_path is None and isinstance(child, ast.Name):
            module_path = bindings.symbol_module(child.id)
        if module_path:
            modules.add(module_path)
    return modules
