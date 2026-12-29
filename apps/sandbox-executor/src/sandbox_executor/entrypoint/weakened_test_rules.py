from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field

STRUCTURE_RULE = "test removed, renamed, moved or defined again"
CHECK_RULE = "check removed or changed"
CASE_RULE = "test case or decorator changed"
STOP_RULE = "skip or early end added"
COLLECTION_RULE = "collection setting changed"
CONSTANT_RULE = "constant read by a check changed"

_CHECK_CALLS = frozenset({"raises", "warns", "deprecated_call", "fail"})
_STOP_NAMES = frozenset(
    {
        "skip",
        "skipif",
        "skipIf",
        "skipUnless",
        "skipTest",
        "SkipTest",
        "Skipped",
        "xfail",
        "expectedFailure",
        "importorskip",
        "exit",
        "_exit",
    }
)
_COLLECTION_NAMES = frozenset({"pytestmark", "__test__", "collect_ignore", "collect_ignore_glob"})
_COLLECTION_METHODS = frozenset({"__init__", "__new__"})
_FREE_DECORATORS = frozenset({"pytest.mark.usefixtures", "mark.usefixtures"})
_STOP_STATEMENTS = (ast.Return, ast.Yield, ast.YieldFrom, ast.Break, ast.Continue)
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_DEFINITIONS = (*_FUNCTIONS, ast.ClassDef)
_IMPORTS = (ast.Import, ast.ImportFrom)
_ASSIGNMENTS = (ast.Assign, ast.AnnAssign, ast.AugAssign)

_DECIDING_FIELDS: dict[type[ast.AST], tuple[str, ...]] = {
    ast.If: ("test",),
    ast.IfExp: ("test",),
    ast.While: ("test",),
    ast.For: ("target", "iter"),
    ast.AsyncFor: ("target", "iter"),
    ast.Match: ("subject",),
    ast.match_case: ("pattern", "guard"),
    ast.ExceptHandler: ("type",),
    ast.Lambda: (),
    ast.BoolOp: (),
}

Definition = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


@dataclass(frozen=True)
class Weakening:
    test: str
    rule: str
    detail: str


@dataclass
class _Facts:
    kept: Counter[Weakening] = field(default_factory=Counter)
    capped: Counter[Weakening] = field(default_factory=Counter)

    def freeze(self, fact: Weakening) -> None:
        self.kept[fact] += 1
        self.capped[fact] += 1


def _last_name(node: ast.AST) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def _is_check(node: ast.AST) -> bool:
    if isinstance(node, ast.Assert):
        return True
    if not isinstance(node, ast.Call):
        return False
    called = _last_name(node.func)
    return called in _CHECK_CALLS or called.lstrip("_").startswith("assert")


def _is_test_definition(node: ast.AST) -> bool:
    if isinstance(node, _FUNCTIONS):
        return node.name.startswith("test")
    if not isinstance(node, ast.ClassDef):
        return False
    methods = [child for child in node.body if isinstance(child, _FUNCTIONS)]
    return node.name.startswith("Test") or any(_is_test_definition(method) for method in methods)


def _callee(node: ast.AST) -> str:
    called = node.func if isinstance(node, ast.Call) else node
    return ast.unparse(called)


def _heading(node: ast.AST) -> str:
    if isinstance(node, ast.With | ast.AsyncWith):
        return f"with {', '.join(_callee(item.context_expr) for item in node.items)}"
    if isinstance(node, ast.Try | ast.TryStar):
        return f"try except {', '.join(ast.unparse(handler.type) if handler.type else '' for handler in node.handlers)}"
    if type(node) not in _DECIDING_FIELDS:
        return ""
    deciding = [getattr(node, name) for name in _DECIDING_FIELDS[type(node)]]
    return " ".join([type(node).__name__, *(ast.unparse(part) for part in deciding if part is not None)])


def _signature(node: Definition) -> str:
    bases = [*node.bases, *node.keywords] if isinstance(node, ast.ClassDef) else []
    return " ".join([type(node).__name__, *(ast.unparse(base) for base in bases)])


def _child_groups(node: ast.AST) -> Iterator[tuple[str, list[ast.AST]]]:
    for name, value in ast.iter_fields(node):
        if isinstance(value, ast.AST):
            yield name, [value]
        elif isinstance(value, list):
            yield name, [child for child in value if isinstance(child, ast.AST)]


def _sets_collection(node: ast.AST) -> bool:
    if not isinstance(node, _ASSIGNMENTS):
        return False
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    return any(_last_name(target) in _COLLECTION_NAMES for target in targets)


