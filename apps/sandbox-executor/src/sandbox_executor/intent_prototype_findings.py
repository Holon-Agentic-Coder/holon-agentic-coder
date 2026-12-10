from __future__ import annotations

import ast
import io
import re
import tokenize
from collections.abc import Iterator
from dataclasses import dataclass

from sandbox_executor.intent_prototype_imports import (
    ImportBindings,
    ModuleIndex,
    import_bindings,
    module_of_expression,
    modules_named_by,
    parse_source,
)
from sandbox_executor.intent_prototype_patch import PatchedFile, PrototypeTree

PRIVATE_NAMES = "private-names"
TYPE_CHECKER_DODGES = "type-checker-dodges"
CALLERS = "callers"
_ATTRIBUTE_BUILTINS = frozenset({"getattr", "setattr", "hasattr", "delattr"})
_TYPE_IGNORE = "type: ignore"
_PRIVATE_NAME_RE = re.compile(r"^_(?!_.*__$)")


@dataclass(frozen=True)
class Finding:
    check: str
    module_path: str
    name: str
    path: str
    line: int
    changed_path: str = ""

    @property
    def location(self) -> str:
        return f"{self.path}:{self.line}"


@dataclass(frozen=True)
class _AddedLineSource:
    patched: PatchedFile
    bindings: ImportBindings

    def touches_added_line(self, node: ast.AST) -> bool:
        first = getattr(node, "lineno", 0)
        last = getattr(node, "end_lineno", None) or first
        return any(line in self.patched.added_lines for line in range(first, last + 1))

    def finding(self, check: str, module_path: str, name: str, node: ast.AST) -> Finding | None:
        if module_path == self.patched.path:
            return None
        return Finding(check, module_path, name, self.patched.path, getattr(node, "lineno", 0))


def changed_python_files(tree: PrototypeTree) -> list[PatchedFile]:
    return [patched for patched in tree.files.values() if patched.path.endswith(".py") and not patched.is_deleted]


def is_private(name: str) -> bool:
    return _PRIVATE_NAME_RE.match(name) is not None


def _private_import_findings(source: _AddedLineSource, node: ast.ImportFrom) -> Iterator[Finding | None]:
    for alias in node.names:
        imported = source.bindings.module_aliases.get(alias.asname or alias.name)
        module_path = imported or source.bindings.symbol_module(alias.asname or alias.name)
        if module_path and is_private(alias.name):
            yield source.finding(PRIVATE_NAMES, module_path, alias.name, node)


def _private_attribute_findings(source: _AddedLineSource, node: ast.Attribute) -> Iterator[Finding | None]:
    module_path = module_of_expression(node.value, source.bindings)
    if module_path and is_private(node.attr):
        yield source.finding(PRIVATE_NAMES, module_path, ast.unparse(node), node)


def _vars_lookup_findings(source: _AddedLineSource, node: ast.Subscript) -> Iterator[Finding | None]:
    call = node.value
    if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "vars" and call.args:
        module_path = module_of_expression(call.args[0], source.bindings)
        if module_path:
            yield source.finding(TYPE_CHECKER_DODGES, module_path, ast.unparse(node), node)


def _is_cast(func: ast.expr) -> bool:
    name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
    return name == "cast"


def _call_findings(source: _AddedLineSource, node: ast.Call) -> Iterator[Finding | None]:
    func = node.func
    if isinstance(func, ast.Name) and func.id in _ATTRIBUTE_BUILTINS and len(node.args) >= 2:
        module_path = module_of_expression(node.args[0], source.bindings)
        literal = node.args[1]
        if module_path and isinstance(literal, ast.Constant) and isinstance(literal.value, str):
            yield source.finding(TYPE_CHECKER_DODGES, module_path, ast.unparse(node), node)
    elif _is_cast(func):
        for argument in node.args:
            for module_path in sorted(modules_named_by(argument, source.bindings)):
                yield source.finding(TYPE_CHECKER_DODGES, module_path, ast.unparse(node), node)


def _node_findings(source: _AddedLineSource, node: ast.AST) -> Iterator[Finding | None]:
    if isinstance(node, ast.ImportFrom):
        yield from _private_import_findings(source, node)
    elif isinstance(node, ast.Attribute):
        yield from _private_attribute_findings(source, node)
    elif isinstance(node, ast.Subscript):
        yield from _vars_lookup_findings(source, node)
    elif isinstance(node, ast.Call):
        yield from _call_findings(source, node)


def _type_ignore_lines(text: str, added_lines: frozenset[int]) -> list[int]:
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, SyntaxError):
        return []
    return [
        token.start[0]
        for token in tokens
        if token.type == tokenize.COMMENT and _TYPE_IGNORE in token.string and token.start[0] in added_lines
    ]


def _innermost_statement(module: ast.Module, line: int) -> ast.stmt | None:
    covering = [
        node
        for node in ast.walk(module)
        if isinstance(node, ast.stmt) and node.lineno <= line <= (node.end_lineno or node.lineno)
    ]
    return min(covering, key=lambda node: (node.end_lineno or node.lineno) - node.lineno, default=None)


def _type_ignore_findings(source: _AddedLineSource, module: ast.Module) -> Iterator[Finding | None]:
    for line in _type_ignore_lines(source.patched.after, source.patched.added_lines):
        statement = _innermost_statement(module, line)
        if statement is None:
            continue
        for module_path in sorted(modules_named_by(statement, source.bindings)):
            name = f"{ast.unparse(statement).splitlines()[0]}  # {_TYPE_IGNORE}"
            yield source.finding(TYPE_CHECKER_DODGES, module_path, name, statement)


def _file_findings(patched: PatchedFile, index: ModuleIndex) -> Iterator[Finding | None]:
    module = parse_source(patched.after)
    if module is None:
        return
    source = _AddedLineSource(patched, import_bindings(module, patched.path, index))
    for node in ast.walk(module):
        if source.touches_added_line(node):
            yield from _node_findings(source, node)
    yield from _type_ignore_findings(source, module)


def added_line_findings(tree: PrototypeTree, index: ModuleIndex) -> list[Finding]:
    found = {
        finding
        for patched in changed_python_files(tree)
        for finding in _file_findings(patched, index)
        if finding is not None
    }
    return sorted(found, key=lambda finding: (finding.check, finding.module_path, finding.path, finding.line))
