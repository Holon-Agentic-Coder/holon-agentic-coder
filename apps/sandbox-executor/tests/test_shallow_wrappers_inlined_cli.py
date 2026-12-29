from __future__ import annotations

import ast
from pathlib import Path

import pytest

from scripts import check_shallow_wrappers

REPO_ROOT = Path(__file__).resolve().parents[3]
CLI_PACKAGE = "apps/sandbox-executor/src/sandbox_executor/cli"
CLI_ROOT = REPO_ROOT / CLI_PACKAGE

REMOVED_WRAPPERS_BY_MODULE: dict[str, frozenset[str]] = {
    f"{CLI_PACKAGE}/commands/_flow_context.py": frozenset({"_seed_issue_slug"}),
    f"{CLI_PACKAGE}/commands/_flow_terminal.py": frozenset({"_consensus_of", "_flow_slug", "_gate_seams"}),
    f"{CLI_PACKAGE}/commands/_flow_terminal_gate.py": frozenset({"_carries_calibration_report"}),
    f"{CLI_PACKAGE}/commands/_flow_terminal_gate_calibration.py": frozenset({"head_move"}),
    f"{CLI_PACKAGE}/commands/event_hub.py": frozenset({"_handle_signal"}),
    f"{CLI_PACKAGE}/commands/flow_runs.py": frozenset({"_log_path"}),
    f"{CLI_PACKAGE}/commands/slot_metrics.py": frozenset({"_summary_group"}),
    f"{CLI_PACKAGE}/commands/watch_slots.py": frozenset({"_active_count"}),
    f"{CLI_PACKAGE}/commands/watch_slots_cards.py": frozenset({"_write_report", "table_seams"}),
    f"{CLI_PACKAGE}/preflight.py": frozenset({"probe"}),
}


def defined_function_names(module_file: Path) -> set[str]:
    tree = ast.parse(module_file.read_text(encoding="utf-8"), filename=str(module_file))
    return {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)}


@pytest.mark.parametrize("module_path", sorted(REMOVED_WRAPPERS_BY_MODULE))
def test_inlined_wrapper_is_not_redefined(module_path: str) -> None:
    module_file = REPO_ROOT / module_path
    assert module_file.is_file()
    assert defined_function_names(module_file).isdisjoint(REMOVED_WRAPPERS_BY_MODULE[module_path])


def test_cli_package_defines_no_shallow_wrapper() -> None:
    files_scanned, total_functions, findings = check_shallow_wrappers.scan_directory(CLI_ROOT)
    assert files_scanned >= 72
    assert total_functions > 0
    assert findings == ()


def test_guard_covers_every_removed_wrapper() -> None:
    assert len(REMOVED_WRAPPERS_BY_MODULE) == 10
    assert sum(len(names) for names in REMOVED_WRAPPERS_BY_MODULE.values()) == 13
