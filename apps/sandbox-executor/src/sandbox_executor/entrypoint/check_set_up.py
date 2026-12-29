from __future__ import annotations

import ast
import builtins
import collections
import copy
import re
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from typing import NamedTuple

_BLOCK_CHECKS = frozenset({"raises", "warns", "deprecated_call"})
_CHECK_NAME = re.compile(rf"(?:{'|'.join(sorted(_BLOCK_CHECKS))}|fail|_*assert.*)\Z")
_BUILTIN_CALLS = frozenset({*dir(builtins), "approx"})
_BUILTIN_METHODS = frozenset(name for kind in (str, list, dict, set) for name in dir(kind)) | {"approx"}
_LIBRARY_ROOTS = ("asyncio.", "re.", "pytest.approx")
_PURE_BUILTINS = (bool, bytes, dict, float, frozenset, int, len, list, max, min, range, set, sorted, str, tuple, zip)
_PLAIN_CALLS = frozenset(builtin.__name__ for builtin in _PURE_BUILTINS) | {"approx"}
_HOLDING_CALLS = _PLAIN_CALLS | {"param", "partial"}
_PLAIN_CLASSES = frozenset({*dir(builtins), *collections.__all__})
_FILLING = frozenset({ast.Constant, ast.Name, ast.Attribute})
_CHANGEABLE = frozenset({ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp, ast.Call})
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SOURCE_FIELDS: dict[type[ast.AST], str] = {
    **dict.fromkeys((ast.Assign, ast.AnnAssign, ast.NamedExpr), "value"),
    **dict.fromkeys((ast.For, ast.AsyncFor, ast.comprehension), "iter"),
    ast.withitem: "context_expr",
}


def last_name(node: ast.AST) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def names_in(nodes: Iterable[ast.AST]) -> set[str]:
    inner = [part for node in nodes for part in ast.walk(node)]
    names = {ast.unparse(part) for part in inner if isinstance(part, ast.Name | ast.Attribute)}
    return names | {f"{ast.unparse(part.func)}()" for part in inner if isinstance(part, ast.Call)}


def _outside_calls(node: ast.AST) -> Iterator[ast.AST]:
    if not isinstance(node, ast.Call):
        yield node
        for child in ast.iter_child_nodes(node):
            yield from _outside_calls(child)


def names_outside_calls(node: ast.AST) -> Iterator[ast.Name]:
    yield from (part for part in _outside_calls(node) if isinstance(part, ast.Name))


def is_check(node: ast.AST) -> bool:
    if isinstance(node, ast.Assert):
        return True
    return isinstance(node, ast.Call) and _CHECK_NAME.match(last_name(node.func)) is not None


def is_fixture(decorator: ast.expr) -> bool:
    return last_name(decorator.func if isinstance(decorator, ast.Call) else decorator) == "fixture"


def _listed_cases(value: ast.expr) -> list[ast.expr] | None:
    listed = isinstance(value, ast.List | ast.Tuple) and not any(isinstance(case, ast.Starred) for case in value.elts)
    return value.elts if listed else None


def fixture_cases(decorator: ast.expr) -> Iterator[tuple[str, list[ast.AST]]]:
    if not isinstance(decorator, ast.Call) or not is_fixture(decorator):
        return
    for keyword in decorator.keywords:
        cases = _listed_cases(keyword.value)
        if keyword.arg == "params" and cases is not None:
            yield f"fixture with {len(cases)} params", []
        elif keyword.arg in ("params", "ids"):
            yield f"fixture {keyword.arg}={ast.unparse(keyword.value)}", [keyword.value]


def _key(node: ast.AST) -> str:
    return f".{node.attr}" if isinstance(node, ast.Attribute) else last_name(node)


def _arguments(node: ast.Call) -> list[ast.expr]:
    return [*node.args, *(keyword.value for keyword in node.keywords)]


