from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence

from sandbox_executor.entrypoint.check_set_up import (
    EACH,
    Cell,
    Function,
    Path,
    SetUp,
    arguments_of,
    cells,
    cells_bound_by,
    cells_put_in_place,
    is_test_definition,
    names_in,
)
from sandbox_executor.entrypoint.held_checks import (
    asked_of,
    check_aliases,
    checking_helpers,
    compared_places,
    defaults_of,
    fixture_name,
    helper_bindings,
    with_plain_checks,
)
from sandbox_executor.entrypoint.weakened_test_rules import (
    COLLECTION_NAMES,
    CONSTANT_RULE,
    DEFINITIONS,
    FUNCTIONS,
    IMPORTS,
    RESIZE_METHODS,
    STRUCTURE_RULE,
    Mode,
    Read,
    Weakening,
    changed_in_place,
    facts_of,
    sized,
)

_RETURNED = "return"
_IN_PLACE = "[...]"
_OWN_CLASS = ("self", "cls", "type(self)", "self.__class__")
_MAX_PATH = 6
_COMPUTED = "a computed value"
_COMPUTING = (ast.Call, ast.Await, ast.Attribute, ast.Subscript, ast.Compare, ast.comprehension)

Scope = tuple[str, ...]
Value = tuple[str, Scope, set[tuple[str, Path]]]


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
    if isinstance(statement, ast.AugAssign | ast.AnnAssign | ast.Expr):
        return names_in([getattr(statement, "target", statement)])
    return {part.id for part in _head_parts(statement) if isinstance(part, ast.Name) and type(part.ctx) is not ast.Load}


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
    return [method.value for method in methods if method.attr in RESIZE_METHODS]


def _names_set_in_a_function(statement: ast.stmt) -> set[str]:
    if isinstance(statement, (*DEFINITIONS, *IMPORTS)):
        return _changed_names(statement)
    changed = [part for part in _head_parts(statement) if not isinstance(getattr(part, "ctx", ast.Load()), ast.Load)]
    items = [part for part in changed if isinstance(part, ast.Subscript)]
    resized = [part.value for part in items if isinstance(part.ctx, ast.Del) or isinstance(part.slice, ast.Slice)]
    names = {ast.unparse(part) for part in (*changed, *resized, *_resized_by_a_method(statement))}
    names |= {f"{ast.unparse(part)}{_IN_PLACE}" for part in map(changed_in_place, _head_parts(statement)) if part}
    yields = any(isinstance(part, ast.Yield | ast.YieldFrom) for part in ast.walk(statement))
    return names | ({_RETURNED} if yields or isinstance(statement, ast.Return) else set())


def _names_followed(nodes: Iterable[ast.AST]) -> set[tuple[str, Path]]:
    return {(name, ()) for name in names_in(nodes)}


def _cells_set_by(statement: ast.stmt, name: str, path: Path) -> list[Cell]:
    parts = [statement, *_head_parts(statement)]
    if name == _RETURNED:
        results = [part for part in parts if isinstance(part, ast.Return | ast.Yield) and part.value]
        given = [(part.value, path if isinstance(part, ast.Return) else path[1:]) for part in results]
        return [cell for value, inner in given if value for cell in cells(value, inner)]
    return [cell for part in parts for cell in cells_bound_by(part, name.rpartition(".")[2], path)]


def _cases_of(fixture: Function) -> list[ast.AST]:
    options = [option for mark in fixture.decorator_list for option in getattr(mark, "keywords", [])]
    return [case for each in options if each.arg == "params" for case, _ in cells(each.value, (EACH,))]


def _results_of(fixture: ast.AST | None) -> list[ast.AST]:
    body = fixture.body if isinstance(fixture, FUNCTIONS) else []
    parts = [part for each in _scope_statements(body) for part in (each, *_head_parts(each))]
    return [part.value or ast.Constant(None) for part in parts if isinstance(part, ast.Return | ast.Yield)]