def _keeps_cases(decorator: ast.expr) -> bool:
    return _callee(decorator) not in _FREE_DECORATORS


def _fixture_cases(decorator: ast.expr) -> Iterator[str]:
    if not isinstance(decorator, ast.Call) or _last_name(decorator.func) != "fixture":
        return
    for keyword in decorator.keywords:
        if keyword.arg == "params" and isinstance(keyword.value, ast.List | ast.Tuple):
            yield f"fixture with {len(keyword.value.elts)} params"
        elif keyword.arg in ("params", "ids"):
            yield f"fixture {keyword.arg}={ast.unparse(keyword.value)}"


class _FactReader:
    def __init__(self, checking_helpers: frozenset[str]) -> None:
        self.facts = _Facts()
        self.checking_helpers = checking_helpers

    def read(self, node: ast.AST, scope: tuple[str, ...], flow: tuple[str, ...]) -> None:
        test = ".".join(scope) or "module"
        if isinstance(node, _DEFINITIONS):
            self._read_definition(node, scope, flow)
            scope, flow = (*scope, node.name), ()
        if _sets_collection(node):
            self.facts.freeze(Weakening(test, COLLECTION_RULE, ast.unparse(node)))
        self._read_check(node, test, flow)
        self._read_stop(node, test, scope)
        heading = _heading(node)
        for branch, children in _child_groups(node):
            inner = (*flow, f"{heading} {branch}") if heading else flow
            for child in children:
                self.read(child, scope, inner)

    def _read_definition(self, node: Definition, scope: tuple[str, ...], flow: tuple[str, ...]) -> None:
        test = ".".join((*scope, node.name))
        if _is_test_definition(node):
            self.facts.kept[Weakening(test, STRUCTURE_RULE, " ".join([_signature(node), *flow]))] += 1
            cases = [ast.unparse(decorator) for decorator in node.decorator_list if _keeps_cases(decorator)]
            for case in cases:
                self.facts.freeze(Weakening(test, CASE_RULE, f"@{case}"))
        for decorator in node.decorator_list:
            for params in _fixture_cases(decorator):
                self.facts.kept[Weakening(test, CASE_RULE, params)] += 1
        if node.name in _COLLECTION_METHODS and scope and scope[-1].startswith("Test"):
            self.facts.capped[Weakening(test, COLLECTION_RULE, node.name)] += 1
        if node.name.startswith("pytest_"):
            self.facts.freeze(Weakening(test, COLLECTION_RULE, ast.unparse(node)))

    def _read_check(self, node: ast.AST, test: str, flow: tuple[str, ...]) -> None:
        if _is_check(node):
            check = ast.unparse(node)
        elif isinstance(node, ast.Call) and _last_name(node.func) in self.checking_helpers:
            check = f"{_last_name(node.func)}(...)"
        else:
            return
        self.facts.kept[Weakening(test, CHECK_RULE, " in ".join([check, *reversed(flow)]))] += 1

    def _read_stop(self, node: ast.AST, test: str, scope: tuple[str, ...]) -> None:
        names = [alias.name for alias in node.names] if isinstance(node, _IMPORTS) else [_last_name(node)]
        for name in names:
            if name in _STOP_NAMES:
                self.facts.capped[Weakening(test, STOP_RULE, name)] += 1
        holds_checks = bool(scope) and (scope[-1].startswith("test") or scope[-1] in self.checking_helpers)
        if holds_checks and isinstance(node, _STOP_STATEMENTS):
            self.facts.capped[Weakening(test, STOP_RULE, type(node).__name__.lower())] += 1


def _checking_helpers(tree: ast.Module) -> frozenset[str]:
    functions = [node for node in ast.walk(tree) if isinstance(node, _FUNCTIONS) and not _is_test_definition(node)]
    return frozenset(node.name for node in functions if any(_is_check(inner) for inner in ast.walk(node)))


def _scope_statements(body: Iterable[ast.AST]) -> Iterator[ast.stmt]:
    for node in body:
        if isinstance(node, ast.stmt):
            yield node
        if not isinstance(node, (*_DEFINITIONS, ast.Lambda)):
            yield from _scope_statements(ast.iter_child_nodes(node))


def _names_in(nodes: Iterable[ast.AST]) -> set[str]:
    return {inner.id for node in nodes for inner in ast.walk(node) if isinstance(inner, ast.Name)}


