from __future__ import annotations

import ast
import os
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence

from sandbox_executor.entrypoint.base_snapshot import _merge_base
from sandbox_executor.entrypoint.contradicting_test_proof import (
    UncheckableTestError,
    is_check,
    last_name,
    names_in,
    parsed_test,
    repaired_source,
    source_on_main,
)
from sandbox_executor.entrypoint.weakened_test_rules import (
    COLLECTION_NAMES,
    CONSTANT_RULE,
    DEFINITIONS,
    FUNCTIONS,
    IMPORTS,
    STRUCTURE_RULE,
    Mode,
    Read,
    Weakening,
    facts_of,
    is_test_definition,
    sized,
)
from sandbox_executor.env_resolve import env_value
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.out_of_touch_set_evidence import CONTRADICTING_TEST_REASON
from sandbox_executor.plan_paths import is_row_of_plan, plan_branch_of

_VIOLATION = "weakened_test_violation"
_MAX_NAMED_WEAKENINGS = 5
_MAX_DETAIL_CHARS = 160
_PATCH_CALLS = frozenset({"setattr", "patch", "object"})
_RESIZE_METHODS = frozenset({"append", "clear", "extend", "insert", "pop", "remove"})
_RETURNED = "return"
_OWN_CLASS = ("self", "cls", "type(self)", "self.__class__")
_COMPUTED = (ast.Call, ast.Await, ast.Attribute, ast.Subscript, ast.Compare, ast.comprehension)

Scope = tuple[str, ...]


def _scope_statements(body: Iterable[ast.AST]) -> Iterator[ast.stmt]:
    for node in body:
        if isinstance(node, ast.stmt):
            yield node
        if not isinstance(node, (*DEFINITIONS, ast.Lambda)):
            yield from _scope_statements(ast.iter_child_nodes(node))


def _head_parts(statement: ast.stmt) -> list[ast.AST]:
    heads = (child for child in ast.iter_child_nodes(statement) if not isinstance(child, ast.stmt))
    return [part for head in heads for part in ast.walk(head)]


def _changed_names(statement: ast.stmt) -> set[str]:
    if isinstance(statement, DEFINITIONS):
        return {statement.name}
    if isinstance(statement, IMPORTS):
        return {(alias.asname or alias.name).split(".")[0] for alias in statement.names}
    if isinstance(statement, ast.Assign | ast.Delete):
        return names_in(statement.targets)
    if isinstance(statement, ast.AugAssign | ast.AnnAssign):
        return names_in([statement.target])
    if isinstance(statement, ast.Expr):
        return names_in([statement])
    inner = [part for part in _head_parts(statement) if isinstance(part, ast.Name)]
    return {part.id for part in inner if not isinstance(part.ctx, ast.Load)}


def _statements_by_name(body: Sequence[ast.stmt]) -> dict[str, list[ast.stmt]]:
    by_name: dict[str, list[ast.stmt]] = {}
    for statement in _scope_statements(body):
        for name in _changed_names(statement):
            by_name.setdefault(name, []).append(statement)
    return by_name


def _resized_by_a_method(statement: ast.stmt) -> list[ast.AST]:
    if not isinstance(statement, ast.Expr | ast.For | ast.AsyncFor):
        return []
    calls = [part.value for part in ast.walk(statement) if isinstance(part, ast.Expr)]
    methods = [call.func for call in calls if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)]
    return [method.value for method in methods if method.attr in _RESIZE_METHODS]


def _names_set_in_a_function(statement: ast.stmt) -> set[str]:
    if isinstance(statement, (*DEFINITIONS, *IMPORTS)):
        return _changed_names(statement)
    changed = [part for part in _head_parts(statement) if not isinstance(getattr(part, "ctx", ast.Load()), ast.Load)]
    items = [part for part in changed if isinstance(part, ast.Subscript)]
    resized = [part.value for part in items if isinstance(part.ctx, ast.Del) or isinstance(part.slice, ast.Slice)]
    names = {ast.unparse(part) for part in (*changed, *resized, *_resized_by_a_method(statement))}
    yields = any(isinstance(part, ast.Yield | ast.YieldFrom) for part in ast.walk(statement))
    return names | ({_RETURNED} if yields or isinstance(statement, ast.Return) else set())


