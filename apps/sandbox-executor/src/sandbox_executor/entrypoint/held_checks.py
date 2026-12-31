from __future__ import annotations

import ast
import copy
from collections.abc import Iterator, Sequence, Set
from itertools import product

from sandbox_executor.entrypoint.check_set_up import (
    BLOCK_CHECKS,
    CHECK_NAME,
    Function,
    arguments_of,
    bound_by,
    is_check,
    is_fixture,
    is_test_definition,
    last_name,
    listed_cases,
    names_listed_in,
)
from sandbox_executor.entrypoint.weakened_test_rules import (
    DEFINITIONS,
    FUNCTIONS,
    Places,
    only_compared,
)

Key = tuple[ast.AST, str]
_Named = tuple[str, ast.AST]


def check_aliases(tree: ast.Module) -> dict[str, str]:
    bound = [pair for node in ast.walk(tree) if isinstance(node, ast.alias | ast.Assign) for pair in bound_by(node)]
    named = {name: last_name(value) or str(getattr(value, "name", "")) for name, value in bound if value}
    return {name: called for name, called in named.items() if name != called and CHECK_NAME.match(called)}


def _parameters_of(function: Function) -> list[str]:
    given = function.args
    names = [part.arg for part in (*given.posonlyargs, *given.args, *given.kwonlyargs)]
    return names[1:] if names[:1] in (["self"], ["cls"]) else names


def defaults_of(function: Function | ast.Lambda) -> list[_Named]:
    given = function.args
    placed = zip(reversed([*given.posonlyargs, *given.args]), reversed(given.defaults), strict=False)
    keyed = zip(given.kwonlyargs, given.kw_defaults, strict=True)
    return [(part.arg, value) for part, value in (*placed, *keyed) if value]


def _is_unpacked(call: ast.Call) -> bool:
    starred = [part for part in call.args if isinstance(part, ast.Starred)]
    return bool(starred) or any(keyword.arg is None for keyword in call.keywords)


def _passed(names: Sequence[str], call: ast.Call) -> list[_Named]:
    if _is_unpacked(call):
        return list(product(names, arguments_of(call)))
    by_keyword = [(keyword.arg, keyword.value) for keyword in call.keywords if keyword.arg]
    return [*zip(names, call.args, strict=False), *by_keyword]


def _passed_to(function: Function, call: ast.Call) -> list[_Named]:
    names = _parameters_of(function)
    gathered = [part.arg for part in (function.args.vararg, function.args.kwarg) if part]
    return [pair for pair in _passed(names, call) if pair[0] in names] + list(product(gathered, arguments_of(call)))


def _case_values(mark: ast.Call, parameters: Sequence[str]) -> Iterator[_Named]:
    given = dict(_passed(("argnames", "argvalues"), mark))
    if not given.keys() >= {"argnames", "argvalues"}:
        return
    names = names_listed_in(given["argnames"]) or parameters
    values = given["argvalues"]
    for case in listed_cases(values) or [values]:
        is_param = isinstance(case, ast.Call) and last_name(case.func) == "param"
        cells = case.args if isinstance(case, ast.Call) and is_param else listed_cases(case) or []
        pairs = zip(names, cells if len(cells) == len(names) else [case] * len(names), strict=True)
        yield from (pair for pair in pairs if pair[0] in parameters)


def _fields_of(definition: ast.ClassDef) -> list[str]:
    for part in definition.body:
        if isinstance(part, FUNCTIONS) and part.name == "__init__":
            return _parameters_of(part)
    return [last_name(part.target) for part in definition.body if isinstance(part, ast.AnnAssign)]


# why: imported helpers are not covered: set-up helpers assert too, so freezing their calls would refuse set-up repairs.
def checking_helpers(tree: ast.Module) -> frozenset[str]:
    functions = [node for node in ast.walk(tree) if isinstance(node, FUNCTIONS) and not is_test_definition(node)]
    parts = [(function.name, list(ast.walk(function))) for function in functions]
    calls = [(name, {last_name(part.func) for part in inner if isinstance(part, ast.Call)}) for name, inner in parts]
    helpers = {name for name, inner in parts if any(map(is_check, inner))}
    while callers := {name for name, called in calls if name not in helpers and called & helpers}:
        helpers |= callers
    return frozenset(helpers)


