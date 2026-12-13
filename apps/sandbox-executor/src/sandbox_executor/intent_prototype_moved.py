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
_DEFINING_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_IMPORT_NODES = (ast.Import, ast.ImportFrom)
_TARGETED_CALLEES = frozenset({"setattr", "getattr", "hasattr", "delattr", "patch.object", "monkeypatch.setattr"})


@dataclass(frozen=True)
class _MovedTarget:
    old_path: str
    names: frozenset[str]


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


def _target_names(target: ast.expr) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    # why: a tuple, list or starred binding still defines its names, so a removed binding removes those names too
    if isinstance(target, ast.Starred):
        return _target_names(target.value)
    if isinstance(target, ast.Tuple | ast.List):
        return [name for element in target.elts for name in _target_names(element)]
    return []


def _bound_name(node: ast.stmt) -> list[str]:
    if isinstance(node, _DEFINING_NODES):
        return [node.name]
    if isinstance(node, ast.Assign):
        return [name for target in node.targets for name in _target_names(target)]
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return [node.target.id]
    return []


def _defined_names(module: ast.Module | None) -> set[str]:
    return {name for node in (module.body if module else ()) for name in _bound_name(node)}


def moved_names(patched: PatchedFile) -> set[str]:
    before = _defined_names(parse_source(patched.before))
    after = _defined_names(parse_source(patched.after))
    return {name for name in before - after if not _is_dunder(name)}


def re_exported_names(patched: PatchedFile) -> set[str]:
    module = parse_source(patched.after)
    imported = {
        alias.asname or alias.name
        for node in (module.body if module else ())
        if isinstance(node, _IMPORT_NODES)
        for alias in node.names
    }
    return moved_names(patched) & imported


def _module_aliases(bindings: ImportBindings, old_path: str) -> set[str]:
    return {local for local, path in bindings.module_aliases.items() if path == old_path}


def _from_import_lines(bindings: ImportBindings, target: _MovedTarget) -> Iterator[tuple[int, str]]:
    for item in bindings.symbol_imports:
        if item.module_path == target.old_path and item.name in target.names:
            yield item.line, item.name


def _attribute_lines(module: ast.Module, bindings: ImportBindings, target: _MovedTarget) -> Iterator[tuple[int, str]]:
    aliases = _module_aliases(bindings, target.old_path)
    for node in ast.walk(module):
        # why: an attribute access without a call still resolves through the old module, so a moved name breaks it too
        if isinstance(node, ast.Attribute) and node.attr in target.names and dotted_name(node.value) in aliases:
            yield node.lineno, node.attr


def _is_targeted_callee(func: ast.expr) -> bool:
    callee = dotted_name(func) or ""
    return any(callee == name or callee.endswith(f".{name}") for name in _TARGETED_CALLEES)


def _targeted_call_lines(
    module: ast.Module, bindings: ImportBindings, target: _MovedTarget
) -> Iterator[tuple[int, str]]:
    for node in ast.walk(module):
        if not isinstance(node, ast.Call) or len(node.args) < 2 or not _is_targeted_callee(node.func):
            continue
        if module_of_expression(node.args[0], bindings) != target.old_path:
            continue
        literal = node.args[1]
        if isinstance(literal, ast.Constant) and isinstance(literal.value, str) and literal.value in target.names:
            yield node.lineno, literal.value


def _dotted_segments(text: str, index: ModuleIndex, importer_path: str) -> Iterator[tuple[str, str]]:
    parts = text.split(".")
    for end in range(1, len(parts)):
        path = index.resolve(".".join(parts[:end]), importer_path)
        if path:
            yield parts[-1], path


def _dotted_string_lines(
    module: ast.Module, index: ModuleIndex, candidate_path: str, target: _MovedTarget
) -> Iterator[tuple[int, str]]:
    for node in ast.walk(module):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        for name, path in _dotted_segments(node.value, index, candidate_path):
            if path == target.old_path and name in target.names:
                yield node.lineno, name


def _file_moved_findings(
    worktree: str, sha: str, candidate_path: str, target: _MovedTarget, index: ModuleIndex
) -> list[Finding]:
    module = parse_source(read_at(worktree, sha, candidate_path) or "")
    if module is None:
        return []
    bindings = import_bindings(module, candidate_path, index)
    references = [
        *_from_import_lines(bindings, target),
        *_attribute_lines(module, bindings, target),
        *_targeted_call_lines(module, bindings, target),
        *_dotted_string_lines(module, index, candidate_path, target),
    ]
    return [
        Finding(MOVED_NAMES, candidate_path, name, candidate_path, line, target.old_path) for line, name in references
    ]


def moved_name_findings(worktree: str, tree: PrototypeTree, index: ModuleIndex) -> list[Finding]:
    found: set[Finding] = set()
    for patched in changed_python_files(tree):
        if patched.is_new:
            continue
        target = _MovedTarget(patched.path, frozenset(moved_names(patched)))
        if not target.names:
            continue
        candidates = grep_files(worktree, tree.base_sha, sorted(target.names)) - {patched.path}
        for candidate_path in sorted(candidates):
            found.update(_file_moved_findings(worktree, tree.base_sha, candidate_path, target, index))
    return sorted(found, key=lambda finding: (finding.module_path, finding.line, finding.name))
