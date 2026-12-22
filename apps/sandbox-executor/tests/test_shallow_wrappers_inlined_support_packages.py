from __future__ import annotations

import ast
from pathlib import Path

import pytest

from scripts import check_shallow_wrappers

REPO_ROOT = Path(__file__).resolve().parents[3]
PACKAGE_ROOT = REPO_ROOT / "apps" / "sandbox-executor" / "src" / "sandbox_executor"
SUPPORT_PACKAGES = ("benchmark", "calibration", "knowledge", "launcher", "ledger", "runners")

REMOVED_WRAPPERS_BY_MODULE: dict[str, frozenset[str]] = {
    "benchmark/pass_at_1.py": frozenset({"utc_now"}),
    "calibration/actual.py": frozenset({"to_dict"}),
    "calibration/deltas.py": frozenset({"to_dict"}),
    "calibration/predicted.py": frozenset({"to_dict"}),
    "knowledge/promotion_rules.py": frozenset({"classify"}),
    "launcher/mounts.py": frozenset({"find_github_token"}),
    "launcher/run_tracking_wait.py": frozenset({"_post_exit_grace_seconds"}),
    "ledger/fragments.py": frozenset({"holds_fragment", "is_ledger_commit_path"}),
    "ledger/reconcile.py": frozenset({"_has_conflict_marker_lines", "_row_identity_counts", "_row_key_counts"}),
    "runners/registry.py": frozenset({"runner_spec_for"}),
}

JUSTIFIED_SEAMS_BY_MODULE: dict[str, dict[str, str]] = {}


def defined_function_names(module_file: Path) -> set[str]:
    tree = ast.parse(module_file.read_text(encoding="utf-8"), filename=str(module_file))
    return {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)}


@pytest.mark.parametrize("module_name", sorted(REMOVED_WRAPPERS_BY_MODULE))
def test_inlined_wrapper_is_not_redefined(module_name: str) -> None:
    names = defined_function_names(PACKAGE_ROOT / module_name)
    assert names.isdisjoint(REMOVED_WRAPPERS_BY_MODULE[module_name])


@pytest.mark.parametrize("package", SUPPORT_PACKAGES)
def test_package_shallow_wrappers_are_exactly_the_justified_seams(package: str) -> None:
    module_files = sorted((PACKAGE_ROOT / package).rglob("*.py"))
    assert PACKAGE_ROOT / package / "__init__.py" in module_files
    assert len(module_files) > 1
    found = {
        (path.relative_to(PACKAGE_ROOT).as_posix(), finding.name)
        for path in module_files
        for finding in check_shallow_wrappers.scan_file(path, PACKAGE_ROOT)[1]
    }
    justified = {
        (module, name)
        for module, names in JUSTIFIED_SEAMS_BY_MODULE.items()
        for name in names
        if module.startswith(f"{package}/")
    }
    assert found == justified


def test_guard_detects_a_reintroduced_shallow_wrapper(tmp_path: Path) -> None:
    module = tmp_path / "reintroduced.py"
    module.write_text("def forward(value):\n    return delegate(value)\n", encoding="utf-8")
    _, findings = check_shallow_wrappers.scan_file(module, tmp_path)
    assert [finding.name for finding in findings] == ["forward"]
