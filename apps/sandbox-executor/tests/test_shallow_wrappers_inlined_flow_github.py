from __future__ import annotations

import ast
import tempfile
from pathlib import Path

import pytest

from scripts import check_shallow_wrappers

REPO_ROOT = Path(__file__).resolve().parents[3]
FLOW_GITHUB = REPO_ROOT / "apps" / "sandbox-executor" / "src" / "sandbox_executor" / "flow" / "github"

REMOVED_WRAPPERS_BY_MODULE: dict[str, frozenset[str]] = {
    "adapter.py": frozenset(
        {"_rerun", "ci_checks", "mergeability", "post_comment", "post_review", "pr_lifecycle_view"}
    ),
    "ci_final_head.py": frozenset({"not_pushed_record"}),
    "ci_final_head_rerun.py": frozenset({"_net_changed_paths"}),
    "ci_wait.py": frozenset({"next_poll_interval", "pending_check_names"}),
    "issues.py": frozenset({"labels", "remove_label", "view"}),
    "merge.py": frozenset({"run_gh"}),
    "pr_hold_clear.py": frozenset({"_fetch_open_pr"}),
    "pr_links.py": frozenset({"short_repo_name"}),
    "rest_client.py": frozenset(
        {"get_check_runs", "get_issue", "get_pr", "get_pr_files", "get_pr_reviews", "list_open_prs"}
    ),
    "stage5_test_failure.py": frozenset({"check_log_text"}),
    "watch_merges.py": frozenset({"merged_pull_request_from_node", "high_water_mark", "parse_timestamp"}),
}

DELETED_MODULES = ("pr_head.py",)


def defined_function_names(module_file: Path) -> set[str]:
    tree = ast.parse(module_file.read_text(encoding="utf-8"), filename=str(module_file))
    return {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)}


@pytest.mark.parametrize("module_name", sorted(REMOVED_WRAPPERS_BY_MODULE))
def test_inlined_wrapper_is_not_redefined(module_name: str) -> None:
    names = defined_function_names(FLOW_GITHUB / module_name)
    assert names.isdisjoint(REMOVED_WRAPPERS_BY_MODULE[module_name])


@pytest.mark.parametrize("module_name", DELETED_MODULES)
def test_deleted_wrapper_module_stays_deleted(module_name: str) -> None:
    assert not (FLOW_GITHUB / module_name).exists()


def test_flow_github_defines_no_shallow_wrapper() -> None:
    found = [
        (path.name, finding.name)
        for path in sorted(FLOW_GITHUB.glob("*.py"))
        if path.is_file()
        for finding in check_shallow_wrappers.scan_file(path, FLOW_GITHUB)[1]
    ]
    assert found == []


def test_guard_detects_a_reintroduced_shallow_wrapper() -> None:
    with tempfile.TemporaryDirectory() as scratch:
        module = Path(scratch) / "reintroduced.py"
        module.write_text(
            "def forward(value):\n    return delegate(value)\n",
            encoding="utf-8",
        )
        _, findings = check_shallow_wrappers.scan_file(module, Path(scratch))
    assert [finding.name for finding in findings] == ["forward"]
