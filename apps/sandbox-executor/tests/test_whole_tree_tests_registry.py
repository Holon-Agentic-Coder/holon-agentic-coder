from __future__ import annotations

import ast
import json
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
TESTS_ROOT = REPO_ROOT / "apps" / "sandbox-executor" / "tests"
REGISTRY_PATH = REPO_ROOT / "holon-config" / "hygiene" / "whole_tree_tests.json"
TIMINGS_PATH = REPO_ROOT / "scripts" / "unit_test_timings.json"

MISSING_TIMING_SECONDS = 5.0
MAX_FOUR_CORE_SECONDS = 90.0
WORKER_COUNT = 4

SCAN_METHODS = frozenset({"rglob", "glob", "iterdir"})
OS_SCAN_FUNCS = frozenset({"walk", "scandir"})
TEMP_ROOT_NAMES = frozenset({"tmp_path", "tmpdir", "tmp_dir", "temp_dir", "tempdir"})
TEMP_FACTORY_NAMES = frozenset({"TemporaryDirectory", "mkdtemp"})
EXCLUDED_MARKERS = frozenset({"integration_test", "stress"})
END_TO_END_DIRS = frozenset({"e2e", "end_to_end"})
CLI_ROOT_FLAGS = frozenset({"--root", "--path", "--dir", "--repo", "--repo-root", "--target", "--file"})
CHECKER_ENTRY_NAMES = frozenset({"main", "build_export_map", "scan_directories", "scan_directory", "evaluate_ratchet"})
CHECKER_PREFIXES = ("check_", "scan_", "find_", "collect_", "audit_")

REQUIRED_WHOLE_TREE_TESTS = (
    "apps/sandbox-executor/tests/test_complexity_gate.py",
    "apps/sandbox-executor/tests/test_shallow_wrappers.py",
    "apps/sandbox-executor/tests/test_ref_names.py",
    "apps/sandbox-executor/tests/test_broad_except_cause_logged_b5.py",
    "apps/sandbox-executor/tests/test_import_cycle_ratchet.py",
    "apps/sandbox-executor/tests/test_repository_hygiene.py",
    "apps/sandbox-executor/tests/test_flow_export_map.py",
)

HIDDEN_HELPER_NOTE = "Note: a path hidden in a helper of another file is not recognised by this static scan."


@dataclass(frozen=True)
class _ImportMap:
    modules: dict[str, str]
    symbols: dict[str, tuple[str, str]]
    os_scan_aliases: frozenset[str]


@dataclass
class _ScanContext:
    file_path: Path
    repo_root: Path
    imports: _ImportMap
    env: dict[str, Path] = field(default_factory=dict)
    module_cache: dict[str, dict[str, Path]] = field(default_factory=dict)
    checker_cache: dict[str, bool] = field(default_factory=dict)


@dataclass
class _ScopeState:
    tracked: set[str]
    temp_names: set[str]


def _is_tree_path(path: Path, repo_root: Path) -> bool:
    package_root = repo_root / "apps" / "sandbox-executor" / "src"
    tests_root = repo_root / "apps" / "sandbox-executor" / "tests"
    return path == repo_root or path.is_relative_to(package_root) or path.is_relative_to(tests_root)


def _module_file_for(module_name: str, repo_root: Path) -> Path | None:
    parts = module_name.split(".")
    if not parts:
        return None
    roots = {
        "sandbox_executor": repo_root / "apps" / "sandbox-executor" / "src",
        "tests": repo_root / "apps" / "sandbox-executor",
        "scripts": repo_root,
    }
    anchor = roots.get(parts[0])
    if anchor is None:
        return None
    base = anchor.joinpath(*parts)
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _collect_imports(tree: ast.Module) -> _ImportMap:
    modules: dict[str, str] = {}
    symbols: dict[str, tuple[str, str]] = {}
    os_scan_aliases: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                local = alias.asname or alias.name
                symbols[local] = (node.module, alias.name)
                if node.module == "os" and alias.name in OS_SCAN_FUNCS:
                    os_scan_aliases.add(local)
    return _ImportMap(modules, symbols, frozenset(os_scan_aliases))


def _join_string_args(base: Path, args: list[ast.expr]) -> Path | None:
    current = base
    for arg in args:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            current = current / arg.value
        else:
            return None
    return current