def _expected(found: Iterable[Cell], scope: Scope) -> Value:
    texts: list[str] = []
    followed: set[tuple[str, Path]] = set()
    for node, path in found:
        is_computed = any(isinstance(part, _COMPUTING) for part in ast.walk(node))
        texts.append(_COMPUTED if is_computed else ast.unparse(node))
        if path and isinstance(node, ast.Name | ast.Attribute | ast.Call):
            followed.add((f"{ast.unparse(node.func)}()" if isinstance(node, ast.Call) else ast.unparse(node), path))
        elif not is_computed:
            followed |= _names_followed([node])
    return ", ".join(texts) or _COMPUTED, scope, followed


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

    def _receives(self, scope: Scope, name: str) -> bool:
        definition = self.definitions.get(scope)
        arguments = ast.walk(definition.args) if isinstance(definition, FUNCTIONS) else ()
        return any(isinstance(part, ast.arg) and part.arg == name for part in arguments)

    def _binds(self, scope: Scope, name: str) -> bool:
        changes = self.names.get(scope, {}).get(name, [])
        return self._receives(scope, name) or any(not isinstance(part, ast.Expr | ast.Delete) for part in changes)

    def _defaults(self, scope: Scope, name: str) -> list[ast.AST]:
        definition = self.definitions.get(scope)
        named = defaults_of(definition) if isinstance(definition, FUNCTIONS) else []
        return [value for argument, value in named if argument == name]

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
        if holder and read.mode == Mode.EXPECTED:
            yield read
        for owner in self._classes_from(holder, read.scope) if holder else visible:
            yield read._replace(scope=owner, name=name)
            if self._binds(owner, name.removesuffix("()")):
                return

    def _supplied(self, functions: Sequence[ast.FunctionDef | ast.AsyncFunctionDef], read: Read) -> Iterator[Value]:
        for function in functions:
            inner = (*read.scope, function.name)
            if read.mode == Mode.CASES:
                yield ast.unparse(function), inner, _names_followed([function])
            elif read.mode == Mode.LOOP or read.path:
                yield from self.values(read._replace(scope=inner, name=_RETURNED))

    def _size(self, node: ast.AST, scope: Scope) -> Value:
        [size] = sized([node], self.functions)
        return ast.unparse(size), scope, _names_followed([size])

    def _fixture(self, read: Read) -> Scope:
        holders = [*self._classes_from("self", read.scope), ()]
        functions = [(inner, node) for inner, node in self.definitions.items() if isinstance(node, FUNCTIONS)]
        named = [inner for inner, node in functions if inner != read.scope and fixture_name(node) == read.name]
        return next((inner for holder in holders for inner in reversed(named) if inner[:-1] == holder), ())

    # why: a fixture may hand out other rows, but its size and a plain value decide whether a check runs.
    def _handed_out(self, read: Read) -> Iterator[Value]:
        asker = self.definitions.get(read.scope)
        if read.mode != Mode.LOOP or not isinstance(asker, FUNCTIONS) or not self._receives(read.scope, read.name):
            return
        if not is_test_definition(asker) and not fixture_name(asker):
            return
        given, source = self._defaults(read.scope, read.name), read.scope
        if read.name == "request":
            given = _cases_of(asker)
        elif not given:
            source = self._fixture(read)
            given = _results_of(self.definitions.get(source))
        yield from (self._size(asked_of(asker, read.name, value), source) for value in given)

    def _literals_beside(self, read: Read) -> Iterator[Value]:
        for value in self._defaults(read.scope, read.name):
            whole = ast.unparse(value), read.scope, _names_followed([value])
            yield _expected(cells(value, read.path), read.scope) if read.path else whole
        for scope, change in self._statements(read.scope, f"{read.name}{_IN_PLACE}"):
            text, _, followed = _expected(cells_put_in_place(change, read.path), scope)
            yield text if read.path or _COMPUTED in text else ast.unparse(change), scope, followed

    def values(self, read: Read) -> Iterator[Value]:
        name = read.name.removesuffix("()")
        statements = self._statements(read.scope, name)
        if name != read.name:
            yield from self._supplied([node for _, node in statements if isinstance(node, FUNCTIONS)], read)
            return
        defined = any(isinstance(statement, (*DEFINITIONS, *IMPORTS)) for _, statement in statements)
        for scope, statement in statements if not defined else ():
            if scope not in self.function_scopes:
                yield ast.unparse(statement), scope, _names_followed([statement])
            elif read.mode == Mode.LOOP:
                yield self._size(_source_of(statement), scope)
            elif read.mode == Mode.EXPECTED or (scope != read.scope and self.names[read.scope].get(name)):
                yield _expected(_cells_set_by(statement, name, read.path), scope)
        yield from self._handed_out(read)
        is_shared = self._binds(read.scope, name) != (read.scope in self.function_scopes)
        if read.mode == Mode.EXPECTED or (read.mode == Mode.CHECK and is_shared):
            yield from self._literals_beside(read)

    # why: rows that the code under test receives are its input, as a single local that it receives is.
    def is_input(self, scope: Scope, name: str) -> bool:
        definition = self.definitions.get(scope)
        calls = [part for part in ast.walk(definition) if isinstance(part, ast.Call)] if definition else []
        given = [part for call in calls if SetUp().runs_code(call) for part in arguments_of(call)]
        return any(isinstance(part, ast.Name | ast.Attribute) and ast.unparse(part) == name for part in given)


