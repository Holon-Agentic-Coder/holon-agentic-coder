from __future__ import annotations

import ast
import builtins
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from typing import NamedTuple

from sandbox_executor.entrypoint.check_set_up import (
    BUILDING_CALLS,
    CLASS_NAME,
    PLAIN_CLASSES,
    Function,
    SetUp,
    arguments_of,
    compared_sides,
    is_check,
    is_fixture,
    is_test_definition,
    last_name,
    names_in,
    set_up_of,
)
from sandbox_executor.entrypoint.held_checks import (
    Bindings,
    check_aliases,
    checking_helpers,
    compared_places,
    with_plain_checks,
)
from sandbox_executor.entrypoint.weakened_test_rules import (
    CONSTANT_RULE,
    DEFINITIONS,
    FUNCTIONS,
    STRUCTURE_RULE,
    Places,
    Read,
    changed_in_place,
    compared_parts,
    facts_of,
)
from sandbox_executor.entrypoint.widened_test_guard import Scopes, sources_of, statements_by_name
from sandbox_executor.out_of_touch_set_evidence import Weakening

_EMPTY = frozenset({"()", "[]", "{}", "dict()", "list()", "set()", "tuple()"})
_PATCH_CALLS = frozenset({"setattr", "patch", "object"})


def _bound_names(node: ast.AST) -> set[str]:
    if isinstance(node, DEFINITIONS):
        return {node.name}
    if isinstance(node, ast.alias):
        return {(node.asname or node.name).split(".")[0]}
    if isinstance(node, ast.Call) and last_name(node.func) in _PATCH_CALLS:
        return {str(part.value).rpartition(".")[2] for part in node.args if isinstance(part, ast.Constant)}
    stored = isinstance(node, ast.Name | ast.Attribute) and not isinstance(node.ctx, ast.Load)
    return {last_name(node)} if stored else set()


def _helper_bindings(tree: ast.Module, helpers: frozenset[str]) -> Counter[str]:
    counts: Counter[str] = Counter()
    for parent in ast.walk(tree):
        in_class = isinstance(parent, ast.ClassDef) and not is_test_definition(parent)
        for child in ast.iter_child_nodes(parent):
            prefix = f"{parent.name}." if in_class and isinstance(child, FUNCTIONS) else ""
            counts.update(f"{prefix}{name}" for name in _bound_names(child) & helpers)
    return counts


def _imports_run_by_checks(bindings: Bindings, places: Places) -> set[str]:
    imported = {name for node in bindings.scopes if isinstance(node, ast.alias) for name in _bound_names(node)}
    checked: list[ast.AST] = []
    for node in bindings.scopes:
        checked += [side for part in compared_parts(node, places) for side in compared_sides(part)]
        if isinstance(node, ast.With | ast.AsyncWith) and any(is_check(item.context_expr) for item in node.items):
            checked += ast.walk(node)
    made = [part for side in checked for part in sources_of(side, bindings, set())]
    return imported & names_in(part.func for part in made if isinstance(part, ast.Call))


# why: a definition with the name of an imported function lets a check pass without the code under test.
def _definitions(bindings: Bindings) -> Counter[str]:
    parts = [node for node, scopes in bindings.scopes.items() if not isinstance(scopes[0], ast.ClassDef)]
    defined = [node for node in parts if isinstance(node, (*DEFINITIONS, ast.Name))]
    return Counter(name for node in defined for name in _bound_names(node))


def _test_scopes(tree: ast.Module) -> list[tuple[str, Sequence[ast.stmt]]]:
    classes = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef) and is_test_definition(node)]
    return [("", tree.body), *((f"{node.name}.", node.body) for node in classes)]


def _definition_counts(tree: ast.Module) -> Counter[str]:
    counts: Counter[str] = Counter()
    for prefix, body in _test_scopes(tree):
        for name, statements in statements_by_name(body).items():
            if name.startswith(("test", "Test")) or any(is_test_definition(node) for node in statements):
                counts[f"{prefix}{name}"] += len(statements)
    return counts


def _defined_again(
    on_main: ast.Module, repaired: ast.Module, helpers: frozenset[str], stubs: Iterable[str]
) -> list[Weakening]:
    before, after = _definition_counts(on_main), _definition_counts(repaired)
    tests = [name for name, count in before.items() if after[name] > count]
    bound_before, bound_after = _helper_bindings(on_main, helpers), _helper_bindings(repaired, helpers)
    # why: a class that only the repair adds may have a method with the name of a helper; it replaces nothing.
    replaced = [name for name in bound_after if name in bound_before or "." not in name]
    rebound = [name for name in replaced if bound_after[name] > bound_before[name]]
    return [Weakening(name, STRUCTURE_RULE, "") for name in (*tests, *rebound, *stubs)]