def _eval_imported_symbol(module_name: str, symbol_name: str, ctx: _ScanContext) -> Path | None:
    if module_name not in ctx.module_cache:
        ctx.module_cache[module_name] = {}
        mod_file = _module_file_for(module_name, ctx.repo_root)
        if mod_file is not None:
            ctx.module_cache[module_name] = _module_level_paths(mod_file, ctx.repo_root, ctx.module_cache)
    return ctx.module_cache[module_name].get(symbol_name)


def _eval_method_path_call(func: ast.Attribute, args: list[ast.expr], ctx: _ScanContext) -> Path | None:
    owner = _eval_path_expr(func.value, ctx)
    result: Path | None = None
    if func.attr == "resolve" and owner is not None:
        result = owner
    elif func.attr == "with_name" and owner is not None and len(args) == 1:
        if isinstance(args[0], ast.Constant) and isinstance(args[0].value, str):
            result = owner.with_name(args[0].value)
    elif func.attr == "joinpath" and owner is not None:
        result = _join_string_args(owner, args)
    elif func.attr in {"dirname", "abspath", "realpath"} and len(args) == 1:
        inner = _eval_path_expr(args[0], ctx)
        if inner is not None:
            result = inner.parent if func.attr == "dirname" else inner
    elif func.attr == "join" and args:
        first = _eval_path_expr(args[0], ctx)
        if first is not None:
            result = _join_string_args(first, args[1:])
    return result


def _eval_path_call(node: ast.Call, ctx: _ScanContext) -> Path | None:
    func = node.func
    if isinstance(func, ast.Name) and func.id == "Path" and node.args:
        first = _eval_path_expr(node.args[0], ctx)
        return _join_string_args(first, node.args[1:]) if first is not None else None
    if isinstance(func, ast.Attribute):
        return _eval_method_path_call(func, node.args, ctx)
    return None


def _eval_name_path(name: str, ctx: _ScanContext) -> Path | None:
    if name == "__file__":
        return ctx.file_path
    if name in ctx.env:
        return ctx.env[name]
    if name in ctx.imports.symbols:
        mod, sym = ctx.imports.symbols[name]
        return _eval_imported_symbol(mod, sym, ctx)
    return None


def _eval_attribute_path(node: ast.Attribute, ctx: _ScanContext) -> Path | None:
    if isinstance(node.value, ast.Name):
        mod_name = ctx.imports.modules.get(node.value.id)
        if mod_name is None and node.value.id in ctx.imports.symbols:
            parent_mod, attr = ctx.imports.symbols[node.value.id]
            mod_name = f"{parent_mod}.{attr}"
        if mod_name is not None:
            if node.attr == "__file__":
                return _module_file_for(mod_name, ctx.repo_root)
            resolved = _eval_imported_symbol(mod_name, node.attr, ctx)
            if resolved is not None:
                return resolved
    base = _eval_path_expr(node.value, ctx)
    return base.parent if base is not None and node.attr == "parent" else None


def _eval_parents_subscript(node: ast.Subscript, ctx: _ScanContext) -> Path | None:
    if not (isinstance(node.value, ast.Attribute) and node.value.attr == "parents"):
        return None
    owner = _eval_path_expr(node.value.value, ctx)
    if owner is None or not (isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, int)):
        return None
    parents = owner.parents
    return parents[node.slice.value] if 0 <= node.slice.value < len(parents) else None


def _eval_path_expr(node: ast.expr, ctx: _ScanContext) -> Path | None:
    result: Path | None = None
    if isinstance(node, ast.Name):
        result = _eval_name_path(node.id, ctx)
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left = _eval_path_expr(node.left, ctx)
        if left is not None and isinstance(node.right, ast.Constant) and isinstance(node.right.value, str):
            result = left / node.right.value
    elif isinstance(node, ast.Subscript):
        result = _eval_parents_subscript(node, ctx)
    elif isinstance(node, ast.Attribute):
        result = _eval_attribute_path(node, ctx)
    elif isinstance(node, ast.Call):
        result = _eval_path_call(node, ctx)
    return result


def _eval_collection_tree_path(node: ast.expr, ctx: _ScanContext) -> Path | None:
    if isinstance(node, ast.Tuple | ast.List):
        for elt in node.elts:
            resolved = _eval_path_expr(elt, ctx)
            if resolved is not None and _is_tree_path(resolved, ctx.repo_root):
                return resolved
    return None


