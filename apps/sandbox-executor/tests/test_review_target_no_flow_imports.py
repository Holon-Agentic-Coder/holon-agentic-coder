from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

import pytest
from sandbox_executor import git_ref_helpers

from tests.test_import_cycle_ratchet import (
    PACKAGE_DIR,
    ROOT_PACKAGE,
    collect_node_import_sites,
    cycle_edge_counts,
    extract_imported_targets,
)

REVIEW_TARGET_MODULE = "sandbox_executor.review_target"
LEAF_MODULE = "sandbox_executor.git_ref_helpers"
REVIEW_TARGET_FORBIDDEN = ("sandbox_executor.flow", "sandbox_executor.entrypoint")
LEAF_FORBIDDEN = (
    *REVIEW_TARGET_FORBIDDEN,
    "sandbox_executor.review_target",
    "sandbox_executor.review_ensemble",
    "sandbox_executor.review_report",
    "sandbox_executor.knowledge",
)
FORBIDDEN_BY_MODULE = {REVIEW_TARGET_MODULE: REVIEW_TARGET_FORBIDDEN, LEAF_MODULE: LEAF_FORBIDDEN}

MOVED_NAMES_BY_OLD_MODULE = {
    "sandbox_executor.flow.git_refs": (
        "ORIGIN_REMOTE",
        "ORIGIN_REF_PREFIX",
        "LOCAL_HEAD_REF_PREFIX",
        "GIT_REMOTE_TIMEOUT_SECONDS",
        "SHORT_SHA_LOG_LENGTH",
        "_fetch_refspecs_error",
        "_resolve_branch_ref",
        "_resolve_non_head_review_ref",
        "_short_commit_sha",
        "_resolve_review_commit",
        "_has_origin_remote",
        "_unfetched_branch_message",
        "_origin_refs_error",
        "_resolve_effective_diff_refs",
        "_execution_effective_diff",
    ),
    "sandbox_executor.flow.combined_base": (
        "OriginFetch",
        "_integrated_plan_recorded",
        "_commit_ref",
        "_target_ref",
        "_combined_diff_verdict",
    ),
    "sandbox_executor.flow.git_ref_ports": ("FetchRefspecsError", "UnfetchedBranchMessage"),
    "sandbox_executor.flow.git_refs_branches": (
        "BRANCH_TIP_SUFFIX",
        "EXECUTION_BRANCH_MARKER",
        "_execution_parent_plan_branch",
    ),
}
MOVED_NAME_CASES = [(module, name) for module, names in MOVED_NAMES_BY_OLD_MODULE.items() for name in names]


def _module_path(module: str) -> Path:
    spec = importlib.util.find_spec(module)
    assert spec is not None and spec.origin is not None
    return Path(spec.origin)


def _package_of(module: str) -> str:
    return module.rsplit(".", 1)[0]


def _is_forbidden(target: str, forbidden: tuple[str, ...]) -> bool:
    return any(target == prefix or target.startswith(f"{prefix}.") for prefix in forbidden)


def _dynamic_import_uses(tree: ast.AST) -> list[str]:
    uses: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "__import__":
            uses.append(f"line {node.lineno}: __import__ call")
        elif isinstance(node, ast.Name) and node.id == "importlib":
            uses.append(f"line {node.lineno}: importlib use")
    return uses


def _importlib_imports(targets: list[tuple[int, str]]) -> list[str]:
    return [f"line {line}: imports {target}" for line, target in targets if _is_forbidden(target, ("importlib",))]


def forbidden_import_violations(source: str, module: str, forbidden: tuple[str, ...]) -> list[str]:
    targets = extract_imported_targets(source, _package_of(module))
    forbidden_targets = [
        f"line {line}: imports {target}" for line, target in targets if _is_forbidden(target, forbidden)
    ]
    dynamic = _importlib_imports(targets) + _dynamic_import_uses(ast.parse(source))
    return sorted(set(forbidden_targets + dynamic))


@pytest.mark.parametrize("module", sorted(FORBIDDEN_BY_MODULE))
def test_module_imports_only_downward_modules(module: str) -> None:
    source = _module_path(module).read_text(encoding="utf-8")

    assert forbidden_import_violations(source, module, FORBIDDEN_BY_MODULE[module]) == []


@pytest.mark.parametrize(
    "source",
    [
        "import sandbox_executor.flow.git_refs\n",
        "from sandbox_executor.flow.git_refs import x\n",
        "from sandbox_executor import flow\n",
        "from sandbox_executor import entrypoint\n",
        "def f():\n    from sandbox_executor.flow import git_refs\n",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from sandbox_executor.entrypoint import x\n",
        "from .flow import git_refs\n",
        "from . import entrypoint\n",
        "__import__('sandbox_executor.flow')\n",
        "import importlib\n",
        "from importlib import import_module\n",
        "importlib.import_module('sandbox_executor.flow')\n",
    ],
)
def test_review_target_rules_report_every_forbidden_import_form(source: str) -> None:
    assert forbidden_import_violations(source, REVIEW_TARGET_MODULE, REVIEW_TARGET_FORBIDDEN)


@pytest.mark.parametrize(
    "source",
    [
        "from sandbox_executor.review_target import x\n",
        "import sandbox_executor.knowledge\n",
        "from sandbox_executor import review_ensemble\n",
        "from .review_report import x\n",
    ],
)
def test_leaf_rules_report_every_upward_import(source: str) -> None:
    assert forbidden_import_violations(source, LEAF_MODULE, LEAF_FORBIDDEN)


def test_leaf_rules_allow_the_review_target_pr_module() -> None:
    source = "from sandbox_executor.review_target_pr import ReviewTargetError\n"

    assert forbidden_import_violations(source, LEAF_MODULE, LEAF_FORBIDDEN) == []


def test_review_target_and_leaf_are_in_no_import_cycle() -> None:
    sites = collect_node_import_sites(PACKAGE_DIR, ROOT_PACKAGE)
    cycle_edges = cycle_edge_counts({edge: len(edge_sites) for edge, edge_sites in sites.items()})
    leaf_nodes = {"review_target", "git_ref_helpers"}

    assert [edge for edge in cycle_edges if leaf_nodes & set(edge)] == []


def _top_level_definitions(module: str) -> set[str]:
    tree = ast.parse(_module_path(module).read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names.update(target.id for target in targets if isinstance(target, ast.Name))
    return names


@pytest.mark.parametrize(("old_module", "name"), MOVED_NAME_CASES)
def test_moved_name_is_the_leaf_object_on_its_old_module(old_module: str, name: str) -> None:
    old = importlib.import_module(old_module)

    assert getattr(old, name) is getattr(git_ref_helpers, name)


@pytest.mark.parametrize(("old_module", "name"), MOVED_NAME_CASES)
def test_moved_name_is_defined_only_in_the_leaf(old_module: str, name: str) -> None:
    assert name in _top_level_definitions(LEAF_MODULE)
    assert name not in _top_level_definitions(old_module)
