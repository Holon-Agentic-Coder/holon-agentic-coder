from __future__ import annotations

import ast
import builtins
import collections
import copy
import re
from collections.abc import Collection, Iterable, Iterator, Sequence
from typing import NamedTuple

BLOCK_CHECKS = frozenset({"raises", "warns", "deprecated_call"})
CHECK_NAME = re.compile(rf"(?:{'|'.join(sorted(BLOCK_CHECKS))}|fail|_*assert.*)\Z")
CLASS_NAME = re.compile(r"_*[A-Z]")
_BUILTIN_CALLS = frozenset({*dir(builtins), "approx"})
_BUILTIN_METHODS = frozenset(name for kind in (str, list, dict, set) for name in dir(kind)) | {"approx"}
_LIBRARY_ROOTS = ("asyncio.", "re.", "pytest.approx")
_PURE_BUILTINS = (bool, bytes, dict, float, frozenset, int, len, list, max, min, range, set, sorted, str, tuple, zip)
_PLAIN_CALLS = frozenset(builtin.__name__ for builtin in _PURE_BUILTINS) | {"approx"}
PLAIN_CLASSES = frozenset({*dir(builtins), *collections.__all__})
_SET_METHODS = frozenset({"difference", "intersection", "isdisjoint", "issubset", "issuperset", "union"})
_COMPARING_METHODS = _SET_METHODS | {"count", "endswith", "index", "join", "startswith", "symmetric_difference"}
BUILDING_CALLS = frozenset({"deepcopy", "dumps", "fromisoformat", "loads"})
_FILLING = frozenset({ast.Constant, ast.Name, ast.Attribute})
_CHANGEABLE = frozenset({ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp, ast.Call})
_SOURCE_FIELDS: dict[type[ast.AST], str] = {
    **dict.fromkeys((ast.Assign, ast.AnnAssign, ast.NamedExpr), "value"),
    **dict.fromkeys((ast.For, ast.AsyncFor, ast.comprehension), "iter"),
    ast.withitem: "context_expr",
}

EACH = "each"
_VALUE = "value"
_SAME_ITEMS = frozenset({"copy", "dict", "frozenset", "iter", "keys", "list", "reversed", "set", "sorted", "tuple"})

Function = ast.FunctionDef | ast.AsyncFunctionDef
Path = tuple[int | str, ...]
Cell = tuple[ast.AST, Path]


def last_name(node: ast.AST) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def names_in(nodes: Iterable[ast.AST]) -> set[str]:
    inner = [part for node in nodes for part in ast.walk(node)]
    names = {ast.unparse(part) for part in inner if isinstance(part, ast.Name | ast.Attribute)}
    return names | {f"{ast.unparse(part.func)}()" for part in inner if isinstance(part, ast.Call)}


def child_groups(node: ast.AST) -> Iterator[tuple[str, list[ast.AST]]]:
    for name, value in ast.iter_fields(node):
        yield name, [child for child in (value if isinstance(value, list) else [value]) if isinstance(child, ast.AST)]


def parts_outside_calls(node: ast.AST) -> Iterator[ast.AST]:
    yield node
    for child in ast.iter_child_nodes(node) if not isinstance(node, ast.Call) else ():
        yield from parts_outside_calls(child)


def is_check(node: ast.AST) -> bool:
    if isinstance(node, ast.Assert):
        return True
    return isinstance(node, ast.Call) and CHECK_NAME.match(last_name(node.func)) is not None


def _only_builds(call: ast.Call) -> bool:
    is_filled = all(isinstance(part, ast.Dict | ast.List | ast.Set | ast.Tuple) for part in call.args)
    return bool(CLASS_NAME.match(last_name(call.func))) or (last_name(call.func) in _SAME_ITEMS and is_filled)


# why: in a raises block each of these may raise the expected error before the code under test runs.
def parts_that_may_fail(block: ast.AST) -> collections.Counter[str]:
    parts = list(ast.walk(block))
    calls = [last_name(part.func) for part in parts if isinstance(part, ast.Call) and not _only_builds(part)]
    kinds = (ast.stmt, ast.Raise, ast.Assert, ast.Subscript)
    return collections.Counter([*calls, *(kind.__name__ for part in parts for kind in kinds if isinstance(part, kind))])


def _is_building(call: ast.Call) -> bool:
    names = {last_name(call.func), last_name(getattr(call.func, "value", call.func))}
    return not BUILDING_CALLS.isdisjoint(names) or any(map(CLASS_NAME.match, names))


