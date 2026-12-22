from __future__ import annotations

import ast
import tempfile
from pathlib import Path

import pytest

from scripts import check_shallow_wrappers

REPO_ROOT = Path(__file__).resolve().parents[3]
FLOW_REVIEW = REPO_ROOT / "apps" / "sandbox-executor" / "src" / "sandbox_executor" / "flow" / "review"

REMOVED_WRAPPERS_BY_MODULE: dict[str, frozenset[str]] = {
    "acceptance_gate.py": frozenset({"_checked_box_count"}),
    "adjudication_turn.py": frozenset({"_row_signature", "_disposition_signature", "_joined"}),
    "approval_gates.py": frozenset({"approved"}),
    "ci_noise_rerun.py": frozenset({"_detail_lookup_of"}),
    "consolidated_verification.py": frozenset({"_passed_verdict", "_failed_verdict", "_command_output"}),
    "head_test_evidence.py": frozenset({"_ci_wait_bound_spent"}),
    "iteration_attribution.py": frozenset({"wall_seconds"}),
    "ledger_commit.py": frozenset({"_is_review_push_batching"}),
    "loop.py": frozenset({"_head_under_review", "_pr_head_of_review_target"}),
    "merged_head_gate.py": frozenset({"skipped_record"}),
    "merged_head_routing.py": frozenset({"_baseline_seams"}),
    "selective_rereview.py": frozenset({"_full_pass"}),
    "streaming_consolidation.py": frozenset({"_resolve_commit", "_consolidate"}),
    "swallowed_review_failure.py": frozenset({"_log_swallowed_review_failure"}),
}

DELETED_MODULES = ("resolver_failure.py",)

_GIT_FACADE = (
    "DeltaRepo git facade member: keeps the argv and the private _git runner out of the scoped-review decision"
)
_TEST_GATE_MEMBER = "test-gate member read by ci_inspection and duck-typed by seven CI test fakes"

JUSTIFIED_SEAMS_BY_MODULE: dict[str, dict[str, str]] = {
    "delta_review_git.py": {"merge_commits": _GIT_FACADE, "changed_paths": _GIT_FACADE, "diff": _GIT_FACADE},
    "local_tests.py": {"needs_ci_registration": _TEST_GATE_MEMBER},
    "approval_fingerprint.py": {
        "fingerprints_match": (
            "empty-safe fingerprint equality shared by calibrate, carry-over, coverage, adjudication, approval gate"
        )
    },
    "carried_findings.py": {
        "_all_carried_ci_rows": "non-empty all-CI-rows predicate shared by four carried-finding settlement paths"
    },
}


def flow_review_module_files() -> list[Path]:
    return sorted(path for path in FLOW_REVIEW.glob("*.py") if path.is_file())


def defined_function_names(module_file: Path) -> set[str]:
    tree = ast.parse(module_file.read_text(encoding="utf-8"), filename=str(module_file))
    return {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)}


@pytest.mark.parametrize("module_name", sorted(REMOVED_WRAPPERS_BY_MODULE))
def test_inlined_wrapper_is_not_redefined(module_name: str) -> None:
    names = defined_function_names(FLOW_REVIEW / module_name)
    assert names.isdisjoint(REMOVED_WRAPPERS_BY_MODULE[module_name])


@pytest.mark.parametrize("module_name", DELETED_MODULES)
def test_deleted_wrapper_module_stays_deleted(module_name: str) -> None:
    assert not (FLOW_REVIEW / module_name).exists()


def test_flow_review_shallow_wrappers_are_exactly_the_justified_seams() -> None:
    found = {
        (path.name, finding.name)
        for path in flow_review_module_files()
        for finding in check_shallow_wrappers.scan_file(path, FLOW_REVIEW)[1]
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
