from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import NamedTuple

STRUCTURE_RULE = "test removed, renamed, moved or defined again"
CHECK_RULE = "check removed or changed"
CASE_RULE = "test case or decorator changed"
STOP_RULE = "skip or early end added or its condition changed"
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
COLLECTION_NAMES = frozenset({"pytestmark", "__test__", "collect_ignore", "collect_ignore_glob"})
_COLLECTION_METHODS = frozenset({"__init__", "__new__"})
_PATCH_CALLS = frozenset({"setattr", "patch", "object"})
_FREE_DECORATORS = frozenset({"pytest.mark.usefixtures", "mark.usefixtures"})
_STOP_STATEMENTS = (ast.Return, ast.Yield, ast.YieldFrom, ast.Break, ast.Continue)
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
DEFINITIONS = (*_FUNCTIONS, ast.ClassDef)
IMPORTS = (ast.Import, ast.ImportFrom)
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
    names_read: set[str] = field(default_factory=set)
    kept: Counter[Weakening] = field(default_factory=Counter)
    capped: Counter[Weakening] = field(default_factory=Counter)

    def freeze(self, fact: Weakening) -> None:
        self.kept[fact] += 1
        self.capped[fact] += 1


def names_in(nodes: Iterable[ast.AST]) -> set[str]:
    return {inner.id for node in nodes for inner in ast.walk(node) if isinstance(inner, ast.Name)}


class _Branch(NamedTuple):
    text: str
    decides: bool
    names_read: set[str]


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


def is_test_definition(node: ast.AST) -> bool:
    if isinstance(node, _FUNCTIONS):
        return node.name.startswith("test")
    if not isinstance(node, ast.ClassDef):
        return False
    methods = [child for child in node.body if isinstance(child, _FUNCTIONS)]
    return node.name.startswith("Test") or any(is_test_definition(method) for method in methods)


def _text(part: ast.AST) -> str:
    return type(part).__name__ if isinstance(part, ast.boolop) else ast.unparse(part)


def _callee(node: ast.AST) -> str:
    called = node.func if isinstance(node, ast.Call) else node
    return ast.unparse(called)


def _deciding_parts(node: ast.AST) -> list[ast.AST]:
    if isinstance(node, ast.BoolOp):
        return [node.op, *node.values[:-1]]
    parts = [getattr(node, name) for name in _DECIDING_FIELDS.get(type(node), ())]
    return [part for part in parts if part is not None]


def _heading(node: ast.AST) -> str:
    if isinstance(node, ast.With | ast.AsyncWith):
        return f"with {', '.join(_callee(item.context_expr) for item in node.items)}"
    if isinstance(node, ast.Try | ast.TryStar):
        return f"try except {', '.join(ast.unparse(handler.type) if handler.type else '' for handler in node.handlers)}"
    if type(node) not in _DECIDING_FIELDS:
        return ""
    return " ".join([type(node).__name__, *(_text(part) for part in _deciding_parts(node))])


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
    return any(_last_name(target) in COLLECTION_NAMES for target in targets)


def _is_fixture(decorator: ast.expr) -> bool:
    return _last_name(decorator.func if isinstance(decorator, ast.Call) else decorator) == "fixture"


def _frozen_decorators(node: Definition) -> list[ast.expr]:
    if is_test_definition(node):
        return [decorator for decorator in node.decorator_list if _callee(decorator) not in _FREE_DECORATORS]
    return [decorator for decorator in node.decorator_list if not _is_fixture(decorator)]


def _listed_cases(value: ast.expr) -> list[ast.expr] | None:
    listed = isinstance(value, ast.List | ast.Tuple) and not any(isinstance(case, ast.Starred) for case in value.elts)
    return value.elts if listed else None


def _fixture_cases(decorator: ast.expr) -> Iterator[tuple[str, set[str]]]:
    if not isinstance(decorator, ast.Call) or not _is_fixture(decorator):
        return
    for keyword in decorator.keywords:
        cases = _listed_cases(keyword.value)
        if keyword.arg == "params" and cases is not None:
            yield f"fixture with {len(cases)} params", set()
        elif keyword.arg in ("params", "ids"):
            yield f"fixture {keyword.arg}={ast.unparse(keyword.value)}", names_in([keyword.value])