def _source_of(statement: ast.stmt) -> ast.AST:
    if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
        return statement.value.func
    if isinstance(statement, ast.For | ast.AsyncFor):
        return statement.iter
    return getattr(statement, "value", None) or ast.Constant(type(statement).__name__)


def _values_read(scopes: _Scopes, reads: set[Read]) -> set[Read]:
    waiting = {read for read in reads if read.name not in COLLECTION_NAMES}
    found: set[Read] = set()
    while waiting:
        for owner in set(scopes.owners(waiting.pop())) - found:
            values = list(scopes.values(owner))
            if values or owner.scope in scopes.function_scopes:
                found.add(owner)
            followed = {Read(scope, name, owner.mode, path) for _, scope, names in values for name, path in names}
            waiting |= {
                read
                for read in followed
                if not read.path or (len(read.path) <= _MAX_PATH and not scopes.is_input(read.scope, read.name))
            }
    return found


def _value_facts(scopes: _Scopes, reads: Iterable[Read]) -> Counter[Weakening]:
    named = ((".".join(read.scope) or "module", read.name, text) for read in reads for text, *_ in scopes.values(read))
    return Counter(Weakening(scope, CONSTANT_RULE, f"{name}: {text}") for scope, name, text in named)


def _test_scopes(tree: ast.Module) -> list[tuple[str, Sequence[ast.stmt]]]:
    classes = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef) and is_test_definition(node)]
    return [("", tree.body), *((f"{node.name}.", node.body) for node in classes)]


def _definition_counts(tree: ast.Module) -> Counter[str]:
    counts: Counter[str] = Counter()
    for prefix, body in _test_scopes(tree):
        for name, statements in _statements_by_name(body).items():
            if name.startswith(("test", "Test")) or any(is_test_definition(node) for node in statements):
                counts[f"{prefix}{name}"] += len(statements)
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
    on_main, repaired = with_plain_checks(on_main), with_plain_checks(repaired)
    helpers = checking_helpers(on_main)
    functions = frozenset(node.name for node in ast.walk(on_main) if isinstance(node, FUNCTIONS))
    before, after = (facts_of(tree, compared_places(tree, helpers), functions) for tree in (on_main, repaired))
    scopes = _Scopes(on_main, functions)
    reads = _values_read(scopes, before.reads)
    values_before, values_after = _value_facts(scopes, reads), _value_facts(_Scopes(repaired, functions), reads)
    found = [
        *(before.kept - after.kept),
        *(after.capped - before.capped),
        *_defined_again(on_main, repaired, helpers.union(check_aliases(on_main))),
        *((values_before - values_after) + (values_after - values_before)),
    ]
    return list(dict.fromkeys(found))
