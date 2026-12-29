from __future__ import annotations

import ast
import copy
import logging
import subprocess
from collections.abc import Iterable, Sequence
from itertools import product

from sandbox_executor.entrypoint.base_snapshot import RerunResult
from sandbox_executor.entrypoint.check_set_up import (
    BLOCK_CHECKS,
    Function,
    arguments_of,
    bound_by,
    case_values,
    check_aliases,
    defaults_of,
    fields_of,
    is_check,
    is_fixture,
    is_unpacked,
    last_name,
    parameters_of,
    passed,
    passed_to,
)
from sandbox_executor.entrypoint.review_loop_commit_status import parse_porcelain_z_paths
from sandbox_executor.entrypoint.test_failure_classify import (
    BaseSnapshot,
    _merge_base,
    base_check_of,
    file_of_test_node,
)
from sandbox_executor.entrypoint.weakened_test_rules import DEFINITIONS, FUNCTIONS, is_test_definition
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

_Key = tuple[ast.AST, str]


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


# why: imported helpers are not covered: set-up helpers assert too, so freezing their calls would refuse set-up repairs.
def checking_helpers(tree: ast.Module) -> frozenset[str]:
    functions = [node for node in ast.walk(tree) if isinstance(node, FUNCTIONS) and not is_test_definition(node)]
    parts = [(function.name, list(ast.walk(function))) for function in functions]
    calls = [(name, {last_name(part.func) for part in inner if isinstance(part, ast.Call)}) for name, inner in parts]
    helpers = {name for name, inner in parts if any(map(is_check, inner))}
    while callers := {name for name, called in calls if name not in helpers and called & helpers}:
        helpers |= callers
    return frozenset(helpers)


class _Bindings:
    def __init__(self, tree: ast.Module) -> None:
        self.tree = tree
        self.scopes: dict[ast.AST, tuple[ast.AST, ...]] = {}
        self._place(tree, (tree,))
        self.functions = [node for node in self.scopes if isinstance(node, FUNCTIONS)]
        self.classes = {node.name: node for node in self.scopes if isinstance(node, ast.ClassDef)}
        self.values: dict[_Key, list[ast.AST]] = {}
        self.attributes: dict[str, set[_Key]] = {}
        for node, scopes in list(self.scopes.items()):
            for name, value in bound_by(node):
                # why: what a with block hands out is not the check that the block runs.
                self._bind(scopes, name, None if isinstance(node, ast.withitem) else value)
            if isinstance(node, ast.Call):
                self._bind_call(node)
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

    def _bind_function(self, function: Function) -> None:
        inner = (function, *self.scopes[function])
        self._bind_results(function)
        for name, value in defaults_of(function):
            self._bind(inner, name, value)
        if is_test_definition(function) or any(map(is_fixture, function.decorator_list)):
            for part in ast.iter_child_nodes(function.args):
                if isinstance(part, ast.arg):
                    self._bind(inner, part.arg, part)

    def _bind_results(self, function: Function) -> None:
        fixtures = [mark for mark in function.decorator_list if isinstance(mark, ast.Call) and is_fixture(mark)]
        options = [pair for mark in fixtures for pair in passed((), mark)]
        renamed = [part.value for key, part in options if key == "name" and isinstance(part, ast.Constant)]
        returned = [part for part in ast.walk(function) if isinstance(part, ast.Return | ast.Yield)]
        results = [part.value for part in returned if self.scopes[part][0] is function]
        for name, value in product([function.name, *renamed], [*results, *(value for _, value in options)]):
            self._bind(self.scopes[function], str(name), value)

    def _bind_call(self, call: ast.Call) -> None:
        called = last_name(call.func)
        if called == "parametrize":
            self._bind_cases(call)
        definition = self.classes.get(called)
        fields = self._fields_filled_by(called)
        for name, value in passed(fields, call) if fields is not None else ():
            self._bind((definition or self.tree,), f".{name}", value)
        for function in self.functions:
            is_constructor = function.name == "__init__" and self.scopes[function][0] is definition
            if function.name == called or is_constructor:
                for name, value in passed_to(function, call):
                    self._bind((function,), name, value)

    def _bind_cases(self, mark: ast.Call) -> None:
        marked = [node for node in self.scopes if isinstance(node, DEFINITIONS) and mark in node.decorator_list]
        inside = {part for node in marked or [self.tree] for part in ast.walk(node)}
        for function in self.functions:
            # why: a case also reaches the fixtures that ask for its name.
            if function in inside or any(map(is_fixture, function.decorator_list)):
                for name, value in case_values(mark, parameters_of(function)):
                    self._bind((function,), name, value)

    def _fields_filled_by(self, called: str) -> list[str] | None:
        if definition := self.classes.get(called):
            return fields_of(definition)
        return [] if called.lstrip("_")[:1].isupper() else None

    def _visible(self, name: str, scopes: Sequence[ast.AST]) -> set[_Key]:
        reached = [scopes[0], *(scope for scope in scopes[1:] if not isinstance(scope, ast.ClassDef))]
        return next(({(scope, name)} for scope in reached if (scope, name) in self.values), set())

    def keys_read(self, node: ast.AST) -> set[_Key]:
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

    def _is_held(self, node: ast.AST, held: set[_Key]) -> bool:
        if isinstance(node, ast.alias):
            return node.name in BLOCK_CHECKS
        keys = self.keys_read(node) if isinstance(node, ast.arg | ast.Name | ast.Attribute) else set()
        is_own_name = isinstance(node, ast.Name) and bool(keys)
        if keys & held or (last_name(node) in BLOCK_CHECKS and not is_own_name):
            return True
        parts = [] if isinstance(node, ast.arg | ast.arguments) else list(ast.iter_child_nodes(node))
        if isinstance(node, ast.Call):
            parts = [node.func, *([] if self._takes_apart(node) else arguments_of(node))]
        return any(self._is_held(part, held) for part in parts)

    # why: the arguments of these calls are followed to the parameters and fields that receive them.
    def _takes_apart(self, call: ast.Call) -> bool:
        called = last_name(call.func)
        fields = self._fields_filled_by(called)
        if fields is None:
            return any(function.name == called for function in self.functions)
        return len(call.args) <= len(fields) and not is_unpacked(call)

    def held_checks(self) -> set[ast.AST]:
        held: set[_Key] = set()
        waiting = dict(self.values)
        while found := {key for key, values in waiting.items() if any(self._is_held(value, held) for value in values)}:
            held |= found
            waiting = {key: values for key, values in waiting.items() if key not in found}
        blocks = {node: node.context_expr for node in self.scopes if isinstance(node, ast.withitem)}
        # why: a block that is entered through an object built around a check runs that check as well.
        parts = {node: [run, *(arguments_of(run) if isinstance(run, ast.Call) else [])] for node, run in blocks.items()}
        return {node for node, inner in parts.items() if any(self._is_held(part, held) for part in inner)}


class _PlainChecks(ast.NodeTransformer):
    def __init__(self, tree: ast.Module) -> None:
        self.aliases = check_aliases(tree)
        self.held = _Bindings(tree).held_checks()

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
        self.bindings = _Bindings(tree)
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
