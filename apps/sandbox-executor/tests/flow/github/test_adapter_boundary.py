from __future__ import annotations

import ast
from pathlib import Path

import sandbox_executor.flow as flow

FLOW_DIR = Path(flow.__file__).resolve().parent
IN_SCOPE = {
    ("pr", "create"),
    ("pr", "edit"),
    ("pr", "checks"),
    ("pr", "review"),
    ("pr", "merge"),
    ("pr", "view"),
    ("pr", "comment"),
    ("run", "rerun"),
}
ADAPTER_MODULES = {"github/adapter.py", "github/adapter_runner.py"}
ALLOWLIST = {
    "github/approval_invalidation.py": {("pr", "view"), ("pr", "comment")},
}
NO_WHICH_GH = (
    "review/loop.py",
    "stages/review.py",
    "github/ci_final_head.py",
    "github/pr.py",
    "github/ci.py",
    "github/review_post.py",
)


def gh_operations(source: str) -> set[tuple[str, ...]]:
    operations: set[tuple[str, ...]] = set()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.List | ast.Tuple) or not node.elts:
            continue
        words = []
        for element in node.elts:
            if not (isinstance(element, ast.Constant) and isinstance(element.value, str)):
                break
            words.append(element.value)
        if words[:1] == ["gh"]:
            operations.add(tuple(words[1:3]))
    return operations


def calls_which_gh(source: str) -> bool:
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if name == "which" and node.args[0].value == "gh":
                return True
    return False


def imports_subprocess(source: str) -> bool:
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import) and any(alias.name == "subprocess" for alias in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            return True
    return False


def imports_spawn_gh(source: str) -> bool:
    return any(
        (isinstance(node, ast.ImportFrom) and any(alias.name == "spawn_gh" for alias in node.names))
        or (isinstance(node, ast.Attribute) and node.attr == "spawn_gh")
        for node in ast.walk(ast.parse(source))
    )


def test_the_detector_reports_an_in_scope_argv_and_ignores_generic_spawns():
    source = 'run(["gh", "pr", "review", n, "--approve"])\nrun(("gh", "run", "rerun", i))\nrun(["gh", *args])'
    assert gh_operations(source) == {("pr", "review"), ("run", "rerun"), ()}
    assert calls_which_gh('shutil.which("gh")') and not calls_which_gh('shutil.which("git")')
    assert imports_subprocess("import os, subprocess") and not imports_subprocess("import shutil")
    assert imports_spawn_gh("from sandbox_executor.flow.github.adapter_runner import GhResult, spawn_gh")
    assert imports_spawn_gh("from pkg import adapter_runner\nadapter_runner.spawn_gh(run, [], '.', 1, {})")
    assert not imports_spawn_gh('from x import GhResult\nEXPORTS = {"x": "GhResult gh_env spawn_gh"}')


def test_only_the_adapter_spawns_the_in_scope_gh_operations():
    violations = {}
    for path in sorted(FLOW_DIR.rglob("*.py")):
        relative = path.relative_to(FLOW_DIR).as_posix()
        if relative in ADAPTER_MODULES:
            continue
        found = (gh_operations(path.read_text(encoding="utf-8")) & IN_SCOPE) - ALLOWLIST.get(relative, set())
        if found:
            violations[relative] = sorted(found)
    assert violations == {}


def test_only_the_adapter_imports_the_gh_spawn():
    offenders = [
        relative
        for path in sorted(FLOW_DIR.rglob("*.py"))
        if (relative := path.relative_to(FLOW_DIR).as_posix()) not in ADAPTER_MODULES
        and imports_spawn_gh(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []


def test_the_allowlist_names_only_operations_its_modules_still_spawn():
    for relative, operations in ALLOWLIST.items():
        assert operations <= gh_operations((FLOW_DIR / relative).read_text(encoding="utf-8")), relative


def test_the_review_path_asks_the_adapter_whether_gh_exists():
    assert [
        relative for relative in NO_WHICH_GH if calls_which_gh((FLOW_DIR / relative).read_text(encoding="utf-8"))
    ] == []
    spawning = [
        relative
        for relative in ("review/loop.py", "stages/review.py")
        if imports_subprocess((FLOW_DIR / relative).read_text(encoding="utf-8"))
    ]
    assert spawning == []