class _Scopes:
    def __init__(self, tree: ast.Module, functions: frozenset[str]) -> None:
        self.functions = functions
        self.definitions: dict[Scope, ast.AST] = {}
        self.function_scopes: set[Scope] = set()
        self.names: dict[Scope, dict[str, list[ast.stmt]]] = {}
        self._index(tree.body, ())

    def _index(self, body: Sequence[ast.stmt], scope: Scope) -> None:
        names = self.names.setdefault(scope, {})
        names_of = _names_set_in_a_function if scope in self.function_scopes else _changed_names
        for statement in _scope_statements(body):
            for name in names_of(statement):
                names.setdefault(name, []).append(statement)
            if isinstance(statement, DEFINITIONS):
                inner = (*scope, statement.name)
                self.definitions[inner] = statement
                if isinstance(statement, FUNCTIONS):
                    self.function_scopes.add(inner)
                self._index(statement.body, inner)

    def _binds(self, scope: Scope, name: str) -> bool:
        definition = self.definitions.get(scope)
        arguments = ast.walk(definition.args) if isinstance(definition, FUNCTIONS) else ()
        if any(isinstance(part, ast.arg) and part.arg == name for part in arguments):
            return True
        return any(not isinstance(part, ast.Expr | ast.Delete) for part in self.names.get(scope, {}).get(name, []))

    def _statements(self, owner: Scope, name: str) -> list[tuple[Scope, ast.stmt]]:
        own = [(owner, statement) for statement in self.names.get(owner, {}).get(name, [])]
        if not isinstance(self.definitions.get(owner), ast.ClassDef):
            return own
        readers = [scope for scope in self.names if scope != owner and scope[: len(owner)] in ((), owner)]
        spelled = [f"{holder}.{name}" for holder in (*_OWN_CLASS, owner[-1])]
        return own + [(scope, node) for scope in readers for key in spelled for node in self.names[scope].get(key, [])]

    def _classes_from(self, name: str, scope: Scope) -> Iterator[Scope]:
        while scope in self.function_scopes:
            scope = scope[:-1]
        waiting = [scope if name in _OWN_CLASS else (name,)]
        seen: set[Scope] = set()
        while waiting:
            owner = waiting.pop(0)
            definition = self.definitions.get(owner)
            if isinstance(definition, ast.ClassDef) and owner not in seen:
                yield owner
                seen.add(owner)
                waiting += [(ast.unparse(base),) for base in definition.bases]

    def owners(self, read: Read) -> Iterator[Read]:
        holder, _, name = read.name.rpartition(".")
        enclosing = (read.scope[:end] for end in range(len(read.scope), -1, -1))
        visible = (scope for scope in enclosing if scope in (read.scope, ()) or scope in self.function_scopes)
        for owner in self._classes_from(holder, read.scope) if holder else visible:
            yield Read(owner, name, read.mode)
            if self._binds(owner, name.removesuffix("()")):
                return

    def values(self, read: Read) -> Iterator[tuple[str, Scope, list[ast.AST]]]:
        name = read.name.removesuffix("()")
        statements = self._statements(read.scope, name)
        defined = any(isinstance(statement, (*DEFINITIONS, *IMPORTS)) for _, statement in statements)
        if name != read.name:
            functions = [node for _, node in statements if isinstance(node, FUNCTIONS)]
            for function in functions if read.mode in (Mode.CASES, Mode.LOOP) else ():
                inner = (*read.scope, name)
                if read.mode == Mode.CASES:
                    yield ast.unparse(function), inner, [function]
                else:
                    yield from self.values(Read(inner, _RETURNED, Mode.LOOP))
            return
        for scope, statement in statements if not defined else ():
            if scope not in self.function_scopes:
                yield ast.unparse(statement), scope, [statement]
            elif read.mode == Mode.LOOP:
                [size] = sized([_source_of(statement)], self.functions)
                yield ast.unparse(size), scope, [size]
            elif read.mode == Mode.EXPECTED or (scope != read.scope and self.names[read.scope].get(name)):
                expected, nodes = _expected(statement)
                yield expected, scope, nodes