def _assignment_target_and_value(stmt: ast.stmt) -> tuple[str | None, ast.expr | None]:
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
        return stmt.targets[0].id, stmt.value
    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
        return stmt.target.id, stmt.value
    return None, None


def _populate_module_env(tree: ast.Module, ctx: _ScanContext) -> None:
    for stmt in tree.body:
        target, value = _assignment_target_and_value(stmt)
        if target is None or value is None:
            continue
        resolved = _eval_path_expr(value, ctx) or _eval_collection_tree_path(value, ctx)
        if resolved is not None:
            ctx.env[target] = resolved


def _module_level_paths(file_path: Path, repo_root: Path, module_cache: dict[str, dict[str, Path]]) -> dict[str, Path]:
    try:
        tree = ast.parse(file_path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return {}
    ctx = _ScanContext(file_path, repo_root, _collect_imports(tree), {}, module_cache)
    _populate_module_env(tree, ctx)
    return ctx.env


def _is_temp_call(node: ast.Call, temp_names: set[str]) -> bool:
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
    if name in TEMP_FACTORY_NAMES:
        return True
    if name == "str" and len(node.args) == 1:
        return _is_temp_expr(node.args[0], temp_names)
    if isinstance(func, ast.Attribute) and _is_temp_expr(func.value, temp_names):
        return True
    return any(_is_temp_expr(arg, temp_names) for arg in node.args)


def _is_temp_expr(node: ast.expr, temp_names: set[str]) -> bool:
    if isinstance(node, ast.Name):
        return node.id in TEMP_ROOT_NAMES or node.id in temp_names
    if isinstance(node, ast.Call):
        return _is_temp_call(node, temp_names)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _is_temp_expr(node.left, temp_names)
    if isinstance(node, ast.Attribute):
        return _is_temp_expr(node.value, temp_names)
    return False


def _call_returns_tracked_path(node: ast.Call, scope: _ScopeState, ctx: _ScanContext) -> bool:
    func = node.func
    if isinstance(func, ast.Name) and func.id in {"Path", "str"} and node.args:
        return _expr_references_tracked(node.args[0], scope, ctx)
    if isinstance(func, ast.Attribute):
        if func.attr in {"resolve", "joinpath"}:
            return _expr_references_tracked(func.value, scope, ctx)
        if func.attr in {"join", "dirname", "abspath", "realpath"} and node.args:
            return _expr_references_tracked(node.args[0], scope, ctx)
    return False


def _expr_references_tracked(node: ast.expr, scope: _ScopeState, ctx: _ScanContext) -> bool:
    if _is_temp_expr(node, scope.temp_names):
        return False
    if isinstance(node, ast.Name):
        return node.id in scope.tracked
    resolved = _eval_path_expr(node, ctx)
    if resolved is not None and _is_tree_path(resolved, ctx.repo_root):
        return True
    result = False
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        result = _expr_references_tracked(node.left, scope, ctx)
    elif isinstance(node, ast.Call):
        result = _call_returns_tracked_path(node, scope, ctx)
    elif isinstance(node, ast.Tuple | ast.List):
        result = any(_expr_references_tracked(elt, scope, ctx) for elt in node.elts)
    elif isinstance(node, ast.Attribute):
        result = _expr_references_tracked(node.value, scope, ctx)
    return result


def _call_is_git_ls_files(node: ast.Call) -> bool:
    return any(isinstance(c, ast.Constant) and c.value == "ls-files" for c in ast.walk(node))


def _node_uses_raw_scan(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    if isinstance(node.func, ast.Attribute) and node.func.attr in SCAN_METHODS | OS_SCAN_FUNCS:
        return True
    if isinstance(node.func, ast.Name) and node.func.id in OS_SCAN_FUNCS:
        return True
    return _call_is_git_ls_files(node)


def _module_is_tree_checker(module_name: str, ctx: _ScanContext) -> bool:
    if module_name in ctx.checker_cache:
        return ctx.checker_cache[module_name]
    ctx.checker_cache[module_name] = False
    if not module_name.startswith(("scripts.", "sandbox_executor.")):
        return False
    mod_file = _module_file_for(module_name, ctx.repo_root)
    if mod_file is None:
        return False
    paths = _module_level_paths(mod_file, ctx.repo_root, ctx.module_cache)
    if not any(_is_tree_path(path, ctx.repo_root) for path in paths.values()):
        return False
    try:
        tree = ast.parse(mod_file.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return False
    scans = any(_node_uses_raw_scan(node) for node in ast.walk(tree))
    ctx.checker_cache[module_name] = scans
    return scans


def _cli_args_override_root(args: list[ast.expr], temp_names: set[str]) -> bool:
    for arg in args:
        if _is_temp_expr(arg, temp_names):
            return True
        if isinstance(arg, ast.List | ast.Tuple):
            for elt in arg.elts:
                if _is_temp_expr(elt, temp_names):
                    return True
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str) and elt.value in CLI_ROOT_FLAGS:
                    return True
    return False


def _called_imported_target(call: ast.Call, imports: _ImportMap) -> tuple[str | None, str]:
    func = call.func
    if isinstance(func, ast.Name) and func.id in imports.symbols:
        return imports.symbols[func.id]
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        mod = imports.modules.get(func.value.id)
        if mod is None and func.value.id in imports.symbols:
            parent_mod, attr = imports.symbols[func.value.id]
            mod = f"{parent_mod}.{attr}"
        if mod is not None:
            return mod, func.attr
    return None, ""


def _checker_call_scans_tree(call: ast.Call, scope: _ScopeState, ctx: _ScanContext) -> bool:
    mod_name, func_name = _called_imported_target(call, ctx.imports)
    if mod_name is None or not _module_is_tree_checker(mod_name, ctx):
        return False
    if func_name not in CHECKER_ENTRY_NAMES and not func_name.startswith(CHECKER_PREFIXES):
        return False
    all_args = [*call.args, *(kw.value for kw in call.keywords)]
    if any(_expr_references_tracked(arg, scope, ctx) for arg in all_args):
        return True
    if _cli_args_override_root(all_args, scope.temp_names):
        return False
    if not all_args:
        return True
    return func_name == "main" and len(call.args) == 1 and isinstance(call.args[0], ast.List | ast.Tuple)


def _git_ls_files_targets_tree(call: ast.Call, scope: _ScopeState, ctx: _ScanContext) -> bool:
    cwd_arg = next((kw.value for kw in call.keywords if kw.arg == "cwd"), None)
    if cwd_arg is not None:
        return _expr_references_tracked(cwd_arg, scope, ctx)
    if any(_is_temp_expr(arg, scope.temp_names) for arg in call.args):
        return False
    return any(_expr_references_tracked(arg, scope, ctx) for arg in call.args)


def _call_scans_tracked_tree(call: ast.Call, scope: _ScopeState, ctx: _ScanContext) -> bool:
    func = call.func
    if isinstance(func, ast.Attribute) and func.attr in SCAN_METHODS:
        return _expr_references_tracked(func.value, scope, ctx)
    if (
        isinstance(func, ast.Attribute)
        and func.attr in OS_SCAN_FUNCS
        and call.args
        and isinstance(func.value, ast.Name)
        and ctx.imports.modules.get(func.value.id) == "os"
    ):
        return _expr_references_tracked(call.args[0], scope, ctx)
    if isinstance(func, ast.Name) and func.id in ctx.imports.os_scan_aliases and call.args:
        return _expr_references_tracked(call.args[0], scope, ctx)
    if _call_is_git_ls_files(call):
        return _git_ls_files_targets_tree(call, scope, ctx)
    return _checker_call_scans_tree(call, scope, ctx)


def _record_binding(target: str, value: ast.expr, scope: _ScopeState, ctx: _ScanContext) -> None:
    if _is_temp_expr(value, scope.temp_names):
        scope.temp_names.add(target)
    elif _expr_references_tracked(value, scope, ctx):
        scope.tracked.add(target)


def _propagate_scope_names(body: list[ast.stmt], scope: _ScopeState, ctx: _ScanContext) -> None:
    for node in ast.walk(ast.Module(body=body, type_ignores=[])):
        if isinstance(node, ast.Assign | ast.AnnAssign):
            target, value = _assignment_target_and_value(node)
            if target is not None and value is not None:
                _record_binding(target, value, scope, ctx)
        elif isinstance(node, ast.For) and isinstance(node.target, ast.Name):
            _record_binding(node.target.id, node.iter, scope, ctx)
        elif isinstance(node, ast.With):
            for item in node.items:
                if isinstance(item.optional_vars, ast.Name) and _is_temp_expr(item.context_expr, scope.temp_names):
                    scope.temp_names.add(item.optional_vars.id)


def _seed_function_tracked_params(
    func: ast.FunctionDef | ast.AsyncFunctionDef, module_scope: _ScopeState, ctx: _ScanContext
) -> set[str]:
    seeded: set[str] = set()
    pos_args = func.args.args
    offset = len(pos_args) - len(func.args.defaults)
    for idx, default in enumerate(func.args.defaults):
        if _expr_references_tracked(default, module_scope, ctx):
            seeded.add(pos_args[offset + idx].arg)
    for kw_arg, kw_default in zip(func.args.kwonlyargs, func.args.kw_defaults, strict=True):
        if kw_default is not None and _expr_references_tracked(kw_default, module_scope, ctx):
            seeded.add(kw_arg.arg)
    return seeded


def _propagate_single_call(
    call: ast.Call,
    caller_scope: _ScopeState,
    callee: ast.FunctionDef | ast.AsyncFunctionDef,
    callee_scope: _ScopeState,
    ctx: _ScanContext,
) -> bool:
    changed = False
    param_names = [arg.arg for arg in callee.args.args]
    for idx, arg in enumerate(call.args):
        if (
            idx < len(param_names)
            and param_names[idx] not in callee_scope.tracked
            and _expr_references_tracked(arg, caller_scope, ctx)
        ):
            callee_scope.tracked.add(param_names[idx])
            changed = True
    for kw in call.keywords:
        if kw.arg and kw.arg not in callee_scope.tracked and _expr_references_tracked(kw.value, caller_scope, ctx):
            callee_scope.tracked.add(kw.arg)
            changed = True
    return changed


def _propagate_calls_to_local_functions(
    local_funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
    func_scopes: dict[str, _ScopeState],
    ctx: _ScanContext,
) -> bool:
    changed = False
    for name, fn in local_funcs.items():
        for node in ast.walk(fn):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            callee = local_funcs.get(node.func.id)
            if callee is not None:
                changed |= _propagate_single_call(node, func_scopes[name], callee, func_scopes[callee.name], ctx)
    return changed


def _module_tracked_names(ctx: _ScanContext) -> set[str]:
    tracked = {name for name, path in ctx.env.items() if _is_tree_path(path, ctx.repo_root)}
    for local, (mod, sym) in ctx.imports.symbols.items():
        resolved = _eval_imported_symbol(mod, sym, ctx)
        if resolved is not None and _is_tree_path(resolved, ctx.repo_root):
            tracked.add(local)
            ctx.env[local] = resolved
    return tracked


def _build_function_scopes(
    local_funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef], module_scope: _ScopeState, ctx: _ScanContext
) -> dict[str, _ScopeState]:
    scopes: dict[str, _ScopeState] = {}
    for name, fn in local_funcs.items():
        tracked = set(module_scope.tracked) | _seed_function_tracked_params(fn, module_scope, ctx)
        temps = {arg.arg for arg in fn.args.args if arg.arg in TEMP_ROOT_NAMES}
        scope = _ScopeState(tracked, temps)
        _propagate_scope_names(fn.body, scope, ctx)
        scopes[name] = scope
    for _ in range(4):
        if not _propagate_calls_to_local_functions(local_funcs, scopes, ctx):
            break
        for name, fn in local_funcs.items():
            _propagate_scope_names(fn.body, scopes[name], ctx)
    return scopes


def _tree_scans_whole_tree(tree: ast.Module, ctx: _ScanContext) -> bool:
    _populate_module_env(tree, ctx)
    module_scope = _ScopeState(_module_tracked_names(ctx), set())
    local_funcs = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)}
    func_scopes = _build_function_scopes(local_funcs, module_scope, ctx)
    for name, fn in local_funcs.items():
        if any(
            isinstance(node, ast.Call) and _call_scans_tracked_tree(node, func_scopes[name], ctx)
            for node in ast.walk(fn)
        ):
            return True
    top_level = [stmt for stmt in tree.body if not isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef)]
    return any(
        isinstance(node, ast.Call) and _call_scans_tracked_tree(node, module_scope, ctx)
        for stmt in top_level
        for node in ast.walk(stmt)
    )