# why: a name that no field lists may hold a result, so the constants in a check that reads it stay frozen.
class SetUp(NamedTuple):
    fixed: frozenset[str] = frozenset()
    given: frozenset[str] = frozenset()
    objects: frozenset[str] = frozenset()
    classes: frozenset[str] = frozenset()

    def _lists(self, node: ast.AST, names: frozenset[str]) -> bool:
        is_own = isinstance(node, ast.Attribute) and last_name(node.value) in {"self", "cls", *self.classes}
        return (_key(node) if is_own else ast.unparse(node)) in names

    def is_made_of(self, node: ast.AST, names: frozenset[str]) -> bool:
        if isinstance(node, ast.Name | ast.Attribute):
            return self._lists(node, names)
        if not isinstance(node, ast.Call):
            return all(self.is_made_of(part, names) for part in ast.iter_child_nodes(node))
        parts = _arguments(node)
        is_method = isinstance(node.func, ast.Attribute) and node.func.attr != "approx"
        if last_name(node.func) not in (_BUILTIN_METHODS if is_method else _PLAIN_CALLS):
            return False
        if isinstance(node.func, ast.Attribute) and is_method:
            parts.append(node.func.value)
        return bool(parts) and all(self.is_made_of(part, names) for part in parts)

    def _builds(self, node: ast.AST) -> bool:
        if not isinstance(node, ast.Call):
            return self.is_made_of(node, self.fixed | self.given | self.objects)
        name = last_name(node.func)
        is_class = name.lstrip("_")[:1].isupper() and name not in _PLAIN_CLASSES
        return is_class and all(self._builds(part) for part in _arguments(node))

    def is_object(self, node: ast.AST | None) -> bool:
        if isinstance(node, ast.alias):
            return not (node.asname or node.name).isupper()
        if isinstance(node, ast.Call):
            # why: a class of the test file is often a fake that records what the code under test does.
            return last_name(node.func) not in self.classes and self._builds(node)
        return isinstance(node, ast.Name | ast.Attribute) and self._lists(node, self.objects)

    def runs_code(self, node: ast.AST) -> bool:
        if not isinstance(node, ast.Call) or ast.unparse(node.func).startswith(_LIBRARY_ROOTS):
            return False
        if isinstance(node.func, ast.Attribute):
            return node.func.attr not in _BUILTIN_METHODS or self.is_object(node.func.value)
        return last_name(node.func) not in _BUILTIN_CALLS

    def takes_only_inputs(self, node: ast.Call) -> bool:
        arguments = _arguments(node)
        # why: a call with two arguments may compare them, so there a list that something may fill is no input.
        names = self.fixed | self.given if len(arguments) == 1 else self.fixed
        called = node.func.value if isinstance(node.func, ast.Attribute) else node.func
        return self.is_object(called) and all(self.is_made_of(argument, names) for argument in arguments)

    def binding(self, name: str, values: Sequence[ast.AST | None], only_read: bool = False) -> SetUp:
        nodes = [value for value in values if value]
        if not nodes or len(nodes) < len(values):
            return self
        if all(map(self.is_object, nodes)):
            return self._replace(objects=self.objects | {name})
        kinds = [{type(part) for part in ast.walk(node)} for node in nodes]
        is_kept = only_read or all(map(_CHANGEABLE.isdisjoint, kinds))
        if is_kept and all(self.is_made_of(node, self.fixed) for node in nodes):
            return self._replace(fixed=self.fixed | {name})
        is_given = all(self.is_made_of(node, self.fixed | self.given) for node in nodes)
        # why: an empty list is there to be filled, so what it holds later is a result.
        return self._replace(given=self.given | {name}) if is_given and all(map(_FILLING.intersection, kinds)) else self


def _targets(target: ast.AST, value: ast.expr | None) -> Iterator[tuple[str, ast.AST | None]]:
    if isinstance(target, ast.Name | ast.Attribute):
        yield _key(target), value
    elif isinstance(target, ast.Subscript):
        yield _key(target.value), None
    else:
        for part in ast.iter_child_nodes(target):
            yield from _targets(part, value and ast.Starred(value))


def _bound_by(node: ast.AST) -> Iterator[tuple[str, ast.AST | None]]:
    source = _SOURCE_FIELDS.get(type(node), "")
    value = getattr(node, source, None)
    target = getattr(node, "target", getattr(node, "optional_vars", None))
    for each in getattr(node, "targets", [target] if target else []):
        yield from _targets(each, ast.Starred(value) if value and source == "iter" else value)
    if isinstance(node, ast.alias):
        yield node.asname or node.name, node
    elif not isinstance(node, ast.keyword):
        names = [getattr(node, field, None) for field in ("name", "arg", "rest")]
        yield from ((name, None) for name in [*names, *getattr(node, "names", [])] if isinstance(name, str))
    if isinstance(node, ast.ClassDef):
        yield from ((f".{name}", value) for child in node.body for name, value in _bound_by(child))


