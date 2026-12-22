from __future__ import annotations

import ast
import tempfile
from pathlib import Path

import pytest

from scripts import check_shallow_wrappers

REPO_ROOT = Path(__file__).resolve().parents[3]
FLOW_GITHUB = REPO_ROOT / "apps" / "sandbox-executor" / "src" / "sandbox_executor" / "flow" / "github"

REMOVED_WRAPPERS_BY_MODULE: dict[str, frozenset[str]] = {
    "adapter.py": frozenset({"pr_lifecycle_view"}),
    "ci_final_head.py": frozenset({"not_pushed_record"}),
    "ci_final_head_rerun.py": frozenset({"_net_changed_paths"}),
    "ci_wait.py": frozenset({"next_poll_interval"}),
    "issues.py": frozenset({"remove_label"}),
    "merge.py": frozenset({"run_gh"}),
    "pr_hold_clear.py": frozenset({"_fetch_open_pr"}),
    "pr_links.py": frozenset({"short_repo_name"}),
    "stage5_test_failure.py": frozenset({"check_log_text"}),
    "watch_merges.py": frozenset({"merged_pull_request_from_node", "high_water_mark", "parse_timestamp"}),
}

DELETED_MODULES = ("pr_head.py",)

_FORGE_MEMBER = "GitForge protocol member mirrored by tests/flow/github/fake_github.py and test stubs"
_REST_CONTRACT = "event hub rest_client_factory contract implemented by orchestration test fakes"
_ISSUE_READ = "called by out-of-scope issue_blockers.py and duck-typed by orchestration test fakes"

JUSTIFIED_SEAMS_BY_MODULE: dict[str, dict[str, str]] = {
    "adapter.py": {
        "ci_checks": _FORGE_MEMBER,
        "mergeability": _FORGE_MEMBER,
        "post_review": _FORGE_MEMBER,
        "post_comment": _FORGE_MEMBER,
        "rerun_failed": _FORGE_MEMBER,
        "rerun_run": _FORGE_MEMBER,
    },
    "ci_wait.py": {"pending_check_names": "domain helper reused by ci_wait and three flow/review modules"},
    "issues.py": {"view": _ISSUE_READ, "labels": _ISSUE_READ, "blocked_by": _ISSUE_READ},
    "rest_client.py": {
        "get_pr": _REST_CONTRACT,
        "list_open_prs": _REST_CONTRACT,
        "get_pr_files": _REST_CONTRACT,
        "get_check_runs": _REST_CONTRACT,
        "get_pr_reviews": _REST_CONTRACT,
        "get_issue": _REST_CONTRACT,
    },
}


def flow_github_module_files() -> list[Path]:
    return sorted(path for path in FLOW_GITHUB.glob("*.py") if path.is_file())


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


def test_flow_github_shallow_wrappers_are_exactly_the_justified_seams() -> None:
    found = {
        (path.name, finding.name)
        for path in flow_github_module_files()
        for finding in check_shallow_wrappers.scan_file(path, FLOW_GITHUB)[1]
    }
    justified = {(module, name) for module, names in JUSTIFIED_SEAMS_BY_MODULE.items() for name in names}
    assert found == justified


def test_guard_detects_a_reintroduced_shallow_wrapper() -> None:
    with tempfile.TemporaryDirectory() as scratch:
        module = Path(scratch) / "reintroduced.py"
        module.write_text(
            "def forward(value):\n    return delegate(value)\n",
            encoding="utf-8",
        )
        _, findings = check_shallow_wrappers.scan_file(module, Path(scratch))
    assert [finding.name for finding in findings] == ["forward"]
