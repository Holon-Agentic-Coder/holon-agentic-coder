from __future__ import annotations

import ast
import copy
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence, Set
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, NamedTuple

from sandbox_executor.entrypoint.check_set_up import (
    BLOCK_CHECKS,
    Path,
    SetUp,
    WithoutArguments,
    arguments_of,
    child_groups,
    compared_sides,
    fixture_cases,
    is_check,
    is_fixture,
    is_test_definition,
    last_name,
    names_in,
    parts_that_may_fail,
    set_up_of,
    without_inputs,
)
from sandbox_executor.out_of_touch_set_evidence import Weakening

STRUCTURE_RULE = "test removed, renamed, moved or defined again"
CHECK_RULE = "check removed or changed"
CASE_RULE = "test case or decorator changed"
STOP_RULE = "skip or early end added or its condition changed"
COLLECTION_RULE = "collection setting changed"
CONSTANT_RULE = "value that a check, a loop around it or a case list reads changed"

_SKIP_NAMES = {"skip", "skipif", "skipIf", "skipUnless", "skipTest", "SkipTest", "Skipped", "importorskip"}
_STOP_NAMES = frozenset({*_SKIP_NAMES, "xfail", "expectedFailure", "exit", "_exit"})
RESIZE_METHODS = frozenset({"append", "clear", "extend", "insert", "pop", "remove"})
_IN_PLACE_METHODS = RESIZE_METHODS | {"add", "discard", "popitem", "reverse", "setdefault", "sort", "update"}
COLLECTION_NAMES = frozenset({"pytestmark", "__test__", "collect_ignore", "collect_ignore_glob"})
_SIZE_CALLS = frozenset(
    {"all", "any", "dict", "enumerate", "filter", "len", "list", "range", "reversed", "set", "sorted", "tuple", "zip"}
)
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
DEFINITIONS = (*FUNCTIONS, ast.ClassDef)
IMPORTS = (ast.Import, ast.ImportFrom)
_LISTING = (ast.ListComp, ast.SetComp, ast.GeneratorExp)
_COMPREHENSIONS = (*_LISTING, ast.DictComp)

_DECIDING_FIELDS: dict[type[ast.AST], tuple[str, ...]] = {
    **dict.fromkeys((ast.If, ast.IfExp, ast.While), ("test",)),
    **dict.fromkeys((ast.For, ast.AsyncFor), ("target", "iter")),
    ast.Match: ("subject",),
    ast.match_case: ("pattern", "guard"),
    ast.ExceptHandler: ("type",),
    **dict.fromkeys((ast.Lambda, ast.BoolOp, *_COMPREHENSIONS), ()),
}

Definition = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
_Named = ast.Name | ast.Attribute
Places = dict[str, set[int | str | None]]


class Mode(StrEnum):
    CHECK = "check"
    EXPECTED = "expected"
    LOOP = "loop"
    CASES = "cases"


class Read(NamedTuple):
    scope: tuple[str, ...]
    name: str
    mode: Mode
    path: Path = ()


@dataclass
class _Facts:
    reads: set[Read] = field(default_factory=set)
    kept: Counter[Weakening] = field(default_factory=Counter)
    capped: Counter[Weakening] = field(default_factory=Counter)
    blocks: dict[Weakening, Counter[str]] = field(default_factory=dict)

    def freeze(self, fact: Weakening) -> None:
        self.kept[fact] += 1
        self.capped[fact] += 1


class _Sized(ast.NodeTransformer):
    def __init__(self, functions: Set[str]) -> None:
        self.functions = functions

    def generic_visit(self, node: ast.AST) -> ast.AST:
        if isinstance(node, ast.List | ast.Tuple | ast.Set):
            node.elts = [case if isinstance(case, ast.Starred) else ast.Constant(...) for case in node.elts]
        elif isinstance(node, ast.Dict):
            pairs = zip(node.keys, node.values, strict=True)
            node.values = [ast.Constant(...) if key else value for key, value in pairs]
            node.keys = [key and ast.Constant(...) for key in node.keys]
        elif isinstance(node, _LISTING):
            node.elt = ast.Constant(...)
        elif isinstance(node, ast.DictComp):
            node.key = node.value = ast.Constant(...)
        return super().generic_visit(node)

    def visit_Call(self, node: ast.Call) -> ast.AST:
        called = last_name(node.func)
        if isinstance(node.func, ast.Attribute) and called in ("items", "keys", "values", "copy"):
            return self.visit(node.func.value)
        if called in self.functions:
            return ast.Call(node.func, [], [])
        if called in _SIZE_CALLS or not any(isinstance(inner, ast.Name) for inner in ast.walk(node)):
            return self.generic_visit(node)
        return ast.Constant(...)


