from __future__ import annotations

import ast
import builtins
import collections
import copy
import logging
import subprocess
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from typing import NamedTuple

from sandbox_executor.entrypoint.base_snapshot import RerunResult
from sandbox_executor.entrypoint.review_loop_commit_status import parse_porcelain_z_paths
from sandbox_executor.entrypoint.test_failure_classify import (
    BaseSnapshot,
    _merge_base,
    base_check_of,
    file_of_test_node,
)
from sandbox_executor.env_resolve import env_value
from sandbox_executor.git import run_git
from sandbox_executor.out_of_touch_set_evidence import (
    collect_requests,
    is_test_file_path,
    is_unchanged_since,
    remove_contradicting_test_proof,
    write_contradicting_test_proof,
)
from sandbox_executor.review_report_dispositions import FindingDisposition
from sandbox_executor.touch_set import TouchSet, out_of_set_files

logger = logging.getLogger(__name__)

MAX_PROVEN_FILES = 5
_TESTS_FAILED = 1
_RUN_INTERRUPTED = 2
_CHECK_CALLS = frozenset({"raises", "warns", "deprecated_call", "fail"})
_BUILTIN_CALLS = frozenset({*dir(builtins), "approx"})
_BUILTIN_METHODS = frozenset(name for kind in (str, list, dict, set) for name in dir(kind)) | {"approx"}
_LIBRARY_ROOTS = ("asyncio.", "re.", "pytest.approx")
_PURE_BUILTINS = (bool, bytes, dict, float, frozenset, int, len, list, max, min, range, set, sorted, str, tuple, zip)
_PLAIN_CALLS = frozenset(builtin.__name__ for builtin in _PURE_BUILTINS) | {"approx"}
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


def names_outside_calls(node: ast.AST) -> Iterator[str]:
    yield from (part.id for part in _outside_calls(node) if isinstance(part, ast.Name))


def is_check(node: ast.AST) -> bool:
    if isinstance(node, ast.Assert):
        return True
    if not isinstance(node, ast.Call):
        return False
    called = last_name(node.func)
    return called in _CHECK_CALLS or called.lstrip("_").startswith("assert")


def is_fixture(decorator: ast.expr) -> bool:
    return last_name(decorator.func if isinstance(decorator, ast.Call) else decorator) == "fixture"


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


def called_names(node: ast.AST) -> Iterator[str]:
    if isinstance(node, ast.Call):
        yield last_name(node.func)
    # why: the arguments of the code under test are set-up data, but a builtin such as list only wraps the real call.
    parts = [node.func] if isinstance(node, ast.Call) and SetUp().runs_code(node) else ast.iter_child_nodes(node)
    for part in parts:
        yield from called_names(part)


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