def _names_listed_in(node: ast.AST) -> list[str]:
    listed = [str(part.value) for part in ast.walk(node) if isinstance(part, ast.Constant)]
    return " ".join(listed).replace(",", " ").split()


def _case_names(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    marks = [mark for mark in function.decorator_list if isinstance(mark, ast.Call) and mark.args]
    # why: an indirect case goes through a fixture, which may run the code under test on it.
    direct = [mark for mark in marks if all(keyword.arg != "indirect" for keyword in mark.keywords)]
    return [name for mark in direct if last_name(mark.func) == "parametrize" for name in _names_listed_in(mark.args[0])]


def _received(function: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[ast.AST, list[tuple[str, ast.AST | None]]]:
    is_supplied = function.name.startswith("test") or any(map(is_fixture, function.decorator_list))
    arguments = [part for part in ast.walk(function.args) if isinstance(part, ast.arg)]
    supplied = {part: ast.Name(f"@{part.arg}") if is_supplied else None for part in arguments}
    cases = {part: ast.Constant(part.arg) for part in arguments if part.arg in _case_names(function)}
    return {part: [(part.arg, value)] for part, value in {**supplied, **cases}.items()}


def _used_names(nodes: Sequence[ast.AST]) -> set[str]:
    read = [side for node in nodes if isinstance(node, ast.Compare) for side in (node.left, *node.comparators)]
    read += [node.iter for node in nodes if isinstance(node, ast.For | ast.AsyncFor | ast.comprehension)]
    only_read = {part for side in read for part in _outside_calls(side)}
    loaded = (node for node in nodes if isinstance(getattr(node, "ctx", None), ast.Load))
    return {_key(node) for node in loaded if node not in only_read}


def set_up_of(scope: ast.AST, outer: SetUp) -> SetUp:
    nodes = list(ast.walk(scope))
    received = _received(scope) if isinstance(scope, _FUNCTIONS) else {}
    values: dict[str, list[ast.AST | None]] = {}
    # why: an assignment is understood only when the arguments and imports that it reads are already known.
    for node in sorted(nodes, key=lambda node: not isinstance(node, ast.arg | ast.alias)):
        for name, value in received.get(node) or _bound_by(node):
            if isinstance(scope, ast.Module) or not name.startswith("."):
                values.setdefault(name, []).append(value)
    used = _used_names(nodes)
    altered = {_key(node.value) for node in nodes if isinstance(node, ast.Attribute)}
    setup = SetUp(*(names.difference(values) for names in outer[:3]), outer.classes)
    for name, bound in values.items():
        setup = setup.binding(name, bound, name not in used)
    return setup._replace(given=setup.given - altered)


def module_set_up(tree: ast.Module) -> SetUp:
    nodes = list(ast.walk(tree))
    classes = frozenset(node.name for node in nodes if isinstance(node, ast.ClassDef))
    seed = SetUp(fixed=frozenset(dir(builtins)), objects=frozenset({"@tmp_path", "@monkeypatch"}), classes=classes)
    setup = set_up_of(tree, seed)
    fixtures = [node for node in nodes if isinstance(node, _FUNCTIONS) and any(map(is_fixture, node.decorator_list))]
    defined = Counter(fixture.name for fixture in fixtures)
    for fixture in fixtures:
        if defined[fixture.name] == 1:
            results = [part.value for part in ast.walk(fixture) if isinstance(part, ast.Return | ast.Yield)]
            key = f"@{fixture.name}"
            inner = set_up_of(fixture, setup).binding(key, results)
            setup = SetUp(*(names | (added & {key}) for names, added in zip(setup, inner, strict=True)))
    return setup


class WithoutArguments(ast.NodeTransformer):
    def __init__(self, setup: SetUp) -> None:
        self.setup = setup

    def visit_Call(self, node: ast.Call) -> ast.AST:
        return ast.Call(self.visit(node.func), [], []) if self.setup.runs_code(node) else self.generic_visit(node)


class _WithoutInputs(WithoutArguments):
    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        sides = [node.left, *node.comparators]
        results = [side for side in sides if not self.setup.is_made_of(side, self.setup.fixed)]
        # why: next to a second side that may be the result a call may build the expected value.
        if len(results) == 1:
            node.left, *node.comparators = [WithoutArguments(self.setup).visit(side) for side in sides]
        return node

    def visit_Call(self, node: ast.Call) -> ast.AST:
        if not self.setup.runs_code(node):
            return self.generic_visit(node)
        return ast.Call(node.func, [], []) if self.setup.takes_only_inputs(node) else node


def without_inputs(check: ast.AST, setup: SetUp) -> ast.AST:
    return _WithoutInputs(setup).visit(copy.deepcopy(check)) if isinstance(check, ast.Assert) else check


def check_aliases(tree: ast.Module) -> dict[str, str]:
    bound = [pair for node in ast.walk(tree) if isinstance(node, ast.alias | ast.Assign) for pair in _bound_by(node)]
    named = {name: last_name(value) or str(getattr(value, "name", "")) for name, value in bound if value}
    return {name: called for name, called in named.items() if name != called and _CHECK_NAME.match(called)}


def _case_values(mark: ast.Call) -> Iterator[tuple[str, ast.AST]]:
    names = _names_listed_in(mark.args[0])
    for argument in _arguments(mark)[1:]:
        for case in _listed_cases(argument) or [argument]:
            is_param = isinstance(case, ast.Call) and last_name(case.func) == "param"
            cells = case.args if isinstance(case, ast.Call) and is_param else _listed_cases(case) or []
            yield from zip(names, cells if len(cells) == len(names) else [case] * len(names), strict=True)


def _values_supplied_by(function: ast.FunctionDef | ast.AsyncFunctionDef) -> Iterator[tuple[str, ast.AST | None]]:
    for mark in function.decorator_list:
        if isinstance(mark, ast.Call) and is_fixture(mark):
            yield from ((function.name, value) for value in _arguments(mark))
    yield from ((function.name, part.value) for part in ast.walk(function) if isinstance(part, ast.Return | ast.Yield))


def _named_values(node: ast.AST, parameters: dict[str, list[str]]) -> Iterator[tuple[str, ast.AST | None]]:
    if isinstance(node, _FUNCTIONS):
        yield from _values_supplied_by(node)
    elif isinstance(node, ast.Call):
        called = last_name(node.func)
        if called == "parametrize" and node.args:
            yield from _case_values(node)
        if called in parameters:
            yield from zip(parameters[called], node.args, strict=False)
            yield from ((keyword.arg or "", keyword.value) for keyword in node.keywords)
    elif not isinstance(node, ast.withitem):
        yield from _bound_by(node)


def _may_hold(node: ast.AST, names: frozenset[str]) -> bool:
    if last_name(node) in names:
        return True
    is_other_call = isinstance(node, ast.Call) and last_name(node.func) not in _HOLDING_CALLS
    parts = [node.func] if isinstance(node, ast.Call) and is_other_call else ast.iter_child_nodes(node)
    return any(_may_hold(part, names) for part in parts)


def _names_of_held_checks(tree: ast.Module) -> frozenset[str]:
    nodes = list(ast.walk(tree))
    functions = [node for node in nodes if isinstance(node, _FUNCTIONS)]
    parameters = {
        function.name: [part.arg for part in function.args.args if part.arg not in ("self", "cls")]
        for function in functions
    }
    named = [pair for node in nodes for pair in _named_values(node, parameters)]
    names = _BLOCK_CHECKS.union(name for name, called in check_aliases(tree).items() if called in _BLOCK_CHECKS)
    while found := {name.lstrip(".") for name, value in named if value and _may_hold(value, names)} - names:
        names |= found
    return names


class _PlainChecks(ast.NodeTransformer):
    def __init__(self, tree: ast.Module) -> None:
        self.aliases = check_aliases(tree)
        self.held = _names_of_held_checks(tree)

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        if isinstance(node.func, ast.Name):
            node.func.id = self.aliases.get(node.func.id, node.func.id)
        return node

    def visit_withitem(self, node: ast.withitem) -> ast.AST:
        self.generic_visit(node)
        if not is_check(node.context_expr) and _may_hold(node.context_expr, self.held):
            node.context_expr = ast.Call(ast.Name("raises", ast.Load()), [node.context_expr], [])
        return node


# why: a raises or warns check held in a name is spelled as the call itself, so every rule sees it as a check.
def with_plain_checks(tree: ast.Module) -> ast.Module:
    plain = copy.deepcopy(tree)
    return _PlainChecks(plain).visit(plain)
