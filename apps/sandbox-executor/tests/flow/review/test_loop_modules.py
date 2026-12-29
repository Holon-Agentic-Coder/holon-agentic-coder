from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest
from sandbox_executor.flow.lazy_exports import LAZY_EXPORTS

REVIEW_PACKAGE = "sandbox_executor.flow.review"
LOOP_MODULE = f"{REVIEW_PACKAGE}.loop"
REVIEW_DIR = Path(__file__).resolve().parents[3] / "src" / "sandbox_executor" / "flow" / "review"
MODULE_LINE_LIMIT = 350

SPLIT_MODULE_SURFACES = {
    "loop_runtime": (
        "_CONSENSUS_PASSTHROUGH_KEYS",
        "_ConsensusMetadata",
        "_LoopResultInputs",
        "_LoopRuntime",
        "_build_ci_seams",
        "_build_iteration_action_record",
    ),
    "loop_iteration": (
        "_prepare_target_and_pr",
        "_run_carried_pre_pass",
        "_sync_and_review_iteration",
        "_inspect_ci_and_record_gates",
        "_record_iteration_ledger",
        "_run_iteration_loop",
    ),
    "loop_resolver_step": ("_collect_resolver_findings", "_run_resolver_step"),
    "loop_finalize": (
        "_build_consensus_data",
        "_build_loop_result",
        "_flush_post_loop_dispositions",
        "_post_terminal_consensus",
        "_record_final_ledger_rows",
        "_finalize_loop",
    ),
    "conflict_continuation": ("_continue_on_merged_head",),
    "conflict_halt": ("_conflict_halt_reason",),
}

SPLIT_MODULE_SURFACE_CASES = [(module, name) for module, names in SPLIT_MODULE_SURFACES.items() for name in names]
LOOP_LAZY_EXPORT_NAMES = LAZY_EXPORTS[LOOP_MODULE]


def _imported_modules(module: str) -> set[str]:
    tree = ast.parse((REVIEW_DIR / f"{module}.py").read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported.update(f"{node.module}.{alias.name}" for alias in node.names)
    return imported


@pytest.mark.parametrize(("module", "name"), SPLIT_MODULE_SURFACE_CASES)
def test_split_module_exposes_its_review_loop_step(module: str, name: str) -> None:
    assert hasattr(importlib.import_module(f"{REVIEW_PACKAGE}.{module}"), name)


@pytest.mark.parametrize("name", LOOP_LAZY_EXPORT_NAMES)
def test_loop_keeps_every_lazy_export_name(name: str) -> None:
    assert hasattr(importlib.import_module(LOOP_MODULE), name)


@pytest.mark.parametrize("module", ["loop", *SPLIT_MODULE_SURFACES])
def test_review_loop_module_stays_below_the_line_limit(module: str) -> None:
    line_count = len((REVIEW_DIR / f"{module}.py").read_text(encoding="utf-8").splitlines())
    assert line_count < MODULE_LINE_LIMIT


@pytest.mark.parametrize("module", list(SPLIT_MODULE_SURFACES))
def test_split_module_never_imports_the_loop_entry_module(module: str) -> None:
    assert LOOP_MODULE not in _imported_modules(module)