class _FactReader:
    def __init__(self, helpers: frozenset[str]) -> None:
        self.facts = _Facts()
        self.checking_helpers = helpers

    def read(self, node: ast.AST, scope: tuple[str, ...], flow: tuple[_Branch, ...]) -> None:
        test = ".".join(scope) or "module"
        if isinstance(node, DEFINITIONS):
            self._read_definition(node, scope, flow)
            scope, flow = (*scope, node.name), ()
        if _sets_collection(node):
            self.facts.freeze(Weakening(test, COLLECTION_RULE, ast.unparse(node)))
            self.facts.names_read |= names_in([node])
        self._read_check(node, test, flow)
        self._read_stop(node, test, scope, flow)
        heading, decides = _heading(node), type(node) in _DECIDING_FIELDS
        names = names_in(_deciding_parts(node))
        for branch, children in _child_groups(node):
            inner = (*flow, _Branch(f"{heading} {branch}", decides, names)) if heading else flow
            for child in children:
                self.read(child, scope, inner)

    def _read_definition(self, node: Definition, scope: tuple[str, ...], flow: tuple[_Branch, ...]) -> None:
        test = ".".join((*scope, node.name))
        if is_test_definition(node) or node.name in self.checking_helpers:
            self.facts.names_read.update(*(branch.names_read for branch in flow))
            for decorator in _frozen_decorators(node):
                self.facts.freeze(Weakening(test, CASE_RULE, f"@{ast.unparse(decorator)}"))
                self.facts.names_read |= names_in([decorator])
        if is_test_definition(node):
            structure = " ".join([_signature(node), *(branch.text for branch in flow)])
            self.facts.kept[Weakening(test, STRUCTURE_RULE, structure)] += 1
        for decorator in node.decorator_list:
            for params, names in _fixture_cases(decorator):
                self.facts.kept[Weakening(test, CASE_RULE, params)] += 1
                self.facts.names_read |= names
        if node.name in _COLLECTION_METHODS and scope and scope[-1].startswith("Test"):
            self.facts.capped[Weakening(test, COLLECTION_RULE, node.name)] += 1
        if node.name.startswith("pytest_"):
            self.facts.freeze(Weakening(test, COLLECTION_RULE, ast.unparse(node)))

    def _read_check(self, node: ast.AST, test: str, flow: tuple[_Branch, ...]) -> None:
        if _is_check(node):
            check = ast.unparse(node)
            self.facts.names_read |= names_in([node])
        elif isinstance(node, ast.Call) and _last_name(node.func) in self.checking_helpers:
            check = f"{_last_name(node.func)}(...)"
        else:
            return
        self.facts.names_read.update(*(branch.names_read for branch in flow))
        detail = " in ".join([check, *(branch.text for branch in reversed(flow))])
        self.facts.kept[Weakening(test, CHECK_RULE, detail)] += 1

    def _read_stop(self, node: ast.AST, test: str, scope: tuple[str, ...], flow: tuple[_Branch, ...]) -> None:
        names = [alias.name for alias in node.names] if isinstance(node, IMPORTS) else [_last_name(node)]
        stops = [name for name in names if name in _STOP_NAMES]
        holds_checks = bool(scope) and (scope[-1].startswith("test") or scope[-1] in self.checking_helpers)
        if holds_checks and isinstance(node, _STOP_STATEMENTS):
            stops.append(type(node).__name__.lower())
        if stops:
            self.facts.names_read.update(*(branch.names_read for branch in flow))
        conditions = [branch.text for branch in reversed(flow) if branch.decides]
        for stop in stops:
            self.facts.capped[Weakening(test, STOP_RULE, " in ".join([stop, *conditions]))] += 1


# why: imported helpers are not covered: set-up helpers assert too, so freezing their calls would refuse set-up repairs.
def checking_helpers(tree: ast.Module) -> frozenset[str]:
    helpers: set[str] = set()
    called_in: dict[str, set[str]] = {}
    for function in ast.walk(tree):
        if not isinstance(function, _FUNCTIONS) or is_test_definition(function):
            continue
        inner = list(ast.walk(function))
        called_in.setdefault(function.name, set()).update(
            _last_name(node.func) for node in inner if isinstance(node, ast.Call)
        )
        if any(_is_check(node) for node in inner):
            helpers.add(function.name)
    while callers := {name for name, called in called_in.items() if name not in helpers and called & helpers}:
        helpers |= callers
    return frozenset(helpers)


def _bound_names(node: ast.AST) -> set[str]:
    if isinstance(node, DEFINITIONS):
        return {node.name}
    if isinstance(node, ast.alias):
        return {(node.asname or node.name).split(".")[0]}
    if isinstance(node, ast.Call) and _last_name(node.func) in _PATCH_CALLS:
        return {str(part.value).rpartition(".")[2] for part in node.args if isinstance(part, ast.Constant)}
    stored = isinstance(node, ast.Name | ast.Attribute) and not isinstance(node.ctx, ast.Load)
    return {_last_name(node)} if stored else set()


def helper_bindings(tree: ast.Module, helpers: frozenset[str]) -> Counter[str]:
    counts: Counter[str] = Counter()
    for parent in ast.walk(tree):
        in_class = isinstance(parent, ast.ClassDef) and not is_test_definition(parent)
        for child in ast.iter_child_nodes(parent):
            prefix = f"{parent.name}." if in_class and isinstance(child, _FUNCTIONS) else ""
            counts.update(f"{prefix}{name}" for name in _bound_names(child) & helpers)
    return counts


def facts_of(tree: ast.Module, helpers: frozenset[str]) -> _Facts:
    reader = _FactReader(helpers)
    reader.read(tree, (), ())
    return reader.facts
