from __future__ import annotations

import ast
from collections.abc import Iterable, Iterator, Sequence

from sandbox_executor.entrypoint.check_set_up import (
    EACH,
    Cell,
    Function,
    Path,
    SetUp,
    arguments_of,
    cells,
    is_fixture,
    is_test_definition,
    last_name,
    names_in,
)
from sandbox_executor.entrypoint.held_checks import Bindings, Key, defaults_of
from sandbox_executor.entrypoint.weakened_test_rules import (
    COLLECTION_NAMES,
    DEFINITIONS,
    FUNCTIONS,
    IMPORTS,
    RESIZE_METHODS,
    Mode,
    Read,
    changed_in_place,
    sized,
)

_RETURNED = "return"
_IN_PLACE = "[...]"
_OWN_CLASS = ("self", "cls", "type(self)", "self.__class__")
_ONE_ITEM_METHODS = frozenset({"add", "append", "insert"})
_COMPUTED = "a computed value"
_MAX_PATH = 6
_COMPUTING = (ast.Call, ast.Await, ast.Attribute, ast.Subscript, ast.Compare, ast.comprehension)

Scope = tuple[str, ...]
Value = tuple[str, Scope, set[tuple[str, Path]]]


def sources_of(node: ast.AST, bindings: Bindings, seen: set[Key]) -> Iterator[ast.AST]:
    node = node.value if isinstance(node, ast.Await) else node
    read = node.func if isinstance(node, ast.Call) else node
    keys = bindings.keys_read(read) if isinstance(read, ast.arg | ast.Name | ast.Attribute) else set()
    values = [value for key in keys for value in (*bindings.values[key], bindings.opened.get(key))]
    behind = [value for value in values if value and not isinstance(value, ast.alias)]
    if not behind:
        yield node
    for value in behind if keys - seen else ():
        seen |= keys
        yield from sources_of(value, bindings, seen)


def _scope_statements(body: Iterable[ast.AST]) -> Iterator[ast.stmt]:
    for node in body:
        if isinstance(node, ast.stmt):
            yield node
        if not isinstance(node, (*DEFINITIONS, ast.Lambda)):
            yield from _scope_statements(ast.iter_child_nodes(node))


def _head_parts(node: ast.AST) -> list[ast.AST]:
    heads = [child for child in ast.iter_child_nodes(node) if not isinstance(child, ast.stmt | ast.Lambda)]
    return heads + [part for head in heads for part in _head_parts(head)]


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


def statements_by_name(body: Sequence[ast.stmt]) -> dict[str, list[ast.stmt]]:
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


def _paths_to(name: str, target: ast.AST) -> Iterator[Path]:
    if last_name(target) == name:
        yield ()
    for place, part in enumerate(target.elts) if isinstance(target, ast.List | ast.Tuple) else ():
        yield from ((place, *path) for path in _paths_to(name, part))


def cells_bound_by(node: ast.AST, name: str, path: Path) -> Iterator[Cell]:
    is_loop = isinstance(node, ast.For | ast.AsyncFor | ast.comprehension)
    value = getattr(node, "iter" if is_loop else "value", None)
    if isinstance(node, ast.AugAssign):
        value = ast.BinOp(ast.Constant(...), node.op, node.value)
    targets = getattr(node, "targets", [node.target] if hasattr(node, "target") else [])
    start = (EACH,) if is_loop else ()
    if value:
        found = (place for target in targets for place in _paths_to(name, target))
        yield from (cell for place in found for cell in cells(value, (*start, *place, *path)))


def _cells_set_by(statement: ast.stmt, name: str, path: Path) -> list[Cell]:
    parts = [statement, *_head_parts(statement)]
    if name == _RETURNED:
        results = [part for part in parts if isinstance(part, ast.Return | ast.Yield) and part.value]
        given = [(part.value, path if isinstance(part, ast.Return) else path[1:]) for part in results]
        return [cell for value, inner in given if value for cell in cells(value, inner)]
    return [cell for part in parts for cell in cells_bound_by(part, name.rpartition(".")[2], path)]


def _cells_put_in_place(node: ast.AST, path: Path) -> Iterator[Cell]:
    call = getattr(node, "value", None)
    if isinstance(node, ast.Expr) and isinstance(call, ast.Call):
        is_one = last_name(call.func) in _ONE_ITEM_METHODS
        for given in call.args[-1:] if is_one else arguments_of(call):
            yield from cells(given, path[1:] if is_one else path)
    elif call:
        yield from cells(call, path[1:])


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
        if isinstance(node, ast.Call) or (path and isinstance(node, ast.Name | ast.Attribute)):
            followed.add((f"{ast.unparse(node.func)}()" if isinstance(node, ast.Call) else ast.unparse(node), path))
        elif not is_computed:
            followed |= _names_followed([node])
    return ", ".join(texts) or _COMPUTED, scope, followed


def fixture_name(function: Function) -> str:
    for mark in filter(is_fixture, function.decorator_list):
        named = [each.value for each in getattr(mark, "keywords", []) if each.arg == "name"]
        return str(named[0].value) if named and isinstance(named[0], ast.Constant) else function.name
    return ""


# why: a branch asks a row only whether there is one, so a repair may add a key to a row that no loop goes over.
def asked_of(asker: Function, name: str, value: ast.AST) -> ast.AST:
    loops = [node.iter for node in ast.walk(asker) if isinstance(node, ast.For | ast.AsyncFor | ast.comprehension)]
    if isinstance(value, ast.Dict) and is_test_definition(asker) and name not in names_in(loops):
        return ast.Dict(value.keys[:1], value.values[:1])
    return value


class Scopes:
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
            elif read.mode != Mode.CHECK:
                for text, scope, followed in self.values(read._replace(scope=inner, name=_RETURNED)):
                    is_expected = read.mode == Mode.EXPECTED
                    inputs = {each for each in followed if is_expected and self.is_input(scope, each[0])}
                    yield text, scope, followed - inputs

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
            text, _, followed = _expected(_cells_put_in_place(change, read.path), scope)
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

    def values_read(self, reads: Iterable[Read]) -> set[Read]:
        waiting = {read for read in reads if read.name not in COLLECTION_NAMES}
        found: set[Read] = set()
        while waiting:
            for owner in set(self.owners(waiting.pop())) - found:
                values = list(self.values(owner))
                if values or owner.scope in self.function_scopes:
                    found.add(owner)
                followed = {Read(scope, name, owner.mode, path) for _, scope, names in values for name, path in names}
                near = [read for read in followed if len(read.path) <= _MAX_PATH]
                waiting |= {read for read in near if not (read.path and self.is_input(read.scope, read.name))}
        return found


def _source_of(statement: ast.stmt) -> ast.AST:
    if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
        return statement.value.func
    if isinstance(statement, ast.For | ast.AsyncFor):
        return statement.iter
    return getattr(statement, "value", None) or ast.Constant(type(statement).__name__)