def _stored_names(nodes: Iterable[ast.AST]) -> set[str]:
    return {
        inner.id
        for node in nodes
        for inner in ast.walk(node)
        if isinstance(inner, ast.Name) and not isinstance(inner.ctx, ast.Load)
    }


def _changed_names(statement: ast.stmt) -> set[str]:
    if isinstance(statement, _DEFINITIONS):
        return {statement.name}
    if isinstance(statement, _IMPORTS):
        return {(alias.asname or alias.name).split(".")[0] for alias in statement.names}
    if isinstance(statement, ast.Assign | ast.Delete):
        return _names_in(statement.targets)
    if isinstance(statement, ast.AugAssign | ast.AnnAssign):
        return _names_in([statement.target])
    if isinstance(statement, ast.Expr):
        return _names_in([statement])
    return _stored_names(child for child in ast.iter_child_nodes(statement) if not isinstance(child, ast.stmt))


def _statements_by_name(body: Sequence[ast.stmt]) -> dict[str, list[ast.stmt]]:
    by_name: dict[str, list[ast.stmt]] = {}
    for statement in _scope_statements(body):
        for name in _changed_names(statement):
            by_name.setdefault(name, []).append(statement)
    return by_name


def _enclosing_conditions(node: ast.AST) -> Iterator[ast.AST]:
    parts = [getattr(node, name) for name in _DECIDING_FIELDS.get(type(node), ())]
    if parts and any(_is_check(inner) for inner in ast.walk(node)):
        yield from (part for part in parts if part is not None)


def _nodes_that_decide(tree: ast.Module) -> Iterator[ast.AST]:
    for node in ast.walk(tree):
        yield from _enclosing_conditions(node)
        if _is_check(node) or _sets_collection(node):
            yield node
        elif isinstance(node, _DEFINITIONS) and _is_test_definition(node):
            yield from (decorator for decorator in node.decorator_list if _keeps_cases(decorator))


def _constants_read_by_checks(tree: ast.Module, by_name: dict[str, list[ast.stmt]]) -> set[str]:
    waiting = _names_in(_nodes_that_decide(tree)) - _COLLECTION_NAMES
    constants: set[str] = set()
    while waiting:
        name = waiting.pop()
        statements = by_name.get(name, [])
        if not statements or any(isinstance(statement, (*_DEFINITIONS, *_IMPORTS)) for statement in statements):
            continue
        constants.add(name)
        waiting |= _names_in(statements) - constants
    return constants


def _statement_facts(by_name: dict[str, list[ast.stmt]], names: Iterable[str]) -> Counter[Weakening]:
    facts: Counter[Weakening] = Counter()
    for name in names:
        for statement in by_name.get(name, []):
            facts[Weakening("module", CONSTANT_RULE, f"{name}: {ast.unparse(statement)}")] += 1
    return facts


def _test_scopes(tree: ast.Module) -> Iterator[tuple[str, Sequence[ast.stmt]]]:
    yield "", tree.body
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and _is_test_definition(node):
            yield f"{node.name}.", node.body


def _definition_counts(tree: ast.Module) -> Counter[str]:
    counts: Counter[str] = Counter()
    for prefix, body in _test_scopes(tree):
        for name, statements in _statements_by_name(body).items():
            if name.startswith(("test", "Test")) or any(_is_test_definition(node) for node in statements):
                counts[f"{prefix}{name}"] += len(statements)
    return counts


def _defined_again(on_main: ast.Module, repaired: ast.Module) -> list[Weakening]:
    before, after = _definition_counts(on_main), _definition_counts(repaired)
    return [Weakening(name, STRUCTURE_RULE, "") for name, count in before.items() if after[name] > count]


def _facts_of(tree: ast.Module, checking_helpers: frozenset[str]) -> _Facts:
    reader = _FactReader(checking_helpers)
    reader.read(tree, (), ())
    return reader.facts


def weakenings(on_main: ast.Module, repaired: ast.Module) -> list[Weakening]:
    helpers = _checking_helpers(on_main)
    before, after = _facts_of(on_main, helpers), _facts_of(repaired, helpers)
    names_before, names_after = _statements_by_name(on_main.body), _statements_by_name(repaired.body)
    constants = _constants_read_by_checks(on_main, names_before)
    values_before = _statement_facts(names_before, constants)
    values_after = _statement_facts(names_after, constants)
    found = [
        *(before.kept - after.kept),
        *(after.capped - before.capped),
        *_defined_again(on_main, repaired),
        *(values_before - values_after),
        *(values_after - values_before),
    ]
    return list(dict.fromkeys(found))
