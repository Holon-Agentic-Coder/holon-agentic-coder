from __future__ import annotations

import ast
import builtins
import logging
import subprocess
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence

from sandbox_executor.entrypoint.base_snapshot import RerunResult
from sandbox_executor.entrypoint.check_set_up import (
    Function,
    SetUp,
    arguments_of,
    compared_sides,
    is_fixture,
    is_test_definition,
    last_name,
    set_up_of,
)
from sandbox_executor.entrypoint.held_checks import (
    check_aliases,
    checking_helpers,
    compared_places,
    with_plain_checks,
)
from sandbox_executor.entrypoint.review_loop_commit_status import parse_porcelain_z_paths
from sandbox_executor.entrypoint.test_failure_classify import (
    BaseSnapshot,
    _merge_base,
    base_check_of,
    file_of_test_node,
)
from sandbox_executor.entrypoint.weakened_test_rules import (
    CONSTANT_RULE,
    DEFINITIONS,
    FUNCTIONS,
    STRUCTURE_RULE,
    Places,
    Weakening,
    changed_in_place,
    compared_parts,
    facts_of,
)
from sandbox_executor.entrypoint.widened_test_guard import changed_values, statements_by_name
from sandbox_executor.env_resolve import env_value
from sandbox_executor.git import run_git
from sandbox_executor.out_of_touch_set_evidence import (
    UncheckableTestError,
    collect_requests,
    is_test_file_path,
    is_unchanged_since,
    parsed_test,
    remove_contradicting_test_proof,
    repaired_source,
    source_on_main,
    widened_test_files,
    write_contradicting_test_proof,
)
from sandbox_executor.review_report_dispositions import FindingDisposition
from sandbox_executor.touch_set import TouchSet, out_of_set_files

logger = logging.getLogger(__name__)

MAX_PROVEN_FILES = 5
_TESTS_FAILED = 1
_RUN_INTERRUPTED = 2
_VIOLATION = "weakened_test_violation"
_MAX_NAMED_WEAKENINGS = 5
_MAX_DETAIL_CHARS = 160
_PATCH_CALLS = frozenset({"setattr", "patch", "object"})
_FILLING_METHODS = frozenset({"add", "pop", "popitem", "setdefault", "update"})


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


def _defined_again(on_main: ast.Module, repaired: ast.Module, helpers: frozenset[str]) -> list[Weakening]:
    before, after = _definition_counts(on_main), _definition_counts(repaired)
    tests = [name for name, count in before.items() if after[name] > count]
    bound_before, bound_after = _helper_bindings(on_main, helpers), _helper_bindings(repaired, helpers)
    # why: a class that only the repair adds may have a method with the name of a helper; it replaces nothing.
    replaced = [name for name in bound_after if name in bound_before or "." not in name]
    rebound = [name for name in replaced if bound_after[name] > bound_before[name]]
    return [Weakening(name, STRUCTURE_RULE, "") for name in (*tests, *rebound)]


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
    match value:
        case ast.Constant(value=content):
            return not content
        case ast.List(elts=[]) | ast.Tuple(elts=[]) | ast.Dict(keys=[]):
            return True
        case ast.Call(func=ast.Name(id="dict" | "list" | "set" | "tuple"), args=[], keywords=[]):
            return True
    return False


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


def _is_set_up_change(node: ast.AST, target: ast.AST, received: set[str], setup: SetUp) -> bool:
    if isinstance(node, ast.Call):
        is_filling = last_name(node.func) in _FILLING_METHODS
    else:
        targets = getattr(node, "targets", [getattr(node, "target", None)])
        is_filling = any(isinstance(each, ast.Subscript) and not isinstance(each.slice, ast.Slice) for each in targets)
    is_object = isinstance(node, ast.Call) and setup.is_object(target)
    return is_object or (is_filling and ast.unparse(target) in received)


def _written_values(function: ast.AST, setup: SetUp) -> Iterator[tuple[str, str]]:
    nodes = list(ast.walk(function))
    received = {node.arg for node in nodes if isinstance(node, ast.arg)}
    for node in nodes:
        for target, value in _values_set_by(node):
            is_written = _is_empty(value) or setup.is_made_of(value, setup.fixed | setup.given)
            if is_written and not _is_set_up_change(node, target, received, setup):
                yield ast.unparse(target), "set to a written-out value"
                if not _is_empty(value):
                    yield ast.unparse(target), "filled with a written-out value"


def _functions_by_name(tree: ast.Module) -> Iterator[tuple[str, Function]]:
    for parent in ast.walk(tree):
        prefix = f"{parent.name}." if isinstance(parent, ast.ClassDef) else ""
        for child in ast.iter_child_nodes(parent):
            if isinstance(child, FUNCTIONS):
                yield f"{prefix}{child.name}", child


def _compared_names(function: ast.AST, places: Places) -> set[str]:
    parts = [part for node in ast.walk(function) for part in compared_parts(node, places)]
    sides = [side for part in parts for side in compared_sides(part)]
    holders = {side.value for side in sides if isinstance(side, ast.Attribute)}
    return {ast.unparse(side) for side in sides if isinstance(side, ast.Name | ast.Attribute) and side not in holders}


# why: a name that the test also hands on is input, but a value written over what it holds replaces the result.
def _results_replaced(
    on_main: ast.Module, repaired: ast.Module, places: Places, setups: tuple[SetUp, SetUp]
) -> list[Weakening]:
    compared: dict[str, set[str]] = {}
    for name, function in _functions_by_name(on_main):
        compared.setdefault(name, set()).update(_compared_names(function, places))
    before, after = (
        Counter(
            Weakening(name, CONSTANT_RULE, f"{changed}: {how}")
            for name, function in _functions_by_name(tree)
            for changed, how in _written_values(function, set_up_of(function, setup))
            if changed in compared.get(name, ())
        )
        for tree, setup in zip((on_main, repaired), setups, strict=True)
    )
    return list(after - before)


def weakenings(on_main: ast.Module, repaired: ast.Module) -> list[Weakening]:
    on_main, repaired = with_plain_checks(on_main), with_plain_checks(repaired)
    helpers = checking_helpers(on_main)
    functions = frozenset(node.name for node in ast.walk(on_main) if isinstance(node, FUNCTIONS))
    places, setups = compared_places(on_main, helpers), (_module_set_up(on_main), _module_set_up(repaired))
    before = facts_of(on_main, places, functions, setups[0])
    after = facts_of(repaired, compared_places(repaired, helpers), functions, setups[1])
    found = [
        *(before.kept - after.kept),
        *(after.capped - before.capped),
        *_defined_again(on_main, repaired, helpers.union(check_aliases(on_main))),
        *changed_values(on_main, repaired, functions, before.reads),
        *_results_replaced(on_main, repaired, places, setups),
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
