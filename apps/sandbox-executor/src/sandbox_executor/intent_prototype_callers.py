from __future__ import annotations

import ast
import copy
from collections.abc import Iterator
from dataclasses import dataclass

from sandbox_executor.git import run_git
from sandbox_executor.intent_prototype_findings import CALLERS, Finding, changed_python_files
from sandbox_executor.intent_prototype_imports import (
    ImportBindings,
    ModuleIndex,
    dotted_name,
    import_bindings,
    parse_source,
)
from sandbox_executor.intent_prototype_patch import PatchedFile, PrototypeTree, read_at

_GREP_NAMES_PER_CALL = 50
_GREP_NO_MATCH = 1

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True)
class _ChangedModule:
    patched: PatchedFile
    helper_names: frozenset[str]


class _TypingStripper(ast.NodeTransformer):
    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        return self._strip_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AST:
        return self._strip_function(node)

    def _strip_function(self, node: FunctionNode) -> ast.AST:
        node.returns = None
        if node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant):
            node.body = node.body[1:]
        self.generic_visit(node)
        return node

    def visit_arg(self, node: ast.arg) -> ast.AST:
        node.annotation = None
        return node

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST | None:
        if node.value is None:
            return None
        return ast.Assign(targets=[node.target], value=self.visit(node.value))

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        callee = dotted_name(node.func) or ""
        if callee.rpartition(".")[2] == "cast" and len(node.args) == 2:
            return node.args[1]
        return node


def _behaviour_dump(node: FunctionNode) -> str:
    stripped = _TypingStripper().visit(copy.deepcopy(node))
    return ast.dump(stripped, include_attributes=False)


def _functions(module: ast.Module | None) -> dict[str, FunctionNode]:
    found: dict[str, FunctionNode] = {}
    for node in module.body if module else []:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found[node.name] = node
        elif isinstance(node, ast.ClassDef):
            for member in node.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    found[f"{node.name}.{member.name}"] = member
    return found


def _called_names(node: FunctionNode) -> set[str]:
    called: set[str] = set()
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        if isinstance(child.func, ast.Name):
            called.add(child.func.id)
        elif isinstance(child.func, ast.Attribute) and dotted_name(child.func.value) in ("self", "cls"):
            called.add(child.func.attr)
    return called


def _with_same_file_callers(changed: set[str], functions: dict[str, FunctionNode]) -> set[str]:
    closure = set(changed)
    while True:
        short_names = {name.rpartition(".")[2] for name in closure}
        grown = closure | {name for name, node in functions.items() if _called_names(node) & short_names}
        if grown == closure:
            return closure
        closure = grown


def behaviour_changed(before: str, after: str) -> set[str]:
    before_functions = _functions(parse_source(before))
    after_functions = _functions(parse_source(after))
    changed = {
        name
        for name, node in before_functions.items()
        if name not in after_functions or _behaviour_dump(node) != _behaviour_dump(after_functions[name])
    }
    return _with_same_file_callers(changed, before_functions)


def exposed_helper_names(changed: set[str]) -> set[str]:
    return {part for name in changed for part in name.split(".")}


def _grep_files(worktree: str, sha: str, names: list[str]) -> set[str]:
    files: set[str] = set()
    for start in range(0, len(names), _GREP_NAMES_PER_CALL):
        patterns = [argument for name in names[start : start + _GREP_NAMES_PER_CALL] for argument in ("-e", name)]
        result = run_git(["grep", "-l", "-w", "-I", *patterns, sha, "--", "*.py"], cwd=worktree, check=False)
        if result.returncode not in (0, _GREP_NO_MATCH):
            raise ValueError(f"cannot search the callers at {sha} in {worktree}: {result.stderr.strip()}")
        files.update(line.removeprefix(f"{sha}:") for line in result.stdout.splitlines() if line)
    return files


def _caller_lines(
    module: ast.Module, bindings: ImportBindings, changed_path: str, names: frozenset[str]
) -> Iterator[tuple[int, str]]:
    aliases = {local for local, path in bindings.module_aliases.items() if path == changed_path}
    imported = {item.local_name: item.name for item in bindings.symbol_imports if item.module_path == changed_path}
    for item in bindings.symbol_imports:
        if item.module_path == changed_path and item.name in names:
            yield item.line, item.name
    for node in ast.walk(module):
        if isinstance(node, ast.Attribute) and node.attr in names and dotted_name(node.value) in aliases:
            yield node.lineno, node.attr
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and imported.get(node.func.id) in names:
            yield node.lineno, imported[node.func.id]


def _file_caller_findings(
    worktree: str, sha: str, caller_path: str, changed: _ChangedModule, index: ModuleIndex
) -> list[Finding]:
    module = parse_source(read_at(worktree, sha, caller_path) or "")
    if module is None:
        return []
    bindings = import_bindings(module, caller_path, index)
    changed_path = changed.patched.path
    return [
        Finding(CALLERS, caller_path, name, caller_path, line, changed_path)
        for line, name in _caller_lines(module, bindings, changed_path, changed.helper_names)
    ]


def caller_findings(worktree: str, tree: PrototypeTree, index: ModuleIndex) -> list[Finding]:
    found: set[Finding] = set()
    for patched in changed_python_files(tree):
        if patched.is_new:
            continue
        helper_names = exposed_helper_names(behaviour_changed(patched.before, patched.after))
        changed = _ChangedModule(patched, frozenset(helper_names))
        if not changed.helper_names:
            continue
        for caller_path in sorted(_grep_files(worktree, tree.base_sha, sorted(changed.helper_names)) - {patched.path}):
            found.update(_file_caller_findings(worktree, tree.base_sha, caller_path, changed, index))
    return sorted(found, key=lambda finding: (finding.module_path, finding.line, finding.name))