def _module_set_up(tree: ast.Module) -> SetUp:
    nodes = list(ast.walk(tree))
    classes = frozenset(node.name for node in nodes if isinstance(node, ast.ClassDef))
    seed = SetUp(fixed=frozenset(dir(builtins)), objects=frozenset({"@tmp_path", "@monkeypatch"}), classes=classes)
    setup = set_up_of(tree, seed)
    fixtures = [node for node in nodes if isinstance(node, FUNCTIONS) and any(map(is_fixture, node.decorator_list))]
    defined = Counter(fixture.name for fixture in fixtures)
    for fixture in fixtures:
        if defined[fixture.name] == 1:
            results = [part.value for part in ast.walk(fixture) if isinstance(part, ast.Return | ast.Yield)]
            key = f"@{fixture.name}"
            inner = set_up_of(fixture, setup).binding(key, results)
            setup = SetUp(*(names | (added & {key}) for names, added in zip(setup, inner, strict=True)))
    return setup


def _is_empty(value: ast.AST) -> bool:
    if isinstance(value, ast.Constant):
        return not value.value
    return ast.unparse(value) in _EMPTY


def _values_set_by(node: ast.AST) -> Iterator[tuple[ast.AST, ast.AST]]:
    if isinstance(node, ast.Call) and (changed := changed_in_place(node)):
        yield changed, ast.Tuple(arguments_of(node))
    value = getattr(node, "iter" if isinstance(node, ast.For | ast.AsyncFor) else "value", None)
    value = ast.Tuple([]) if isinstance(node, ast.Delete) else value
    if value is None:
        return
    targets = getattr(node, "targets", [getattr(node, "target", None)])
    for part in (part for target in targets if target for part in ast.walk(target)):
        if isinstance(getattr(part, "ctx", None), ast.Store | ast.Del):
            yield changed_in_place(part) or part, value


def _is_plain_call(call: ast.Call) -> bool:
    names = PLAIN_CLASSES.difference(dir(builtins)) if isinstance(call.func, ast.Attribute) else PLAIN_CLASSES
    return last_name(call.func) in BUILDING_CALLS.union(names)


def _is_object(node: ast.AST, bindings: Bindings) -> bool:
    made = list(sources_of(node, bindings, set()))
    calls = [part for part in made if isinstance(part, ast.Call)]
    is_library = any(isinstance(call.func, ast.Attribute) and not SetUp().runs_code(call) for call in calls)
    return len(calls) == len(made) > 0 and not any(map(_is_plain_call, calls)) and not is_library


# why: an object under test may be filled in the set-up before a builtin such as len reads it.
def _objects_in(bindings: Bindings) -> set[ast.AST]:
    names = [node for node in bindings.scopes if isinstance(node, ast.Name | ast.Attribute)]
    received = {(node, name) for node in bindings.functions for name in _received_by(node)}
    return {node for node in names if not bindings.keys_read(node) & received and _is_object(node, bindings)}


def _received_by(function: Function) -> set[str]:
    return {part.arg for part in ast.walk(function.args) if isinstance(part, ast.arg)}


def _place(node: ast.AST) -> tuple[int, int]:
    return getattr(node, "lineno", 0), getattr(node, "col_offset", 0)


class _Write(NamedTuple):
    target: ast.AST
    value: ast.AST
    by: ast.AST
    setup: SetUp

    def is_written(self, value: ast.AST) -> bool:
        if isinstance(value, ast.Call) and CLASS_NAME.match(last_name(value.func)):
            return all(map(self.is_written, arguments_of(value)))
        return _is_empty(value) or self.setup.is_made_of(value, self.setup.fixed | self.setup.given)

    def ways(self) -> Iterator[str]:
        choices = [side for side in compared_sides(self.value) if isinstance(side, ast.BoolOp | ast.IfExp)]
        branches = [part for side in choices for part in ast.iter_child_nodes(side) if isinstance(part, ast.expr)]
        if self.is_written(self.value):
            yield "set to a written-out value"
            if not _is_empty(self.value):
                yield "built from written-out values" if isinstance(self.value, ast.Call) else "filled"
        elif ast.unparse(self.target) in names_in([self.value]):
            yield "set from what it holds"
        elif any(map(self.is_written, branches)):
            yield "set to a written-out value in a fallback or branch"