def _holds_result(side: ast.AST, objects: Collection[ast.AST]) -> bool:
    parts = list(ast.walk(side))
    calls = [part for part in parts if isinstance(part, ast.Call) and not _is_building(part)]
    return any(map(SetUp().runs_code, calls)) or any(part in objects for part in parts)


def _wrapped_parts(call: ast.Call, is_expected: bool) -> list[ast.expr]:
    if SetUp().runs_code(call):
        return arguments_of(call) if is_expected and _is_building(call) else []
    if not isinstance(call.func, ast.Attribute) or ast.unparse(call.func).startswith(_LIBRARY_ROOTS):
        return arguments_of(call)
    # why: a method such as get may belong to the code under test, so what it receives may be input.
    is_comparing = call.func.attr in _COMPARING_METHODS or isinstance(call.func.value, ast.Constant)
    return [call.func.value, *(arguments_of(call) if is_comparing else [])]


# why: next to a result a call such as Path(wanted) only builds the expected value, so its arguments are compared too.
def compared_sides(node: ast.AST, objects: Collection[ast.AST] = (), is_expected: bool = False) -> Iterator[ast.AST]:
    yield node
    if isinstance(node, ast.Compare):
        sides = [node.left, *node.comparators]
        for side in sides:
            is_beside = any(_holds_result(other, objects) for other in sides if other is not side)
            yield from compared_sides(side, objects, is_beside)
        return
    is_call = isinstance(node, ast.Call)
    for part in _wrapped_parts(node, is_expected) if is_call else ast.iter_child_nodes(node):
        is_listing = isinstance(part, ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp)
        if not is_call or not (is_listing or part in objects):
            yield from compared_sides(part, objects, is_expected)


def is_test_definition(node: ast.AST) -> bool:
    if isinstance(node, Function):
        return node.name.startswith("test")
    if not isinstance(node, ast.ClassDef):
        return False
    methods = [child for child in node.body if isinstance(child, Function)]
    return node.name.startswith("Test") or any(is_test_definition(method) for method in methods)


def is_fixture(decorator: ast.expr) -> bool:
    return last_name(decorator.func if isinstance(decorator, ast.Call) else decorator) == "fixture"


def listed_cases(value: ast.AST) -> list[ast.expr] | None:
    listed = isinstance(value, ast.List | ast.Tuple) and not any(isinstance(case, ast.Starred) for case in value.elts)
    return value.elts if listed else None


def fixture_cases(decorator: ast.expr) -> Iterator[tuple[str, list[ast.AST]]]:
    for keyword in decorator.keywords if isinstance(decorator, ast.Call) and is_fixture(decorator) else ():
        cases = listed_cases(keyword.value)
        if keyword.arg == "params" and cases is not None:
            yield f"fixture with {len(cases)} params", []
        elif keyword.arg in ("params", "ids"):
            yield f"fixture {keyword.arg}={ast.unparse(keyword.value)}", [keyword.value]


def _key(node: ast.AST) -> str:
    return f".{node.attr}" if isinstance(node, ast.Attribute) else last_name(node)


def arguments_of(node: ast.Call) -> list[ast.expr]:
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
        owner = [node.func.value] if isinstance(node.func, ast.Attribute) and node.func.attr != "approx" else []
        if last_name(node.func) not in (_BUILTIN_METHODS if owner else _PLAIN_CALLS):
            return False
        parts = [*arguments_of(node), *owner]
        return bool(parts) and all(self.is_made_of(part, names) for part in parts)

    def _builds(self, node: ast.AST) -> bool:
        if not isinstance(node, ast.Call):
            return self.is_made_of(node, self.fixed | self.given | self.objects)
        name = last_name(node.func)
        is_built = CLASS_NAME.match(name) is not None and name not in PLAIN_CLASSES
        return is_built and all(self._builds(part) for part in arguments_of(node))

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
        arguments = arguments_of(node)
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


def bound_by(node: ast.AST) -> Iterator[tuple[str, ast.AST | None]]:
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
        yield from ((f".{name}", value) for child in node.body for name, value in bound_by(child))