def file_scans_whole_tree(file_path: Path, repo_root: Path = REPO_ROOT) -> bool:
    resolved_file = file_path.resolve()
    resolved_root = repo_root.resolve()
    try:
        tree = ast.parse(resolved_file.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return False
    ctx = _ScanContext(resolved_file, resolved_root, _collect_imports(tree))
    return _tree_scans_whole_tree(tree, ctx)


def _marker_names_in_expr(node: ast.expr) -> set[str]:
    return {
        child.attr
        for child in ast.walk(node)
        if isinstance(child, ast.Attribute) and isinstance(child.value, ast.Attribute) and child.value.attr == "mark"
    }


def _tree_has_excluded_pytestmark(tree: ast.Module) -> str | None:
    for stmt in tree.body:
        target, value = _assignment_target_and_value(stmt)
        if target == "pytestmark" and value is not None:
            markers = _marker_names_in_expr(value) & EXCLUDED_MARKERS
            if markers:
                return f"module-level pytestmark excludes unit selection ({', '.join(sorted(markers))})"
    return None


def _unit_selection_violation(file_path: Path, repo_root: Path) -> str | None:
    rel = file_path.relative_to(repo_root).as_posix()
    parts_lower = {part.lower() for part in PurePosixPath(rel).parts[:-1]}
    if parts_lower & END_TO_END_DIRS:
        return f"{rel}: resides in an end-to-end directory"
    try:
        tree = ast.parse(file_path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return f"{rel}: could not parse Python source"
    reason = _tree_has_excluded_pytestmark(tree)
    return f"{rel}: {reason}" if reason is not None else None


def discover_whole_tree_tests(tests_root: Path, repo_root: Path) -> list[str]:
    resolved_root = repo_root.resolve()
    resolved_tests = tests_root.resolve()
    module_cache: dict[str, dict[str, Path]] = {}
    checker_cache: dict[str, bool] = {}
    discovered: list[str] = []
    for path in sorted(resolved_tests.rglob("test_*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(resolved_root).as_posix()
        if {part.lower() for part in PurePosixPath(rel).parts[:-1]} & END_TO_END_DIRS:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        if _tree_has_excluded_pytestmark(tree) is not None:
            continue
        ctx = _ScanContext(path, resolved_root, _collect_imports(tree), {}, module_cache, checker_cache)
        if _tree_scans_whole_tree(tree, ctx):
            discovered.append(rel)
    return discovered


def _registry_entries(registry_path: Path) -> list[str]:
    payload = json.loads(registry_path.read_text(encoding="utf-8"))
    assert isinstance(payload, dict) and isinstance(payload.get("tests"), list)
    entries = payload["tests"]
    assert all(isinstance(item, str) for item in entries)
    return entries


def _registry_violations(entries: list[str], tests_root: Path, repo_root: Path) -> list[str]:
    violations: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        if entry in seen:
            violations.append(f"duplicate entry: {entry}")
        seen.add(entry)
        if not (repo_root / entry).is_file():
            violations.append(f"missing file: {entry}")
    discovered = discover_whole_tree_tests(tests_root, repo_root)
    violations.extend(f"unlisted whole-tree scanning test: {path}" for path in sorted(set(discovered) - seen))
    return violations


def _timing_violations(entries: list[str], timings: dict[str, float]) -> list[str]:
    violations: list[str] = []
    seconds_by_file = {entry: float(timings.get(entry, MISSING_TIMING_SECONDS)) for entry in entries}
    four_core_total = sum(seconds_by_file.values()) / WORKER_COUNT
    if four_core_total > MAX_FOUR_CORE_SECONDS:
        violations.append(f"4-core total {four_core_total:.2f}s exceeds {MAX_FOUR_CORE_SECONDS:.1f}s budget")
    for entry, seconds in seconds_by_file.items():
        if seconds > MAX_FOUR_CORE_SECONDS:
            violations.append(f"{entry} takes {seconds:.2f}s, exceeding {MAX_FOUR_CORE_SECONDS:.1f}s single-file limit")
    return violations


def test_whole_tree_tests_registry_is_complete_and_valid() -> None:
    entries = _registry_entries(REGISTRY_PATH)
    violations = _registry_violations(entries, TESTS_ROOT, REPO_ROOT)
    assert violations == [], "\n".join([*violations, HIDDEN_HELPER_NOTE])


def test_whole_tree_tests_registry_includes_required_checks() -> None:
    entries = set(_registry_entries(REGISTRY_PATH))
    missing = [path for path in REQUIRED_WHOLE_TREE_TESTS if path not in entries]
    assert missing == [], f"Missing required whole-tree tests: {missing}"


def test_whole_tree_tests_stay_within_unit_selection() -> None:
    entries = _registry_entries(REGISTRY_PATH)
    violations = [
        violation
        for entry in entries
        if (violation := _unit_selection_violation(REPO_ROOT / entry, REPO_ROOT)) is not None
    ]
    assert violations == [], "\n".join(violations)


def test_whole_tree_tests_stay_within_four_core_timing_budget() -> None:
    entries = _registry_entries(REGISTRY_PATH)
    timings = json.loads(TIMINGS_PATH.read_text(encoding="utf-8"))
    violations = _timing_violations(entries, timings)
    assert violations == [], "\n".join(violations)


def test_detector_flags_unlisted_tree_scan_and_ignores_tmp_path(tmp_path: Path) -> None:
    src_dir = tmp_path / "apps" / "sandbox-executor" / "src" / "sandbox_executor"
    tests_dir = tmp_path / "apps" / "sandbox-executor" / "tests"
    src_dir.mkdir(parents=True)
    tests_dir.mkdir(parents=True)
    (tests_dir / "test_unlisted_scan.py").write_text(
        "from pathlib import Path\n"
        "SRC = Path(__file__).resolve().parents[1] / 'src'\n"
        "def test_scan():\n"
        "    assert list(SRC.rglob('*.py')) == []\n",
        encoding="utf-8",
    )
    (tests_dir / "test_tmp_walk.py").write_text(
        "def test_tmp(tmp_path):\n    assert list(tmp_path.rglob('*.py')) == []\n",
        encoding="utf-8",
    )
    violations = _registry_violations([], tests_dir, tmp_path)
    assert violations == ["unlisted whole-tree scanning test: apps/sandbox-executor/tests/test_unlisted_scan.py"]


def test_registry_rejects_missing_file_and_duplicate_entries(tmp_path: Path) -> None:
    tests_dir = tmp_path / "apps" / "sandbox-executor" / "tests"
    tests_dir.mkdir(parents=True)
    existing = tests_dir / "test_existing.py"
    existing.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    rel = "apps/sandbox-executor/tests/test_existing.py"
    missing = "apps/sandbox-executor/tests/test_does_not_exist.py"

    violations = _registry_violations([rel, rel, missing], tests_dir, tmp_path)

    assert f"duplicate entry: {rel}" in violations
    assert f"missing file: {missing}" in violations


def test_timing_check_rejects_over_budget_sum_and_single_file() -> None:
    entries = [f"apps/sandbox-executor/tests/test_{i}.py" for i in range(4)]
    over_sum = _timing_violations(entries, dict.fromkeys(entries, 91.0))
    assert any("4-core total" in msg for msg in over_sum)

    slow_file = "apps/sandbox-executor/tests/test_slow.py"
    over_single = _timing_violations([slow_file], {slow_file: 95.0})
    assert any("single-file limit" in msg for msg in over_single)

    assert _timing_violations(["apps/sandbox-executor/tests/test_new.py"], {}) == []


@pytest.mark.parametrize(
    ("rel_path", "source"),
    [
        (
            "apps/sandbox-executor/tests/test_integ.py",
            "import pytest\npytestmark = pytest.mark.integration_test\ndef test_a():\n    pass\n",
        ),
        (
            "apps/sandbox-executor/tests/test_stress.py",
            "import pytest\npytestmark = [pytest.mark.stress]\ndef test_a():\n    pass\n",
        ),
        (
            "apps/sandbox-executor/tests/e2e/test_flow.py",
            "def test_a():\n    pass\n",
        ),
    ],
)
def test_unit_selection_check_rejects_non_unit_files(tmp_path: Path, rel_path: str, source: str) -> None:
    target = tmp_path / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")

    assert _unit_selection_violation(target, tmp_path) is not None