def _source_of(statement: ast.stmt) -> ast.AST:
    if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
        return statement.value.func
    if isinstance(statement, ast.For | ast.AsyncFor):
        return statement.iter
    return getattr(statement, "value", None) or ast.Constant(type(statement).__name__)


def _expected(statement: ast.stmt) -> tuple[str, list[ast.AST]]:
    value = getattr(statement, "value", None)
    literal = value is not None and not any(isinstance(part, _COMPUTED) for part in ast.walk(value))
    return (ast.unparse(statement), [statement]) if literal else ("a computed value", [])


def _values_read(scopes: _Scopes, reads: set[Read]) -> set[Read]:
    waiting = {read for read in reads if read.name not in COLLECTION_NAMES}
    found: set[Read] = set()
    while waiting:
        for owner in set(scopes.owners(waiting.pop())) - found:
            values = list(scopes.values(owner))
            if values or owner.scope in scopes.function_scopes:
                found.add(owner)
            waiting |= {Read(scope, name, owner.mode) for _, scope, nodes in values for name in names_in(nodes)}
    return found


def _value_facts(scopes: _Scopes, reads: Iterable[Read]) -> Counter[Weakening]:
    named = ((".".join(read.scope) or "module", read.name, text) for read in reads for text, *_ in scopes.values(read))
    return Counter(Weakening(scope, CONSTANT_RULE, f"{name}: {text}") for scope, name, text in named)


def _test_scopes(tree: ast.Module) -> Iterator[tuple[str, Sequence[ast.stmt]]]:
    yield "", tree.body
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and is_test_definition(node):
            yield f"{node.name}.", node.body


def _definition_counts(tree: ast.Module) -> Counter[str]:
    counts: Counter[str] = Counter()
    for prefix, body in _test_scopes(tree):
        for name, statements in _statements_by_name(body).items():
            if name.startswith(("test", "Test")) or any(is_test_definition(node) for node in statements):
                counts[f"{prefix}{name}"] += len(statements)
    return counts


# why: imported helpers are not covered: set-up helpers assert too, so freezing their calls would refuse set-up repairs.
def checking_helpers(tree: ast.Module) -> frozenset[str]:
    helpers: set[str] = set()
    called_in: dict[str, set[str]] = {}
    for function in ast.walk(tree):
        if not isinstance(function, FUNCTIONS) or is_test_definition(function):
            continue
        inner = list(ast.walk(function))
        called_in.setdefault(function.name, set()).update(
            last_name(node.func) for node in inner if isinstance(node, ast.Call)
        )
        if any(is_check(node) for node in inner):
            helpers.add(function.name)
    while callers := {name for name, called in called_in.items() if name not in helpers and called & helpers}:
        helpers |= callers
    return frozenset(helpers)


def _bound_names(node: ast.AST) -> set[str]:
    if isinstance(node, DEFINITIONS):
        return {node.name}
    if isinstance(node, ast.alias):
        return {(node.asname or node.name).split(".")[0]}
    if isinstance(node, ast.Call) and last_name(node.func) in _PATCH_CALLS:
        return {str(part.value).rpartition(".")[2] for part in node.args if isinstance(part, ast.Constant)}
    stored = isinstance(node, ast.Name | ast.Attribute) and not isinstance(node.ctx, ast.Load)
    return {last_name(node)} if stored else set()


def helper_bindings(tree: ast.Module, helpers: frozenset[str]) -> Counter[str]:
    counts: Counter[str] = Counter()
    for parent in ast.walk(tree):
        in_class = isinstance(parent, ast.ClassDef) and not is_test_definition(parent)
        for child in ast.iter_child_nodes(parent):
            prefix = f"{parent.name}." if in_class and isinstance(child, FUNCTIONS) else ""
            counts.update(f"{prefix}{name}" for name in _bound_names(child) & helpers)
    return counts