def compared_places(tree: ast.Module, helpers: frozenset[str], objects: Set[ast.AST]) -> Places:
    functions = [node for node in ast.walk(tree) if isinstance(node, FUNCTIONS) and node.name in helpers]
    places: Places = {name: set() for name in helpers}
    before: Places = {}
    while places != before:
        before = {name: set(found) for name, found in places.items()}
        for function in functions:
            names = [part.arg for part in (*function.args.posonlyargs, *function.args.args)]
            given = names[1:] if names[:1] in (["self"], ["cls"]) else names
            compared = only_compared(function, places, objects)
            places[function.name] |= compared | {place for place, name in enumerate(given) if name in compared}
    return places


class Bindings:
    def __init__(self, tree: ast.Module) -> None:
        self.tree = tree
        self.scopes: dict[ast.AST, tuple[ast.AST, ...]] = {}
        self._place(tree, (tree,))
        self.functions = [node for node in self.scopes if isinstance(node, FUNCTIONS)]
        self.classes = {node.name: node for node in self.scopes if isinstance(node, ast.ClassDef)}
        named = [node for node in self.classes.values() if "NamedTuple" in map(last_name, node.bases)]
        self.tuples = {node.name: _fields_of(node) for node in named}
        self.values: dict[Key, list[ast.AST]] = {}
        self.opened: dict[Key, ast.AST | None] = {}
        self.attributes: dict[str, set[Key]] = {}
        for node, scopes in list(self.scopes.items()):
            self._bind_node(node, scopes)
        for function in self.functions:
            self._bind_function(function)

    def _place(self, node: ast.AST, scopes: tuple[ast.AST, ...]) -> None:
        self.scopes[node] = scopes
        inner = (node, *scopes) if isinstance(node, DEFINITIONS) else scopes
        for child in ast.iter_child_nodes(node):
            self._place(child, inner)
        # why: a decorator and a default run outside the function, where a name may mean something else.
        early = node.decorator_list if isinstance(node, DEFINITIONS) else []
        defaults = [value for _, value in defaults_of(node)] if isinstance(node, FUNCTIONS) else []
        for part in (*early, *defaults):
            self._place(part, scopes)

    def _bind(self, scopes: Sequence[ast.AST], name: str, value: ast.AST | None) -> None:
        keys = [(scopes[0], name)]
        if name.startswith("."):
            keys = [(next((scope for scope in scopes if isinstance(scope, ast.ClassDef)), self.tree), name)]
        elif isinstance(scopes[0], ast.ClassDef):
            keys.append((scopes[0], f".{name}"))
        for key in keys:
            self.values.setdefault(key, []).extend([value] if value else [])
            self.attributes.setdefault(key[1], set()).add(key)

    def _bind_node(self, node: ast.AST, scopes: Sequence[ast.AST]) -> None:
        for name, value in bound_by(node):
            is_opened = isinstance(node, ast.withitem)
            # why: what a with block hands out is not the check that the block runs.
            self._bind(scopes, name, None if is_opened else value)
            self.opened.update({(scopes[0], name): value} if is_opened else {})
        if isinstance(node, ast.Call):
            self._bind_call(node)
        for name, value in defaults_of(node) if isinstance(node, ast.Lambda) else ():
            self._bind(scopes, name, value)

    def _bind_function(self, function: Function) -> None:
        inner = (function, *self.scopes[function])
        self._bind_results(function)
        for name, value in defaults_of(function):
            self._bind(inner, name, value)
        if is_test_definition(function) or any(map(is_fixture, function.decorator_list)):
            for part in ast.iter_child_nodes(function.args):
                if isinstance(part, ast.arg):
                    self._bind(inner, part.arg, part)

    def _constants_in(self, node: ast.AST) -> list[str]:
        read = [value for key in self.keys_read(node) for value in self.values[key]]
        return [str(part.value) for part in (node, *read) if isinstance(part, ast.Constant)]

    def _bind_results(self, function: Function) -> None:
        fixtures = [mark for mark in function.decorator_list if isinstance(mark, ast.Call) and is_fixture(mark)]
        options = [pair for mark in fixtures for pair in _passed((), mark)]
        renamed = [name for key, part in options if key == "name" for name in self._constants_in(part)]
        returned = [part for part in ast.walk(function) if isinstance(part, ast.Return | ast.Yield)]
        results = [part.value for part in returned if self.scopes[part][0] is function]
        for name, value in product([function.name, *renamed], [*results, *(value for _, value in options)]):
            self._bind(self.scopes[function], name, value)

    def _bind_call(self, call: ast.Call) -> None:
        called = last_name(call.func)
        if called == "parametrize":
            self._bind_cases(call)
        definition = self.classes.get(called)
        fields = self._fields_filled_by(called)
        for name, value in _passed(fields, call) if fields is not None else ():
            self._bind((definition or self.tree,), f".{name}", value)
        for function in self.functions:
            is_constructor = function.name == "__init__" and self.scopes[function][0] is definition
            if function.name == called or is_constructor:
                for name, value in _passed_to(function, call):
                    self._bind((function,), name, value)

    def _bind_cases(self, mark: ast.Call) -> None:
        marked = [node for node in self.scopes if isinstance(node, DEFINITIONS) and mark in node.decorator_list]
        inside = {part for node in marked or [self.tree] for part in ast.walk(node)}
        for function in self.functions:
            # why: a case also reaches the fixtures that ask for its name.
            if function in inside or any(map(is_fixture, function.decorator_list)):
                for name, value in _case_values(mark, _parameters_of(function)):
                    self._bind((function,), name, value)

    def _fields_filled_by(self, called: str) -> list[str] | None:
        if definition := self.classes.get(called):
            return _fields_of(definition)
        return [] if called.lstrip("_")[:1].isupper() else None

    def _visible(self, name: str, scopes: Sequence[ast.AST]) -> set[Key]:
        reached = [scopes[0], *(scope for scope in scopes[1:] if not isinstance(scope, ast.ClassDef))]
        return next(({(scope, name)} for scope in reached if (scope, name) in self.values), set())

    def keys_read(self, node: ast.AST) -> set[Key]:
        scopes = self.scopes[node]
        if isinstance(node, ast.arg):
            # why: a fixture may come from a base class, whose names are known here only as attributes.
            return self._visible(node.arg, scopes[1:]) or self.attributes.get(f".{node.arg}", set())
        if not isinstance(node, ast.Attribute):
            return self._visible(last_name(node), scopes)
        name = f".{node.attr}"
        found = self.attributes.get(name, set())
        is_own = last_name(node.value) in ("self", "cls")
        return {key for key in found if is_own and key[0] in scopes and key[0] is not self.tree} or found

    def _is_held(self, node: ast.AST, held: set[Key]) -> bool:
        if isinstance(node, ast.alias):
            return node.name in BLOCK_CHECKS
        keys = self.keys_read(node) if isinstance(node, ast.arg | ast.Name | ast.Attribute) else set()
        is_own_name = isinstance(node, ast.Name) and bool(keys)
        if keys & held or (last_name(node) in BLOCK_CHECKS and not is_own_name):
            return True
        parts = [] if isinstance(node, ast.arg | ast.arguments) else list(ast.iter_child_nodes(node))
        if isinstance(node, ast.Attribute) and any(node.attr in fields for fields in self.tuples.values()):
            parts = []
        if isinstance(node, ast.Call):
            parts = [node.func, *([] if self._takes_apart(node) else arguments_of(node))]
        return any(self._is_held(part, held) for part in parts)

    # why: the arguments of these calls are followed to the parameters and fields that receive them.
    def _takes_apart(self, call: ast.Call) -> bool:
        called = last_name(call.func)
        fields = self._fields_filled_by(called)
        if fields is None:
            return any(function.name == called for function in self.functions)
        # why: a named tuple can also be read by position, so it holds what any of its fields holds.
        if called in self.tuples:
            return False
        return len(call.args) <= len(fields) and not _is_unpacked(call)

    def held_checks(self) -> set[ast.AST]:
        held: set[Key] = set()
        waiting = dict(self.values)
        while found := {key for key, values in waiting.items() if any(self._is_held(value, held) for value in values)}:
            held |= found
            waiting = {key: values for key, values in waiting.items() if key not in found}
        blocks = {node: node.context_expr for node in self.scopes if isinstance(node, ast.withitem)}
        # why: a block that is entered through an object built around a check runs that check as well.
        parts = {node: [run, *(arguments_of(run) if isinstance(run, ast.Call) else [])] for node, run in blocks.items()}
        return {node for node, inner in parts.items() if any(self._is_held(part, held) for part in inner)}

    def _called_from(self, functions: set[Function]) -> set[Function]:
        calls = [node for node in self.scopes if isinstance(node, ast.Call) and self.scopes[node][0] in functions]
        called = [node.func for node in calls]
        own = [func for func in called if last_name(getattr(func, "value", func)) in ("self", "cls", last_name(func))]
        keys = {key for func in own for key in self.keys_read(func)}
        return {node for node in self.functions for dot in ("", ".") if (self.scopes[node][0], dot + node.name) in keys}

    # why: a fake raises for a call that must not come, which is set-up; what a test runs itself raises as a check.
    def raised_checks(self) -> set[ast.AST]:
        helpers = checking_helpers(self.tree)
        outer = [node for node in self.functions if not isinstance(self.scopes[node][0], FUNCTIONS)]
        run = {node for node in outer if is_test_definition(node) or node.name in helpers}
        while more := self._called_from(run) - run:
            run |= more
        raised = {node: node.exc for node in self.scopes if isinstance(node, ast.Raise) and self.scopes[node][0] in run}
        return {
            node for node, exc in raised.items() if exc and last_name(getattr(exc, "func", exc)) == "AssertionError"
        }


