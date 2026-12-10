from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import dataclass

from sandbox_executor.intent_prototype_callers import grep_files
from sandbox_executor.intent_prototype_findings import Finding, changed_python_files
from sandbox_executor.intent_prototype_imports import (
    ImportBindings,
    ModuleIndex,
    dotted_name,
    import_bindings,
    module_of_expression,
    parse_source,
)
from sandbox_executor.intent_prototype_patch import PatchedFile, PrototypeTree, read_at

MOVED_NAMES = "moved-names"
_ATTRIBUTE_CALLEES = frozenset({"setattr", "getattr", "hasattr", "delattr", "object"})


@dataclass(frozen=True)
class MovedReference:
    finding: Finding
    re_exported: bool


@dataclass(frozen=True)
class _MovedModule:
    path: str
    re_exported_by_name: dict[str, bool]


@dataclass(frozen=True)
class _ReferenceSearch:
    path: str
    module: ast.Module
    bindings: ImportBindings
    index: ModuleIndex
    old_path: str
    names: frozenset[str]

    def resolves_to_old_module(self, node: ast.AST) -> bool:
        return module_of_expression(node, self.bindings) == self.old_path


def _guarded_blocks(statement: ast.stmt) -> list[list[ast.stmt]]:
    if isinstance(statement, (ast.Try, ast.TryStar)):
        return [
            statement.body,
            statement.orelse,
            statement.finalbody,
            *(handler.body for handler in statement.handlers),
        ]
    if isinstance(statement, ast.If):
        return [statement.body, statement.orelse]
    if isinstance(statement, (ast.With, ast.AsyncWith)):
        return [statement.body]
    return []


def _module_level_statements(statements: list[ast.stmt]) -> Iterator[ast.stmt]:
    for statement in statements:
        yield statement
        for block in _guarded_blocks(statement):
            yield from _module_level_statements(block)


def _target_names(target: ast.expr) -> Iterator[str]:
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            yield from _target_names(element)
    elif isinstance(target, ast.Starred):
        yield from _target_names(target.value)


def _bound_by(statement: ast.stmt) -> Iterator[str]:
    if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        yield statement.name
    elif isinstance(statement, ast.Assign):
        for target in statement.targets:
            yield from _target_names(target)
    elif isinstance(statement, ast.AnnAssign):
        yield from _target_names(statement.target)


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


def _defined_names(module: ast.Module) -> set[str]:
    return {
        name
        for statement in _module_level_statements(module.body)
        for name in _bound_by(statement)
        if not _is_dunder(name)
    }


def _imported_by(statement: ast.stmt) -> Iterator[str]:
    if isinstance(statement, ast.Import):
        for alias in statement.names:
            yield alias.asname or alias.name.split(".")[0]
    elif isinstance(statement, ast.ImportFrom):
        for alias in statement.names:
            yield alias.asname or alias.name


def _imported_names(module: ast.Module) -> set[str]:
    return {name for statement in _module_level_statements(module.body) for name in _imported_by(statement)}


def _moved_names(patched: PatchedFile) -> dict[str, bool]:
    before = parse_source(patched.before)
    after = parse_source(patched.after)
    # why: an unparsable prototype would make every name look moved and refuse every reference strictly
    if before is None or after is None:
        return {}
    re_exports = _imported_names(after)
    return {name: name in re_exports for name in _defined_names(before) - _defined_names(after)}


def _moved_modules(tree: PrototypeTree) -> Iterator[_MovedModule]:
    for patched in changed_python_files(tree):
        moved = {} if patched.is_new else _moved_names(patched)
        if moved:
            yield _MovedModule(patched.path, moved)


def _from_import_lines(search: _ReferenceSearch) -> Iterator[tuple[int, str]]:
    for item in search.bindings.symbol_imports:
        if item.module_path == search.old_path and item.name in search.names:
            yield item.line, item.name


def _attribute_lines(search: _ReferenceSearch) -> Iterator[tuple[int, str]]:
    for node in ast.walk(search.module):
        if isinstance(node, ast.Attribute) and node.attr in search.names and search.resolves_to_old_module(node.value):
            yield node.lineno, node.attr


def _attribute_call_name(search: _ReferenceSearch, node: ast.Call) -> str | None:
    callee = dotted_name(node.func) or ""
    if callee.rpartition(".")[2] not in _ATTRIBUTE_CALLEES or len(node.args) < 2:
        return None
    literal = node.args[1]
    if not (isinstance(literal, ast.Constant) and isinstance(literal.value, str)):
        return None
    return literal.value if literal.value in search.names and search.resolves_to_old_module(node.args[0]) else None


def _attribute_call_lines(search: _ReferenceSearch) -> Iterator[tuple[int, str]]:
    for node in ast.walk(search.module):
        name = _attribute_call_name(search, node) if isinstance(node, ast.Call) else None
        if name:
            yield node.lineno, name


def _dotted_target_names(search: _ReferenceSearch, text: str) -> Iterator[str]:
    parts = text.split(".")
    if len(parts) < 2 or not all(part.isidentifier() for part in parts):
        return
    for split in range(1, len(parts)):
        if (
            parts[split] in search.names
            and search.index.resolve(".".join(parts[:split]), search.path) == search.old_path
        ):
            yield parts[split]


def _dotted_string_lines(search: _ReferenceSearch) -> Iterator[tuple[int, str]]:
    for node in ast.walk(search.module):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            for name in _dotted_target_names(search, node.value):
                yield node.lineno, name


def _reference_lines(search: _ReferenceSearch) -> Iterator[tuple[int, str]]:
    yield from _from_import_lines(search)
    yield from _attribute_lines(search)
    yield from _attribute_call_lines(search)
    yield from _dotted_string_lines(search)


def _referencing_source(worktree: str, tree: PrototypeTree, path: str) -> str | None:
    patched = tree.files.get(path)
    if patched is None:
        return read_at(worktree, tree.base_sha, path)
    return None if patched.is_deleted else patched.after


def _file_references(
    worktree: str, tree: PrototypeTree, index: ModuleIndex, path: str, moved: _MovedModule
) -> Iterator[MovedReference]:
    module = parse_source(_referencing_source(worktree, tree, path) or "")
    if module is None:
        return
    names = frozenset(moved.re_exported_by_name)
    search = _ReferenceSearch(path, module, import_bindings(module, path, index), index, moved.path, names)
    for line, name in _reference_lines(search):
        finding = Finding(MOVED_NAMES, path, name, path, line, moved.path)
        yield MovedReference(finding, moved.re_exported_by_name[name])


def moved_name_references(worktree: str, tree: PrototypeTree, index: ModuleIndex) -> list[MovedReference]:
    found: set[MovedReference] = set()
    for moved in _moved_modules(tree):
        candidates = grep_files(worktree, tree.base_sha, sorted(moved.re_exported_by_name)) - {moved.path}
        for path in sorted(candidates):
            found.update(_file_references(worktree, tree, index, path, moved))
    return sorted(
        found, key=lambda reference: (reference.finding.module_path, reference.finding.line, reference.finding.name)
    )
