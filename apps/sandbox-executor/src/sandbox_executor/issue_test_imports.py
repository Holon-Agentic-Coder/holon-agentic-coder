from __future__ import annotations

import ast
import importlib.util
import json
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from sandbox_executor.intent_scope_graph import module_name, parse_python_trees

_PACKAGE_INIT_NAME = "__init__.py"
_STAR_NAME = "*"
_LAZY_EXPORTS_NAME = "lazy_exports.json"
_LAZY_ATTRIBUTE = "__getattr__"
# why: an except handler and a match case are no statements and hold statements; an expression holds none
_STATEMENT_HOLDERS = (ast.stmt, ast.excepthandler, ast.match_case)

_ImportedName = tuple[str, str]
_ReExports = Mapping[_ImportedName, Collection[_ImportedName]]


class ReachedModules(NamedTuple):
    directly: frozenset[str]
    indirectly: frozenset[str]


def _from_import_base(node: ast.ImportFrom, importer: str) -> str | None:
    if not node.level:
        return node.module
    package = module_name((PurePosixPath(importer).parent / _PACKAGE_INIT_NAME).as_posix())
    try:
        return importlib.util.resolve_name("." * node.level + (node.module or ""), package)
    except ImportError:
        return None


def _from_imported_aliases(nodes: Iterable[ast.AST], importer: str) -> Iterator[tuple[str, ast.alias]]:
    for node in nodes:
        if isinstance(node, ast.ImportFrom) and (base := _from_import_base(node, importer)):
            for alias in node.names:
                yield base, alias


def _module_level_nodes(tree: ast.Module) -> Iterator[ast.AST]:
    # why: a package init can nest deeper than the recursion limit, so the blocks are walked with a stack
    blocks_to_walk: list[ast.AST] = [tree]
    while blocks_to_walk:
        block = blocks_to_walk.pop()
        yield block
        # why: a name imported inside a function or class body is not a name of the package
        if not isinstance(block, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            blocks_to_walk.extend(
                child for child in ast.iter_child_nodes(block) if isinstance(child, _STATEMENT_HOLDERS)
            )


def _re_exports_of_packages(init_trees: Mapping[str, ast.Module]) -> dict[_ImportedName, set[_ImportedName]]:
    re_exports: dict[_ImportedName, set[_ImportedName]] = defaultdict(set)
    for init_path, tree in init_trees.items():
        package = module_name(init_path)
        if package is None:
            continue
        for base, alias in _from_imported_aliases(_module_level_nodes(tree), init_path):
            if alias.name != _STAR_NAME:
                re_exports[package, alias.asname or alias.name].add((base, alias.name))
    return re_exports


def _module_level_bound_names(tree: ast.Module) -> Iterator[str]:
    for node in _module_level_nodes(tree):
        match node:
            case ast.Import(names=aliases) | ast.ImportFrom(names=aliases):
                yield from (alias.asname or alias.name for alias in aliases)
            case ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name) | ast.AnnAssign(target=ast.Name(id=name)):
                yield name
            case ast.Assign(targets=targets):
                yield from (target.id for target in targets if isinstance(target, ast.Name))


def _lazy_exports_by_owner(worktree: str, data_path: str) -> dict[str, list[str]]:
    try:
        lazy_exports = json.loads(Path(worktree, data_path).read_text(encoding="utf-8"))
    # why: the data file is repository content, so an unreadable one adds no re-export and never stops the draft
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return {}
    if not isinstance(lazy_exports, dict):
        return {}
    # why: a partly malformed map is ignored whole, so no half of it is followed
    if not all(
        isinstance(names, list) and all(isinstance(name, str) for name in names) for names in lazy_exports.values()
    ):
        return {}
    return lazy_exports


def _lazy_re_exports(
    init_trees: Mapping[str, ast.Module], tracked: Collection[str], worktree: str
) -> dict[_ImportedName, set[_ImportedName]]:
    re_exports: dict[_ImportedName, set[_ImportedName]] = defaultdict(set)
    for init_path, tree in init_trees.items():
        package = module_name(init_path)
        data_path = (PurePosixPath(init_path).parent / _LAZY_EXPORTS_NAME).as_posix()
        if package is None or data_path not in tracked or not _files_that_are_no_symlink([data_path], worktree):
            continue
        if _LAZY_ATTRIBUTE not in set(_module_level_bound_names(tree)):
            continue
        for owner, names in _lazy_exports_by_owner(worktree, data_path).items():
            for name in names:
                re_exports[package, name].add((owner, name))
    return re_exports


def _modules_behind_re_export(
    imported: _ImportedName, re_exports: _ReExports, tracked_modules: Collection[str]
) -> set[str]:
    reached: set[str] = set()
    followed: set[_ImportedName] = set()
    origins_to_follow = list(re_exports.get(imported, ()))
    while origins_to_follow:
        origin = origins_to_follow.pop()
        # why: packages can re-export from each other, so each origin is followed once and a cycle ends
        if origin in followed:
            continue
        followed.add(origin)
        base, name = origin
        sub_module = f"{base}.{name}"
        if sub_module in tracked_modules:
            reached.add(sub_module)
        else:
            reached.add(base)
            origins_to_follow.extend(re_exports.get(origin, ()))
    return reached


def _literal_import_module_names(tree: ast.Module) -> Iterator[str]:
    for node in ast.walk(tree):
        match node:
            case ast.Call(
                func=ast.Name(id="import_module") | ast.Attribute(value=ast.Name(id="importlib"), attr="import_module"),
                args=[ast.Constant(value=str(literal_name)), *_],
            ):
                yield literal_name


def _reached_modules(
    tree: ast.Module, test_file: str, re_exports: _ReExports, tracked_modules: Collection[str]
) -> ReachedModules:
    plain_imports = (node for node in ast.walk(tree) if isinstance(node, ast.Import))
    directly = {alias.name for node in plain_imports for alias in node.names}
    indirectly = set(_literal_import_module_names(tree))
    for base, alias in _from_imported_aliases(ast.walk(tree), test_file):
        member = f"{base}.{alias.name}"
        # why: a name imported from a package can be one of its sub-modules, and then the package is not imported
        if member in tracked_modules:
            directly.add(member)
        else:
            directly.add(base)
            indirectly |= _modules_behind_re_export((base, alias.name), re_exports, tracked_modules)
    return ReachedModules(frozenset(directly), frozenset(indirectly - directly))


def _files_that_are_no_symlink(paths: Iterable[str], worktree: str) -> list[str]:
    # why: a tracked symlink can point outside the worktree, and no file outside it is read
    return [path for path in paths if not Path(worktree, path).is_symlink()]


def modules_reached_by_test_file(
    test_files: Iterable[str], tracked: Collection[str], worktree: str
) -> dict[str, ReachedModules]:
    package_inits = [path for path in tracked if PurePosixPath(path).name == _PACKAGE_INIT_NAME]
    init_trees = parse_python_trees(worktree, _files_that_are_no_symlink(package_inits, worktree))
    re_exports = _re_exports_of_packages(init_trees)
    for imported, origins in _lazy_re_exports(init_trees, set(tracked), worktree).items():
        re_exports[imported] |= origins
    tracked_modules = {module for path in tracked if (module := module_name(path))}
    test_trees = parse_python_trees(worktree, _files_that_are_no_symlink(test_files, worktree))
    return {
        test_file: _reached_modules(tree, test_file, re_exports, tracked_modules)
        for test_file, tree in test_trees.items()
    }