# why: a local or a fixture may get other input rows, but not another number of rows, so what sets the size is kept.
def sized(nodes: Iterable[ast.AST], functions: Set[str]) -> list[ast.AST]:
    return [_Sized(functions).visit(copy.deepcopy(node)) for node in nodes]


class _Branch(NamedTuple):
    text: str
    decides: bool
    reads: list[ast.AST]


def _callee(node: ast.AST) -> str:
    called = node.func if isinstance(node, ast.Call) else node
    return ast.unparse(called)


def _deciding_parts(node: ast.AST) -> list[ast.AST]:
    if isinstance(node, ast.BoolOp):
        return [ast.Constant(type(node.op).__name__), *node.values[:-1]]
    if isinstance(node, _COMPREHENSIONS):
        return [part for each in node.generators for part in (each.target, each.iter, *each.ifs)]
    return [part for name in _DECIDING_FIELDS.get(type(node), ()) if (part := getattr(node, name)) is not None]


def _context(manager: ast.expr) -> str:
    # why: the arguments of suppress name the errors it swallows, so they decide whether a check inside can fail.
    return ast.unparse(manager) if _callee(manager).endswith("suppress") else _callee(manager)


def _heading(node: ast.AST) -> str:
    if isinstance(node, ast.With | ast.AsyncWith):
        return f"with {', '.join(_context(item.context_expr) for item in node.items)}"
    if isinstance(node, ast.Try | ast.TryStar):
        return f"try except {', '.join(ast.unparse(handler.type) if handler.type else '' for handler in node.handlers)}"
    if type(node) not in _DECIDING_FIELDS:
        # why: a check inside a generator runs only when something goes over it, so what does that is kept too.
        is_consumer = any(isinstance(child, ast.GeneratorExp) for child in ast.iter_child_nodes(node))
        return (_callee(node) if isinstance(node, ast.Call) else type(node).__name__) if is_consumer else ""
    return " ".join([type(node).__name__, *map(ast.unparse, _deciding_parts(node))])


def _signature(node: Definition, flow: tuple[_Branch, ...]) -> str:
    bases = [*node.bases, *node.keywords] if isinstance(node, ast.ClassDef) else []
    return " ".join([type(node).__name__, *(ast.unparse(base) for base in bases), *(branch.text for branch in flow)])


def _called_names(node: ast.AST) -> Iterator[str]:
    if isinstance(node, ast.Call):
        yield last_name(node.func)
    # why: the arguments of the code under test are set-up data, but a builtin such as list only wraps the real call.
    parts = [node.func] if isinstance(node, ast.Call) and SetUp().runs_code(node) else ast.iter_child_nodes(node)
    for part in parts:
        yield from _called_names(part)


def _sets_collection(node: ast.AST) -> bool:
    targets = getattr(node, "targets", [getattr(node, "target", ast.Pass())])
    return any(last_name(target) in COLLECTION_NAMES for target in targets)


def _frozen_decorators(node: Definition) -> list[ast.expr]:
    if is_test_definition(node):
        return [decorator for decorator in node.decorator_list if not _callee(decorator).endswith("mark.usefixtures")]
    return [decorator for decorator in node.decorator_list if not is_fixture(decorator)]


def changed_in_place(node: ast.AST) -> ast.AST | None:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _IN_PLACE_METHODS:
        node = node.func
    elif not isinstance(node, ast.Subscript) or isinstance(node.ctx, ast.Load):
        return None
    while isinstance(node := node.value, ast.Subscript):
        pass
    return node


def compared_parts(node: ast.AST, places: Places) -> Sequence[ast.AST]:
    if is_check(node):
        listed = [part.elt for part in ast.walk(node) if isinstance(part, _LISTING)]
        given: list[Any] = arguments_of(node) if isinstance(node, ast.Call) else [node]
        return [ast.Compare(given[0], [], given[1:]), *listed] if given else []
    if not isinstance(node, ast.Call):
        return []
    given = [*enumerate(node.args), *((keyword.arg, keyword.value) for keyword in node.keywords)]
    return [value for place, value in given if place in places.get(last_name(node.func), ())]