def _defined_again(on_main: ast.Module, repaired: ast.Module, helpers: frozenset[str]) -> list[Weakening]:
    before, after = _definition_counts(on_main), _definition_counts(repaired)
    tests = [name for name, count in before.items() if after[name] > count]
    bound_before, bound_after = helper_bindings(on_main, helpers), helper_bindings(repaired, helpers)
    # why: a class that only the repair adds may have a method with the name of a helper; it replaces nothing.
    replaced = [name for name in bound_after if name in bound_before or "." not in name]
    rebound = [name for name in replaced if bound_after[name] > bound_before[name]]
    return [Weakening(name, STRUCTURE_RULE, "") for name in (*tests, *rebound)]


def weakenings(on_main: ast.Module, repaired: ast.Module) -> list[Weakening]:
    helpers = checking_helpers(on_main)
    functions = frozenset(node.name for node in ast.walk(on_main) if isinstance(node, FUNCTIONS))
    before, after = (facts_of(tree, helpers, functions) for tree in (on_main, repaired))
    scopes = _Scopes(on_main, functions)
    reads = _values_read(scopes, before.reads)
    values_before, values_after = _value_facts(scopes, reads), _value_facts(_Scopes(repaired, functions), reads)
    found = [
        *(before.kept - after.kept),
        *(after.capped - before.capped),
        *_defined_again(on_main, repaired, helpers),
        *(values_before - values_after),
        *(values_after - values_before),
    ]
    return list(dict.fromkeys(found))


def widened_test_files(repo_dir: str, head_branch: str, commit: str = "HEAD") -> tuple[str, ...]:
    if not head_branch or not os.path.isdir(repo_dir):
        return ()
    plan_branch = plan_branch_of(head_branch)
    # why: rows are read at a commit, so an edit the agent makes to the plan rows in the worktree cannot hide a file.
    rows = read_merged_rows_at_ref(repo_dir, commit, "plans.jsonl")
    entries = [
        entry
        for row in rows
        if is_row_of_plan(row, plan_branch) and isinstance(row.get("scope_widening"), list)
        for entry in row["scope_widening"]
        if isinstance(entry, dict) and str(entry.get("reason") or "").endswith(CONTRADICTING_TEST_REASON)
    ]
    return tuple(dict.fromkeys(str(entry["path"]) for entry in entries if entry.get("path")))


def _named(weakening: Weakening) -> str:
    first_line = weakening.detail.partition("\n")[0][:_MAX_DETAIL_CHARS]
    return f"{weakening.test}: {weakening.rule}" + (f" ({first_line})" if first_line else "")


def _refusal_of_file(repo_dir: str, merge_base: str, path: str) -> str | None:
    try:
        on_main = source_on_main(repo_dir, merge_base, path)
        if on_main is None:
            return None
        found = weakenings(parsed_test(on_main), parsed_test(repaired_source(repo_dir, path)))
    except UncheckableTestError as exc:
        return f"{path}: {exc}"
    if not found:
        return None
    more = len(found) - _MAX_NAMED_WEAKENINGS
    named = "; ".join(_named(weakening) for weakening in found[:_MAX_NAMED_WEAKENINGS])
    return f"{path}: {named}" + (f"; and {more} more" if more > 0 else "")


def weakened_test_refusal(repo_dir: str, head_branch: str, commit: str) -> str | None:
    guarded = widened_test_files(repo_dir, head_branch, commit)
    if not guarded:
        return None
    merge_base = _merge_base(repo_dir, env_value("HOLON_TARGET_BRANCH") or "main")
    if merge_base is None:
        return f"{_VIOLATION}: no merge base with main to compare {', '.join(guarded)} with"
    refusals = [refusal for path in guarded if (refusal := _refusal_of_file(repo_dir, merge_base, path))]
    if not refusals:
        return None
    return f"{_VIOLATION}: resolver weakened {len(refusals)} test file(s) compared with main: {' | '.join(refusals)}"