def _parts_of_call(node: ast.Call, path: Path) -> list[Cell] | None:
    called, inner = last_name(node.func), path[1:]
    if called in ("enumerate", "zip"):
        placed = enumerate(node.args, start=int(called == "enumerate"))
        return [(given, (EACH, *inner[1:])) for place, given in placed if inner[:1] in ((), (place,))]
    source = node.func.value if isinstance(node.func, ast.Attribute) else next(iter(node.args), None)
    if source and called == "items":
        kinds = enumerate((EACH, _VALUE))
        return [(source, (kind, *inner[1:])) for place, kind in kinds if inner[:1] in ((), (place,))]
    if source and called == "values":
        return [(source, (_VALUE, *inner))]
    return [(source, path)] if source and called in _SAME_ITEMS else None


def _parts_at(node: ast.AST, path: Path) -> list[Cell] | None:
    step, inner = path[0], path[1:]
    if isinstance(node, ast.List | ast.Tuple | ast.Set):
        parts = [part for place, part in enumerate(node.elts) if step in (EACH, place)]
        return [(part.value, path) if isinstance(part, ast.Starred) else (part, inner) for part in parts]
    if isinstance(node, ast.Dict):
        pairs = zip(node.keys, node.values, strict=True)
        return [(key if step == EACH else value, inner) if key else (value, path) for key, value in pairs]
    if isinstance(node, ast.DictComp):
        return [(node.key if step == EACH else node.value, inner)]
    if isinstance(node, ast.BinOp):
        return [(node.left, path), (node.right, path)]
    return _parts_of_call(node, path) if isinstance(node, ast.Call) else None


# why: a path tells which part of each row a check reads, so the inputs in the same row stay free.
def cells(node: ast.AST, path: Path) -> Iterator[Cell]:
    is_listed = isinstance(node, ast.ListComp | ast.SetComp | ast.GeneratorExp)
    parts = [(node.elt, path[1:])] if is_listed else _parts_at(node, path) if path else None
    yield from [(node, path)] if parts is None else (cell for part in parts for cell in cells(*part))


def names_listed_in(node: ast.AST) -> list[str]:
    listed = [str(part.value) for part in ast.walk(node) if isinstance(part, ast.Constant)]
    return " ".join(listed).replace(",", " ").split()


def _case_names(function: Function) -> list[str]:
    marks = [mark for mark in function.decorator_list if isinstance(mark, ast.Call) and mark.args]
    # why: an indirect case goes through a fixture, which may run the code under test on it.
    direct = [mark for mark in marks if all(keyword.arg != "indirect" for keyword in mark.keywords)]
    return [name for mark in direct if last_name(mark.func) == "parametrize" for name in names_listed_in(mark.args[0])]


def _received(function: Function) -> dict[ast.AST, list[tuple[str, ast.AST | None]]]:
    is_supplied = function.name.startswith("test") or any(map(is_fixture, function.decorator_list))
    arguments = [part for part in ast.walk(function.args) if isinstance(part, ast.arg)]
    supplied = {part: ast.Name(f"@{part.arg}") if is_supplied else None for part in arguments}
    cases = {part: ast.Constant(part.arg) for part in arguments if part.arg in _case_names(function)}
    return {part: [(part.arg, value)] for part, value in {**supplied, **cases}.items()}


def _used_names(nodes: Sequence[ast.AST]) -> set[str]:
    read = [side for node in nodes if isinstance(node, ast.Compare) for side in (node.left, *node.comparators)]
    read += [node.iter for node in nodes if isinstance(node, ast.For | ast.AsyncFor | ast.comprehension)]
    only_read = {part for side in read for part in parts_outside_calls(side)}
    loaded = (node for node in nodes if isinstance(getattr(node, "ctx", None), ast.Load))
    return {_key(node) for node in loaded if node not in only_read}


def set_up_of(scope: ast.AST, outer: SetUp) -> SetUp:
    nodes = list(ast.walk(scope))
    received = _received(scope) if isinstance(scope, Function) else {}
    values: dict[str, list[ast.AST | None]] = {}
    # why: an assignment is understood only when the arguments and imports that it reads are already known.
    for node in sorted(nodes, key=lambda node: not isinstance(node, ast.arg | ast.alias)):
        for name, value in received.get(node) or bound_by(node):
            if isinstance(scope, ast.Module) or not name.startswith("."):
                values.setdefault(name, []).append(value)
    used = _used_names(nodes)
    setup = SetUp(*(names.difference(values) for names in outer[:3]), outer.classes)
    for name, bound in values.items():
        setup = setup.binding(name, bound, name not in used)
    return setup._replace(given=setup.given - {_key(node.value) for node in nodes if isinstance(node, ast.Attribute)})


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