# why: code that receives an object or runs a method of it also gets its attributes, so these are input.
def _own_values(compared: set[_Named], nodes: Sequence[ast.AST], used: set[_Named]) -> Iterator[str]:
    called = {node.func.value for node in nodes if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)}
    read = {node.value for node in nodes if isinstance(node, ast.Attribute)}
    handed_on = set(map(ast.unparse, (used - read) | called)) - {"self", "cls"}
    made = {node.id for node in nodes if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
    for node in compared:
        holders = names_in([node]) - {ast.unparse(node)}
        if not holders or (holders & {"self", "cls", *made} and not holders & handed_on):
            yield ast.unparse(node)


def _compared_calls(nodes: Sequence[ast.AST], sides: set[ast.AST]) -> set[str]:
    calls: dict[ast.AST, str] = {node: f"{_callee(node)}()" for node in nodes if isinstance(node, ast.Call)}
    return {calls[side] for side in sides if side in calls} - {calls[node] for node in {*calls} - sides}


def only_compared(function: ast.AST, places: Places, objects: Set[ast.AST]) -> set[str]:
    nodes = list(ast.walk(function))
    sides = [side for node in nodes for part in compared_parts(node, places) for side in compared_sides(part, objects)]
    compared = {side for side in sides if isinstance(side, _Named)}
    received = {node.arg for node in nodes if isinstance(node, ast.arg)}
    changed = {part for part in map(changed_in_place, nodes) if part and ast.unparse(part) not in received}
    used = {node for node in nodes if isinstance(node, _Named) and isinstance(node.ctx, ast.Load)} - compared - changed
    # why: a local that is also used outside the checks is set-up data, which a repair may change.
    return {*_own_values(compared, nodes, used)} - {*map(ast.unparse, used)} | _compared_calls(nodes, {*sides})


def _names_given_by(node: ast.AST) -> list[str]:
    if isinstance(node, IMPORTS):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.Call) and last_name(node.func) in ("add_marker", "applymarker"):
        return [str(part.value) for part in ast.walk(node) if isinstance(part, ast.Constant)]
    return [last_name(node)]