class _Body:
    def __init__(self, function: Function, places: Places, setup: SetUp) -> None:
        self.function, self.setup = function, set_up_of(function, setup)
        self.nodes = list(ast.walk(function))
        nested = [node for node in self.nodes[1:] if isinstance(node, (*FUNCTIONS, ast.Lambda))]
        self.nested = {part for node in nested for part in ast.walk(node)}
        self.parts = [part for node in self.nodes for part in compared_parts(node, places)]
        self.sides = {side for part in self.parts for side in compared_sides(part)}
        self.writes = [_Write(*pair, node, self.setup) for node in self.nodes for pair in _values_set_by(node)]

    def compared(self) -> dict[str, ast.AST]:
        holders = {side.value for side in self.sides if isinstance(side, ast.Attribute)}
        return {ast.unparse(side): side for side in self.sides - holders if isinstance(side, ast.Name | ast.Attribute)}

    def writes_to(self, name: str) -> list[_Write]:
        # why: a new object in a name also replaces every attribute that is read from that name.
        bound = [write for write in self.writes if isinstance(getattr(write.target, "ctx", None), ast.Store)]
        holders = [write for write in bound if name.startswith(f"{ast.unparse(write.target)}.")]
        return [write for write in self.writes if ast.unparse(write.target) == name] + holders

    def _uses(self, name: str) -> list[tuple[int, int]]:
        own = [write.target for write in self.writes if not write.setup.is_object(write.target)]
        own += [write.value for write in self.writes_to(name)]
        skipped = self.sides.union(part for node in own for part in ast.walk(node))
        read = [node for node in self.nodes if isinstance(getattr(node, "ctx", None), ast.Load) and node not in skipped]
        named = [(ast.unparse(node), node) for node in read if isinstance(node, ast.Name | ast.Attribute)]
        holders = {name, *(name[:end] for end, sign in enumerate(name) if sign == ".")} - {"self", "cls"}
        return sorted(_place(node) for text, node in named if text in holders)

    def _is_recorder(self, name: str) -> bool:
        called = {node.func for node in self.nodes if isinstance(node, ast.Call)}
        handed_on = [node for node in self.nodes if isinstance(node, ast.Attribute) and node not in called]
        filled = {changed_in_place(ast.Call(node, [], [])) for node in handed_on} - {None}
        filled |= {write.target for write in self.writes if write.by in self.nested}
        return name in {ast.unparse(node) for node in filled if node}

    def _is_compared_with_code(self, name: str) -> bool:
        compares = [node for part in self.parts for node in ast.walk(part) if isinstance(node, ast.Compare)]
        pairs = [(node.left, side) for node in compares for side in node.comparators]
        others = [other for pair in pairs for side, other in (pair, pair[::-1]) if name in names_in([side])]
        names = self.setup.fixed | self.setup.given
        return bool(others) and not any(self.setup.is_made_of(other, names) for other in others)

    def is_input(self, name: str, shared: list[_Write]) -> bool:
        uses = self._uses(name)
        if not uses or self._is_recorder(name) or any(_is_empty(write.value) for write in shared):
            return False
        if name.partition(".")[0] in _received_by(self.function) - {"self", "cls"}:
            return True
        early = [write for write in self.writes_to(name) if _place(write.target) < uses[0]]
        filled = [write.is_written(write.value) for write in (*early, *shared) if not _is_empty(write.value)]
        return any(filled) or (bool(filled) and self._is_compared_with_code(name))

    # why: until the test hands a name on it is input, but what is written over it later replaces the result.
    def is_set_up(self, write: _Write, name: str, is_input: bool) -> bool:
        if isinstance(write.by, ast.Call) and self.setup.is_object(write.target):
            return True
        uses = self._uses(name)
        if write.by in self.nested or not uses or _place(write.target) > uses[0]:
            return False
        called = [node.func for node in self.nodes if isinstance(node, ast.Call)]
        run = {ast.unparse(func.value) for func in called if isinstance(func, ast.Attribute)}
        return is_input or (self.setup.is_object(write.value) and ast.unparse(write.target) in run)


