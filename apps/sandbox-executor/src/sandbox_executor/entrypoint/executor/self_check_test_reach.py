from __future__ import annotations

import ast
import os
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from sandbox_executor.entrypoint.executor_impacted_tests import (
    _PRUNED_DIRECTORIES,
    _candidate_test_files,
    _imported_dotted_names,
    _imports_any_module,
    _is_test_module,
    _module_dotted_suffixes,
)
from sandbox_executor.git import GitRunner

CONFTEST_NAME = "conftest.py"
FIXTURE_DECORATOR = "fixture"
AUTOUSE_KEYWORD = "autouse"
STOPPED_REACH = "not run, test reach discovery was stopped by the seconds budget before this file was read"
STOPPED_IMPORT_REACH = (
    "not run, test reach discovery was stopped by the seconds budget before a file this test imports was read"
)
UNREADABLE_FILE = "not read, test reach discovery could not parse this file, so the tests it reaches were not run"
UNREACHED_RULE_FILE = "not compared, no test module names this changed rule file"
SOURCE_HOP_LIMIT = 1
PAST_HOP_LIMIT = (
    f"not run, it reaches the change through more source modules than the test reach limit of {SOURCE_HOP_LIMIT}"
)
PYTHON_SUFFIX = ".py"
TESTS_PATH_SEGMENT = "tests"
LISTED_UNRUN_LIMIT = 10
NAMED_SOURCE_SUFFIXES = (".sh", ".json", ".yaml", ".yml", ".toml")
SHEBANG = "#!"
_TRACKED_LISTING = ["ls-files", "--cached", "-z"]

FixtureDefinitions = dict[str, tuple[str, bool]]


def parsed_text(text: str, path: str) -> ast.Module | None:
    try:
        return ast.parse(text, filename=path)
    except (SyntaxError, ValueError):
        return None