class _FactReader:
    def __init__(self, places: Places, functions: Set[str], setup: SetUp, objects: Set[ast.AST]) -> None:
        self.facts = _Facts()
        self.helpers, self.objects = places, objects
        self.functions = functions
        self.setups: dict[tuple[str, ...], SetUp] = {(): setup}

    def _note(self, mode: Mode, scope: tuple[str, ...], nodes: Iterable[ast.AST]) -> None:
        self.facts.reads |= {Read(scope, name, mode) for name in names_in(nodes)}

    def _note_flow(self, scope: tuple[str, ...], flow: tuple[_Branch, ...]) -> None:
        nodes = [node for branch in flow for node in branch.reads]
        self._note(Mode.CHECK, scope, nodes)
        self._note(Mode.LOOP, scope, sized(nodes, self.functions))

    def read(self, node: ast.AST, scope: tuple[str, ...], flow: tuple[_Branch, ...]) -> None:
        test = ".".join(scope) or "module"
        if isinstance(node, DEFINITIONS):
            self._read_definition(node, scope, flow)
            outer = self.setups[scope]
            scope, flow = (*scope, node.name), ()
            self.setups[scope] = set_up_of(node, outer) if isinstance(node, FUNCTIONS) else outer
        if _sets_collection(node):
            self.facts.freeze(Weakening(test, COLLECTION_RULE, ast.unparse(node)))
            self._note(Mode.CASES, scope, [node])
        self._read_check(node, test, scope, flow)
        self._read_checked_block(node, test)
        self._read_stop(node, test, scope, flow)
        is_any = last_name(node) == "ANY" and last_name(getattr(node, "value", node)) in ("ANY", "mock")
        self.facts.capped[Weakening(test, CONSTANT_RULE, "ANY, which equals every value")] += is_any
        heading, decides = _heading(node), type(node) in _DECIDING_FIELDS
        reads = [part for part in _deciding_parts(node) if not isinstance(getattr(part, "ctx", None), ast.Store)]
        for branch, children in child_groups(node):
            inner = (*flow, _Branch(f"{heading} {branch}", decides, reads)) if heading else flow
            for child in children:
                self.read(child, scope, inner)

    def _read_definition(self, node: Definition, scope: tuple[str, ...], flow: tuple[_Branch, ...]) -> None:
        test = ".".join((*scope, node.name))
        if is_test_definition(node) or node.name in self.helpers:
            self._note_flow(scope, flow)
            if isinstance(node, FUNCTIONS):
                compared = only_compared(node, self.helpers, self.objects)
                self._note(Mode.EXPECTED, (*scope, node.name), map(ast.Name, compared))
            for decorator in _frozen_decorators(node):
                self.facts.freeze(Weakening(test, CASE_RULE, f"@{ast.unparse(decorator)}"))
                self._note(Mode.CASES, scope, [decorator])
        if is_test_definition(node):
            preset = [*node.args.defaults, *filter(None, node.args.kw_defaults)] if isinstance(node, FUNCTIONS) else []
            # why: pytest does not ask a fixture for a parameter that has a default.
            self.facts.capped[Weakening(test, CASE_RULE, "parameter with a default")] += len(preset)
            self.facts.kept[Weakening(test, STRUCTURE_RULE, _signature(node, flow))] += 1
        for decorator in node.decorator_list:
            for params, values in fixture_cases(decorator):
                self.facts.kept[Weakening(test, CASE_RULE, params)] += 1
                self._note(Mode.CASES, scope, values)
        if node.name in ("__init__", "__new__") and scope and scope[-1].startswith("Test"):
            self.facts.capped[Weakening(test, COLLECTION_RULE, node.name)] += 1
        if node.name.startswith("pytest_"):
            self.facts.freeze(Weakening(test, COLLECTION_RULE, ast.unparse(node)))
            self._note(Mode.CASES, (*scope, node.name), [node])

    def _read_check(self, node: ast.AST, test: str, scope: tuple[str, ...], flow: tuple[_Branch, ...]) -> None:
        if is_check(node):
            check = ast.unparse(node)
            self._note(Mode.CHECK, scope, [without_inputs(node, self.setups[scope])])
            loops = (inner.iter for inner in ast.walk(node) if isinstance(inner, ast.comprehension))
            self._note(Mode.LOOP, scope, sized(loops, self.functions))
            if isinstance(node, ast.Call) and last_name(node.func) in BLOCK_CHECKS:
                self._note(Mode.EXPECTED, scope, node.args[:1])
        elif isinstance(node, ast.Call) and last_name(node.func) in self.helpers:
            elided = WithoutArguments(self.setups[scope])
            given = [elided.visit(copy.deepcopy(part)) for part in compared_parts(node, self.helpers)]
            self._note(Mode.CHECK, scope, given)
            check = f"{last_name(node.func)}({', '.join(['...', *map(ast.unparse, given)])})"
        else:
            return
        self._note_flow(scope, flow)
        detail = " in ".join([check, *(branch.text for branch in reversed(flow))])
        self.facts.kept[Weakening(test, CHECK_RULE, detail)] += 1

    def _read_checked_block(self, node: ast.AST, test: str) -> None:
        if not (isinstance(node, ast.With | ast.AsyncWith) and any(is_check(item.context_expr) for item in node.items)):
            return
        heading, parts = _heading(node), parts_that_may_fail(node)
        called = [name for statement in node.body for name in _called_names(statement)]
        self.facts.kept.update(Weakening(test, CHECK_RULE, f"{name}(...) in {heading}") for name in called)
        self.facts.capped[Weakening(test, STOP_RULE, f"raise in {heading}")] += parts["Raise"] + parts["Assert"]
        added = Weakening(test, CHECK_RULE, f"statement, call or subscript added in {heading}")
        self.facts.blocks.setdefault(added, Counter()).update(parts)

    def _read_stop(self, node: ast.AST, test: str, scope: tuple[str, ...], flow: tuple[_Branch, ...]) -> None:
        stops = [name for name in _names_given_by(node) if name in _STOP_NAMES]
        holds_checks = bool(scope) and (scope[-1].startswith("test") or scope[-1] in self.helpers)
        if holds_checks and isinstance(node, ast.Return | ast.Yield | ast.YieldFrom | ast.Break | ast.Continue):
            stops.append(type(node).__name__.lower())
        if stops:
            self._note_flow(scope, flow)
        conditions = [branch.text for branch in reversed(flow) if branch.decides]
        self.facts.capped.update(Weakening(test, STOP_RULE, " in ".join([stop, *conditions])) for stop in stops)


def facts_of(tree: ast.AST, places: Places, functions: Set[str], setup: SetUp, objects: Set[ast.AST]) -> _Facts:
    reader = _FactReader(places, functions, setup, objects)
    reader.read(tree, (), ())
    return reader.facts