class _PlainChecks(ast.NodeTransformer):
    def __init__(self, tree: ast.Module) -> None:
        bindings = Bindings(tree)
        self.aliases, self.held, self.raised = check_aliases(tree), bindings.held_checks(), bindings.raised_checks()
        aliases = [node for node in ast.walk(tree) if isinstance(node, ast.alias) and node.asname]
        renamed = [(node.name.rpartition(".")[2], node.asname) for node in aliases]
        self.any_names = {new if name == "ANY" else f"{new}.ANY" for name, new in renamed if name in ("ANY", "mock")}

    def _visit_named(self, node: ast.Name | ast.Attribute) -> ast.AST:
        return ast.Name("ANY", node.ctx) if ast.unparse(node) in self.any_names else self.generic_visit(node)

    visit_Name = visit_Attribute = _visit_named

    def visit_Raise(self, node: ast.Raise) -> ast.AST:
        self.generic_visit(node)
        message = node.exc.args[:1] if isinstance(node.exc, ast.Call) else []
        return ast.Assert(ast.Constant(False), *message) if node in self.raised else node

    # why: a branch that only fails is an assert of the opposite, so its condition is compared as that assert is.
    def visit_If(self, node: ast.If) -> ast.AST:
        self.generic_visit(node)
        match node:
            case ast.If(body=[ast.Assert(test=ast.Constant(value=False)) as failure], orelse=[]):
                return ast.Assert(ast.UnaryOp(ast.Not(), node.test), failure.msg)
        return node

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        if isinstance(node.func, ast.Name):
            node.func.id = self.aliases.get(node.func.id, node.func.id)
        return node

    def visit_withitem(self, node: ast.withitem) -> ast.AST:
        self.generic_visit(node)
        if node in self.held and not is_check(node.context_expr):
            node.context_expr = ast.Call(ast.Name("raises", ast.Load()), [node.context_expr], [])
        return node


class _PlainGenerators(ast.NodeTransformer):
    def __init__(self, tree: ast.Module) -> None:
        self.bindings = Bindings(tree)
        self.helpers = checking_helpers(tree)

    def _runs_a_check(self, value: ast.AST) -> bool:
        calls = (part for part in ast.walk(value) if isinstance(part, ast.Call))
        return isinstance(value, ast.GeneratorExp) and any(
            is_check(call) or last_name(call.func) in self.helpers for call in calls
        )

    def _visit_read(self, node: ast.Name | ast.Attribute) -> ast.AST:
        if isinstance(node.ctx, ast.Load):
            for key in self.bindings.keys_read(node):
                for value in filter(self._runs_a_check, self.bindings.values[key]):
                    return copy.deepcopy(value)
        return self.generic_visit(node)

    visit_Name = visit_Attribute = _visit_read


# why: a check that a name holds is spelled where the name is used, so every rule sees it as a check.
def with_plain_checks(tree: ast.Module) -> ast.Module:
    plain = copy.deepcopy(tree)
    plain = _PlainChecks(plain).visit(plain)
    return _PlainGenerators(plain).visit(plain)