def read_text(worktree: str, path: str) -> str | None:
    try:
        with open(os.path.join(worktree, path), encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return None


def is_rule_file(worktree: str, path: str, plan_tip_text: Callable[[str], str] = lambda path: "") -> bool:
    if path.endswith(NAMED_SOURCE_SUFFIXES):
        return True
    if os.path.splitext(os.path.basename(path))[1]:
        return False
    head_text = read_text(worktree, path)
    # why: a deleted script has no head text, so its plan tip shebang tells whether tests naming it must run.
    return (head_text if head_text is not None else plan_tip_text(path)).startswith(SHEBANG)


def tests_naming_files(worktree: str, named_sources: Iterable[str], git: GitRunner) -> list[str]:
    file_names = sorted({os.path.basename(path) for path in named_sources})
    if not file_names:
        return []
    whole_name = re.compile(r"(?<![\w.])(?:" + "|".join(re.escape(name) for name in file_names) + r")(?!\w)")
    test_modules = (path for path in git(list(_TRACKED_LISTING)).split("\0") if path and _is_test_module(path))
    return [path for path in test_modules if whole_name.search(read_text(worktree, path) or "")]


def tests_naming_each_file(
    worktree: str, named_sources: Iterable[str], git: GitRunner
) -> tuple[list[str], tuple[str, ...]]:
    sources = tuple(named_sources)
    if not sources:
        return [], ()
    by_name = {
        os.path.basename(path): re.compile(rf"(?<![\w.]){re.escape(os.path.basename(path))}(?!\w)") for path in sources
    }
    test_modules = [path for path in git(list(_TRACKED_LISTING)).split("\0") if path and _is_test_module(path)]
    matched_tests: list[str] = []
    matched_names: set[str] = set()
    for test_path in test_modules:
        text = read_text(worktree, test_path) or ""
        hits = {name for name, pattern in by_name.items() if pattern.search(text)}
        if hits:
            matched_tests.append(test_path)
            matched_names.update(hits)
    unreached = tuple(path for path in sources if os.path.basename(path) not in matched_names)
    return matched_tests, unreached


def names_bound_from(tree: ast.Module, suffixes: set[str]) -> set[str]:
    bound: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            module = node.module
            bound.update(
                alias.asname or alias.name
                for alias in node.names
                if _imports_any_module({module, f"{module}.{alias.name}"}, suffixes)
            )
        elif isinstance(node, ast.Import):
            bound.update(
                alias.asname or alias.name.partition(".")[0]
                for alias in node.names
                if _imports_any_module({alias.name}, suffixes)
            )
    return bound


def _fixture_decorators(node: ast.stmt) -> list[ast.expr]:
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return []
    return [
        decorator
        for decorator in node.decorator_list
        if _called_name(decorator.func if isinstance(decorator, ast.Call) else decorator) == FIXTURE_DECORATOR
    ]


def _called_name(target: ast.expr) -> str:
    return target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")


def _is_autouse(decorator: ast.expr) -> bool:
    keywords = decorator.keywords if isinstance(decorator, ast.Call) else []
    return any(keyword.arg == AUTOUSE_KEYWORD and getattr(keyword.value, "value", None) is True for keyword in keywords)


def fixtures_using(tree: ast.Module, bound: set[str]) -> set[str]:
    return {
        node.name
        for node in tree.body
        if _fixture_decorators(node)
        and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and bound & {child.id for child in ast.walk(node) if isinstance(child, ast.Name)}
    }


def fixture_definitions(tree: ast.Module) -> tuple[FixtureDefinitions, str]:
    fixtures: FixtureDefinitions = {}
    other: list[str] = []
    for node in tree.body:
        decorators = _fixture_decorators(node)
        if decorators and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fixtures[node.name] = (ast.dump(node), any(map(_is_autouse, decorators)))
        else:
            other.append(ast.dump(node))
    return fixtures, "\n".join(other)


def changed_fixtures(head: ast.Module, plan_tip: ast.Module | None) -> set[str] | None:
    head_fixtures, head_other = fixture_definitions(head)
    plan_tip_fixtures, plan_tip_other = fixture_definitions(plan_tip) if plan_tip else ({}, head_other)
    changed = {
        name for name in {*head_fixtures, *plan_tip_fixtures} if head_fixtures.get(name) != plan_tip_fixtures.get(name)
    }
    autouse_changed = any(
        definitions.get(name, ("", False))[1] for definitions in (head_fixtures, plan_tip_fixtures) for name in changed
    )
    # why: a changed hook, fixture autouse at head or plan tip, or module statement reaches every test below.
    return None if autouse_changed or head_other != plan_tip_other else changed


@dataclass(frozen=True)
class ImportGraph:
    worktree: str = ""
    imports: Mapping[str, frozenset[str]] = field(default_factory=dict)
    left_out: tuple[str, ...] = ()
    unreadable: tuple[str, ...] = ()
    plan_tip_text: Callable[[str], str] | None = None
    stopped_importers: tuple[str, ...] = ()

    def importers_by_last_name(self) -> dict[str, set[str]]:
        importers: dict[str, set[str]] = defaultdict(set)
        for path, names in self.imports.items():
            for name in names:
                importers[name.rpartition(".")[2]].add(path)
        return importers

    def importers_of(self, module: str, importers: Mapping[str, set[str]]) -> set[str]:
        suffixes = _module_dotted_suffixes(module)
        candidates = importers.get(PurePosixPath(module).stem, set())
        return {path for path in candidates if _imports_any_module(self.imports[path], suffixes)}

    def under_fixture_file(self, fixture_file: str) -> set[str]:
        directory = os.path.dirname(fixture_file)
        below = (path for path in self.imports if not directory or path.startswith(f"{directory}/"))
        return {path for path in below if _is_test_module(path)}

    def naming_fixtures(self, fixture_file: str, fixtures: set[str]) -> set[str]:
        if not fixtures:
            return set()
        naming = re.compile(r"\b(?:" + "|".join(sorted(map(re.escape, fixtures))) + r")\b")
        below = self.under_fixture_file(fixture_file)
        return {path for path in below if naming.search(read_text(self.worktree, path) or "")}

    def fixture_users(self, fixture_file: str, reached: Iterable[str]) -> set[str]:
        tree = parsed_text(read_text(self.worktree, fixture_file) or "", fixture_file)
        suffixes = set().union(*(_module_dotted_suffixes(path) for path in reached if path != fixture_file))
        # why: autouse fixtures of a tests-root conftest.py wrap the whole suite, so only tests naming a fixture count.
        fixtures = fixtures_using(tree, names_bound_from(tree, suffixes)) if tree else set()
        return self.naming_fixtures(fixture_file, fixtures)

    def changed_fixture_users(self, fixture_file: str) -> set[str]:
        head = parsed_text(read_text(self.worktree, fixture_file) or "", fixture_file)
        plan_tip = parsed_text(self.plan_tip_text(fixture_file), fixture_file) if self.plan_tip_text else None
        fixtures = changed_fixtures(head, plan_tip) if head and self.plan_tip_text else None
        if fixtures is None:
            return self.under_fixture_file(fixture_file)
        return self.naming_fixtures(fixture_file, fixtures)

    def next_layer(self, layer: Iterable[str], importers: Mapping[str, set[str]], reached: set[str]) -> set[str]:
        found: set[str] = set()
        for path in layer:
            found |= self.importers_of(path, importers)
            if os.path.basename(path) == CONFTEST_NAME:
                found |= self.fixture_users(path, reached)
        return found

    def reach(self, changed: Iterable[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
        importers = self.importers_by_last_name()
        start = set(changed)
        changed_fixture_files = {path for path in start if os.path.basename(path) == CONFTEST_NAME}
        layer = start.union(*map(self.changed_fixture_users, changed_fixture_files))
        source_hops = dict.fromkeys(layer, 0)
        ordered = sorted(path for path in layer - start if _is_test_module(path))
        cut: set[str] = set()
        while layer:
            next_hops: dict[str, int] = {}
            reached = set(source_hops)
            for path in sorted(layer - changed_fixture_files):
                for found in self.next_layer([path], importers, reached) - reached:
                    hops = source_hops[path] + (is_outside_tests(found) and is_outside_tests(path))
                    next_hops[found] = min(hops, next_hops.get(found, hops))
            # why: following every source import reaches most of the suite, so reach crosses a bounded few source hops.
            layer = {path for path, hops in next_hops.items() if hops <= SOURCE_HOP_LIMIT}
            cut |= next_hops.keys() - layer
            source_hops.update((path, next_hops[path]) for path in layer)
            ordered.extend(sorted(path for path in layer if _is_test_module(path)))
        return tuple(ordered), self.past_hop_limit(cut - source_hops.keys(), importers, set(source_hops))

    def past_hop_limit(self, cut: set[str], importers: Mapping[str, set[str]], reached: set[str]) -> tuple[str, ...]:
        layer = set(cut)
        beyond = set(cut)
        # why: a test cut by the hop limit is listed as unrun, so the limit never skips a comparison silently.
        while layer:
            layer = self.next_layer(layer, importers, reached | beyond) - reached - beyond
            beyond |= layer
        return tuple(sorted(path for path in beyond if _is_test_module(path)))


def is_outside_tests(path: str) -> bool:
    return TESTS_PATH_SEGMENT not in path.split("/")


def listed_unrun(paths: Iterable[str], reason: str) -> tuple[tuple[str, str], ...]:
    paths = list(paths)
    listed = tuple((path, reason) for path in paths[:LISTED_UNRUN_LIMIT])
    rest = len(paths) - LISTED_UNRUN_LIMIT
    # why: hundreds of per-file hits would flood the repair prompt, so files past the listing limit share one entry.
    return (*listed, (f"{rest} more test files", reason)) if rest > 0 else listed


def source_files(worktree: str, tests_side: Iterable[str]) -> list[str]:
    known = set(tests_side)
    found: list[str] = []
    for directory, dirnames, filenames in os.walk(worktree):
        dirnames[:] = sorted(name for name in dirnames if name not in _PRUNED_DIRECTORIES)
        relative_directory = os.path.relpath(directory, worktree).replace(os.sep, "/")
        paths = (os.path.normpath(f"{relative_directory}/{name}") for name in sorted(filenames))
        found.extend(path for path in paths if path.endswith(PYTHON_SUFFIX) and path not in known)
    return found


def importers_of_unread(imports: Mapping[str, frozenset[str]], unread: Iterable[str]) -> tuple[str, ...]:
    graph = ImportGraph(imports=imports)
    importers = graph.importers_by_last_name()
    layer = set(unread)
    reached = set(layer)
    while layer:
        layer = set().union(*(graph.importers_of(path, importers) for path in layer)) - reached
        reached |= layer
    fixture_files = [path for path in unread if os.path.basename(path) == CONFTEST_NAME]
    reached |= set().union(*map(graph.under_fixture_file, fixture_files))
    return tuple(sorted(path for path in reached if path in imports and _is_test_module(path)))


def import_graph(
    worktree: str, deadline: float, clock: Callable[[], float], plan_tip_text: Callable[[str], str] | None = None
) -> ImportGraph:
    tests_side = _candidate_test_files(worktree)
    # why: source modules join the graph so a test reaching the change through other source modules is run.
    candidates = [*tests_side, *source_files(worktree, tests_side)]
    imports: dict[str, frozenset[str]] = {}
    unreadable: list[str] = []
    for position, path in enumerate(candidates):
        if deadline - clock() <= 0:
            unread = candidates[position:]
            left_out = tuple(candidate for candidate in unread if _is_test_module(candidate))
            stopped = importers_of_unread(imports, unread)
            return ImportGraph(worktree, imports, left_out, tuple(unreadable), plan_tip_text, stopped)
        text = read_text(worktree, path)
        tree = parsed_text(text, path) if text is not None else None
        if tree is not None:
            imports[path] = frozenset(_imported_dotted_names(tree))
        else:
            unreadable.append(path)
    return ImportGraph(worktree, imports, (), tuple(unreadable), plan_tip_text)