class _Results:
    def __init__(self, bindings: Bindings, places: Places, setup: SetUp) -> None:
        self.bindings = bindings
        self.bodies: dict[ast.AST, _Body] = {node: _Body(node, places, setup) for node in bindings.functions}
        self.shared: dict[tuple[ast.AST, str], list[_Write]] = {}
        for node, scopes in bindings.scopes.items():
            body = next((body for scope in scopes if (body := self.bodies.get(scope))), None)
            for target, value in _values_set_by(node):
                write = _Write(target, value, node, body.setup if body else setup)
                in_class = [scopes[0]] if isinstance(target, ast.Name) else []
                for owner in self._classes_of(target.value) if isinstance(target, ast.Attribute) else in_class:
                    self.shared.setdefault((owner, last_name(target)), []).append(write)

    def _classes_of(self, holder: ast.AST) -> list[ast.ClassDef]:
        if last_name(holder) in ("self", "cls"):
            return [scope for scope in self.bindings.scopes[holder] if isinstance(scope, ast.ClassDef)][:1]
        made = [part.func for part in sources_of(holder, self.bindings, set()) if isinstance(part, ast.Call)]
        classes = self.bindings.classes
        return [classes[last_name(node)] for node in (holder, *made) if last_name(node) in classes]

    def _shared_with(self, body: _Body, side: ast.AST | None) -> list[_Write]:
        if not isinstance(side, ast.Attribute):
            return []
        owners = self._classes_of(side.value)
        for owner in owners:
            bases = [self.bindings.classes.get(last_name(base)) for base in owner.bases]
            owners += [base for base in bases if base and base not in owners]
        found = [write for owner in owners for write in self.shared.get((owner, side.attr), [])]
        return [write for write in found if write.by not in body.nodes]

    def _named(self) -> Iterator[tuple[str, _Body]]:
        for node, body in self.bodies.items():
            outer = [scope for scope in (node, *self.bindings.scopes[node]) if isinstance(scope, DEFINITIONS)]
            yield ".".join(scope.name for scope in reversed(outer)), body

    def compared(self) -> dict[tuple[str, str], bool]:
        sides = [(test, body, *pair) for test, body in self._named() for pair in body.compared().items()]
        return {(test, name): body.is_input(name, self._shared_with(body, side)) for test, body, name, side in sides}

    def replaced(self, compared: dict[tuple[str, str], bool]) -> Counter[Weakening]:
        found: Counter[Weakening] = Counter()
        for test, body in self._named():
            sides = body.compared()
            for name, is_input in ((name, is_input) for (owner, name), is_input in compared.items() if owner == test):
                writes = [write for write in body.writes_to(name) if not body.is_set_up(write, name, is_input)]
                writes += [] if is_input else self._shared_with(body, sides.get(name))
                ways = [way for write in writes for way in write.ways()]
                found.update(Weakening(test, CONSTANT_RULE, f"{name}: {way}") for way in ways)
        return found


def weakenings(on_main: ast.Module, repaired: ast.Module) -> list[Weakening]:
    on_main, repaired = with_plain_checks(on_main), with_plain_checks(repaired)
    helpers = checking_helpers(on_main)
    functions = frozenset(node.name for node in ast.walk(on_main) if isinstance(node, FUNCTIONS))
    names = Bindings(on_main), Bindings(repaired)
    objects, setups = [*map(_objects_in, names)], (_module_set_up(on_main), _module_set_up(repaired))
    places = compared_places(on_main, helpers, objects[0])
    before = facts_of(on_main, places, functions, setups[0], objects[0])
    after = facts_of(repaired, compared_places(repaired, helpers, objects[1]), functions, setups[1], objects[1])
    stubs = _imports_run_by_checks(names[0], places) & {*(_definitions(names[1]) - _definitions(names[0]))}
    results, held = (_Results(each, places, setup) for each, setup in zip(names, setups, strict=True))
    compared = results.compared()
    found = [
        *(before.kept - after.kept),
        *(after.capped - before.capped),
        *(block for block, parts in before.blocks.items() if after.blocks.get(block, parts) - parts),
        *_defined_again(on_main, repaired, helpers.union(check_aliases(on_main)), sorted(stubs)),
        *_changed_values(on_main, repaired, functions, before.reads),
        *(held.replaced(compared) - results.replaced(compared)),
    ]
    return list(dict.fromkeys(found))


def _value_facts(scopes: Scopes, reads: Iterable[Read]) -> Counter[Weakening]:
    named = ((".".join(read.scope) or "module", read.name, text) for read in reads for text, *_ in scopes.values(read))
    return Counter(Weakening(scope, CONSTANT_RULE, f"{name}: {text}") for scope, name, text in named)


def _changed_values(
    on_main: ast.Module, repaired: ast.Module, functions: frozenset[str], reads: set[Read]
) -> Counter[Weakening]:
    scopes = Scopes(on_main, functions)
    followed = scopes.values_read(reads)
    before, after = _value_facts(scopes, followed), _value_facts(Scopes(repaired, functions), followed)
    return (before - after) + (after - before)
