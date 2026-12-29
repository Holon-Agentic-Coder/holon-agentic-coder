from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence

from sandbox_executor.entrypoint.base_snapshot import _merge_base
from sandbox_executor.entrypoint.check_set_up import check_aliases, is_check, last_name, names_in, with_plain_checks
from sandbox_executor.entrypoint.weakened_test_rules import (
    COLLECTION_NAMES,
    CONSTANT_RULE,
    DEFINITIONS,
    FUNCTIONS,
    IMPORTS,
    RESIZE_METHODS,
    STRUCTURE_RULE,
    Mode,
    Places,
    Read,
    Weakening,
    changed_in_place,
    facts_of,
    is_test_definition,
    only_compared,
    sized,
)
from sandbox_executor.env_resolve import env_value
from sandbox_executor.out_of_touch_set_evidence import (
    UncheckableTestError,
    parsed_test,
    repaired_source,
    source_on_main,
    widened_test_files,
)

_VIOLATION = "weakened_test_violation"
_MAX_NAMED_WEAKENINGS = 5
_MAX_DETAIL_CHARS = 160
_PATCH_CALLS = frozenset({"setattr", "patch", "object"})
_RETURNED = "return"
_IN_PLACE = "[...]"
_OWN_CLASS = ("self", "cls", "type(self)", "self.__class__")
_COMPUTED = (ast.Call, ast.Await, ast.Attribute, ast.Subscript, ast.Compare, ast.comprehension)

Scope = tuple[str, ...]
Value = tuple[str, Scope, list[ast.AST]]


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

    def _defaults(self, scope: Scope, name: str) -> list[ast.expr]:
        definition = self.definitions.get(scope)
        if not isinstance(definition, FUNCTIONS):
            return []
        given = definition.args
        named = list(zip(reversed([*given.posonlyargs, *given.args]), reversed(given.defaults), strict=False))
        named += [(part, value) for part, value in zip(given.kwonlyargs, given.kw_defaults, strict=True) if value]
        return [value for part, value in named if part.arg == name]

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

    def _supplied(self, functions: Sequence[ast.FunctionDef | ast.AsyncFunctionDef], read: Read) -> Iterator[Value]:
        for function in functions:
            inner = (*read.scope, function.name)
            if read.mode == Mode.CASES:
                yield ast.unparse(function), inner, [function]
            elif read.mode == Mode.LOOP:
                yield from self.values(Read(inner, _RETURNED, Mode.LOOP))

    def _literals_beside(self, scope: Scope, name: str) -> Iterator[Value]:
        yield from ((ast.unparse(value), scope, [value]) for value in self._defaults(scope, name))
        yield from (_expected(change, inner) for inner, change in self._statements(scope, f"{name}{_IN_PLACE}"))

    def values(self, read: Read) -> Iterator[Value]:
        name = read.name.removesuffix("()")
        statements = self._statements(read.scope, name)
        if name != read.name:
            yield from self._supplied([node for _, node in statements if isinstance(node, FUNCTIONS)], read)
            return
        defined = any(isinstance(statement, (*DEFINITIONS, *IMPORTS)) for _, statement in statements)
        for scope, statement in statements if not defined else ():
            if scope not in self.function_scopes:
                yield ast.unparse(statement), scope, [statement]
            elif read.mode == Mode.LOOP:
                [size] = sized([_source_of(statement)], self.functions)
                yield ast.unparse(size), scope, [size]
            elif read.mode == Mode.EXPECTED or (scope != read.scope and self.names[read.scope].get(name)):
                yield _expected(statement, scope)
        is_shared = self._binds(read.scope, name) != (read.scope in self.function_scopes)
        if read.mode == Mode.EXPECTED or (read.mode == Mode.CHECK and is_shared):
            yield from self._literals_beside(read.scope, name)


def _source_of(statement: ast.stmt) -> ast.AST:
    if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
        return statement.value.func
    if isinstance(statement, ast.For | ast.AsyncFor):
        return statement.iter
    return getattr(statement, "value", None) or ast.Constant(type(statement).__name__)


def _expected(statement: ast.stmt, scope: Scope) -> Value:
    node = getattr(statement, "value", None)
    values = [*node.args, *node.keywords] if isinstance(statement, ast.Expr) and isinstance(node, ast.Call) else [node]
    literal = all(each and not any(isinstance(part, _COMPUTED) for part in ast.walk(each)) for each in values)
    return (ast.unparse(statement), scope, [statement]) if literal else ("a computed value", scope, [])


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


# why: imported helpers are not covered: set-up helpers assert too, so freezing their calls would refuse set-up repairs.
def checking_helpers(tree: ast.Module) -> frozenset[str]:
    functions = [node for node in ast.walk(tree) if isinstance(node, FUNCTIONS) and not is_test_definition(node)]
    parts = [(function.name, list(ast.walk(function))) for function in functions]
    calls = [(name, {last_name(part.func) for part in inner if isinstance(part, ast.Call)}) for name, inner in parts]
    helpers = {name for name, inner in parts if any(map(is_check, inner))}
    while callers := {name for name, called in calls if name not in helpers and called & helpers}:
        helpers |= callers
    return frozenset(helpers)


def _compared_places(tree: ast.Module, helpers: frozenset[str]) -> Places:
    functions = [node for node in ast.walk(tree) if isinstance(node, FUNCTIONS) and node.name in helpers]
    places: Places = {name: set() for name in helpers}
    before: Places = {}
    while places != before:
        before = {name: set(found) for name, found in places.items()}
        for function in functions:
            names = [part.arg for part in (*function.args.posonlyargs, *function.args.args)]
            given = names[1:] if names[:1] in (["self"], ["cls"]) else names
            compared = only_compared(function, places)
            places[function.name] |= compared | {place for place, name in enumerate(given) if name in compared}
    return places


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
    on_main, repaired = with_plain_checks(on_main), with_plain_checks(repaired)
    helpers = checking_helpers(on_main)
    functions = frozenset(node.name for node in ast.walk(on_main) if isinstance(node, FUNCTIONS))
    before, after = (facts_of(tree, _compared_places(tree, helpers), functions) for tree in (on_main, repaired))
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