def _case_names(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    marks = [mark for mark in function.decorator_list if isinstance(mark, ast.Call) and mark.args]
    # why: an indirect case goes through a fixture, which may run the code under test on it.
    direct = [mark for mark in marks if all(keyword.arg != "indirect" for keyword in mark.keywords)]
    listed = [part for mark in direct if last_name(mark.func) == "parametrize" for part in ast.walk(mark.args[0])]
    return " ".join(str(part.value) for part in listed if isinstance(part, ast.Constant)).replace(",", " ").split()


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


class _WithoutArguments(ast.NodeTransformer):
    def __init__(self, setup: SetUp) -> None:
        self.setup = setup

    def visit_Call(self, node: ast.Call) -> ast.AST:
        return ast.Call(self.visit(node.func), [], []) if self.setup.runs_code(node) else self.generic_visit(node)


class _WithoutInputs(_WithoutArguments):
    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        sides = [node.left, *node.comparators]
        results = [side for side in sides if not self.setup.is_made_of(side, self.setup.fixed)]
        # why: next to a second side that may be the result a call may build the expected value.
        if len(results) == 1:
            node.left, *node.comparators = [_WithoutArguments(self.setup).visit(side) for side in sides]
        return node

    def visit_Call(self, node: ast.Call) -> ast.AST:
        if not self.setup.runs_code(node):
            return self.generic_visit(node)
        return ast.Call(node.func, [], []) if self.setup.takes_only_inputs(node) else node


def without_inputs(check: ast.AST, setup: SetUp) -> ast.AST:
    return _WithoutInputs(setup).visit(copy.deepcopy(check)) if isinstance(check, ast.Assert) else check


def _named_files(
    repo_dir: str, touch_set: TouchSet, dispositions: Iterable[FindingDisposition], failed_tests: Iterable[str]
) -> list[str]:
    request = collect_requests(dispositions)
    status = run_git(["status", "--porcelain", "-z", "--untracked-files=all"], cwd=repo_dir, check=False)
    # why: a file that cannot be imported is reported by its path alone, without the id of a test.
    named = [*(file_of_test_node(test) or test for test in failed_tests), *(request.paths if request else ())]
    refused = out_of_set_files(touch_set, [*named, *parse_porcelain_z_paths(status.stdout or "")])
    return [path for path in dict.fromkeys(refused) if is_test_file_path(path)]


def _ran_a_test(run: RerunResult) -> bool:
    records = run.records
    return records is not None and records.readable and not records.ended_early and records.tests > records.skipped


def _cannot_be_collected(run: RerunResult) -> bool:
    records = run.records
    if run.exit_code != _RUN_INTERRUPTED or records is None or not records.readable or not records.records:
        return False
    return all(record.outcome == "error" and record.phase == "collect" for record in records.records)


def _passes_on_main_and_fails_at_head(repo_dir: str, target_branch: str, head_sha: str, path: str) -> bool:
    on_main = BaseSnapshot(repo_dir, target_branch, records=True)((path,))
    if base_check_of(on_main) != "passed" or not _ran_a_test(on_main):
        return False
    # why: the merge base of HEAD and its own commit is that commit, so this measures the committed branch head.
    at_head = BaseSnapshot(repo_dir, head_sha, records=True)((path,))
    if not at_head.ran:
        return False
    # why: the file passed on main, so an error in its import, set-up or teardown comes from the branch as well.
    return _cannot_be_collected(at_head) or (at_head.exit_code == _TESTS_FAILED and _ran_a_test(at_head))


def _prove(repo_dir: str, iteration: int, candidates: Sequence[str]) -> None:
    target_branch = env_value("HOLON_TARGET_BRANCH") or "main"
    merge_base = _merge_base(repo_dir, target_branch)
    head = run_git(["rev-parse", "HEAD"], cwd=repo_dir, check=False)
    head_sha = head.stdout.strip()
    if merge_base is None or head.returncode != 0 or not head_sha:
        return
    unchanged = [path for path in candidates if is_unchanged_since(repo_dir, merge_base, path)][:MAX_PROVEN_FILES]
    proven = [path for path in unchanged if _passes_on_main_and_fails_at_head(repo_dir, target_branch, head_sha, path)]
    if proven:
        logger.info("Resolver: %s pass(es) on main and fail(s) with the branch.", ", ".join(proven))
        write_contradicting_test_proof(repo_dir, iteration, head_sha, proven)


def record_contradicting_tests(
    repo_dir: str,
    iteration: int,
    touch_set_paths: Sequence[str],
    dispositions: Iterable[FindingDisposition],
    failed_tests: Iterable[str],
) -> None:
    try:
        # why: only the runs below may prove a file, so whatever the agent left at this path is dropped first.
        remove_contradicting_test_proof(repo_dir)
        touch_set = TouchSet.from_row(list(touch_set_paths))
        if touch_set is None or not touch_set.entries:
            return
        if candidates := _named_files(repo_dir, touch_set, dispositions, failed_tests):
            _prove(repo_dir, iteration, candidates)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Resolver: contradicting tests could not be measured (%s).", type(exc).__name__)
