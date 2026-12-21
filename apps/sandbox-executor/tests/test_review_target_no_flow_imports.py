from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest
from sandbox_executor import git_ref_helpers, review_target
from sandbox_executor.flow import combined_base, git_refs, git_refs_child_branches

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "sandbox_executor"

MOVED_TO_GIT_REF_HELPERS = (
    "ORIGIN_REMOTE",
    "ORIGIN_REF_PREFIX",
    "LOCAL_HEAD_REF_PREFIX",
    "GIT_REMOTE_TIMEOUT_SECONDS",
    "SHORT_SHA_LOG_LENGTH",
    "BRANCH_TIP_SUFFIX",
    "EXECUTION_BRANCH_MARKER",
    "FetchRefspecsError",
    "UnfetchedBranchMessage",
    "OriginFetch",
    "_execution_parent_plan_branch",
    "_integrated_plan_recorded",
    "_commit_ref",
    "_target_ref",
    "_combined_diff_verdict",
    "_fetch_refspecs_error",
    "_resolve_branch_ref",
    "_resolve_non_head_review_ref",
    "_short_commit_sha",
    "_resolve_review_commit",
    "_has_origin_remote",
    "_unfetched_branch_message",
    "_origin_refs_error",
    "_resolve_effective_diff_refs",
    "_read_ledger_rows",
    "_execution_effective_diff",
)

COMBINED_BASE_REEXPORTS = (
    "OriginFetch",
    "_integrated_plan_recorded",
    "_commit_ref",
    "_target_ref",
    "_combined_diff_verdict",
)

CHILD_BRANCH_REEXPORTS = (
    "_list_child_branches",
    "_snapshot_child_branches",
    "_discover_child_branch",
)


def _all_imported_targets(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module:
                targets.add(module)
            for alias in node.names:
                targets.add(f"{module}.{alias.name}" if module else alias.name)
    return targets


def _matches_forbidden(target: str, forbidden_prefixes: tuple[str, ...]) -> bool:
    return any(target == prefix or target.startswith(f"{prefix}.") for prefix in forbidden_prefixes)


def test_review_target_has_no_flow_or_entrypoint_imports() -> None:
    forbidden = ("sandbox_executor.flow", "sandbox_executor.entrypoint")
    imported = _all_imported_targets(SRC_ROOT / "review_target.py")
    offenders = sorted(target for target in imported if _matches_forbidden(target, forbidden))
    assert offenders == []


def test_git_ref_helpers_has_no_upward_imports() -> None:
    forbidden = (
        "sandbox_executor.flow",
        "sandbox_executor.entrypoint",
        "sandbox_executor.review_target",
        "sandbox_executor.review_ensemble",
        "sandbox_executor.review_report",
        "sandbox_executor.knowledge",
    )
    imported = _all_imported_targets(SRC_ROOT / "git_ref_helpers.py")
    offenders = sorted(target for target in imported if _matches_forbidden(target, forbidden))
    assert offenders == []


@pytest.mark.parametrize("name", MOVED_TO_GIT_REF_HELPERS)
def test_flow_git_refs_reexports_leaf_symbol_with_identity(name: str) -> None:
    assert getattr(git_refs, name) is getattr(git_ref_helpers, name)


@pytest.mark.parametrize("name", COMBINED_BASE_REEXPORTS)
def test_flow_combined_base_reexports_leaf_symbol_with_identity(name: str) -> None:
    assert getattr(combined_base, name) is getattr(git_ref_helpers, name)


@pytest.mark.parametrize("name", CHILD_BRANCH_REEXPORTS)
def test_flow_git_refs_reexports_child_branch_symbol_with_identity(name: str) -> None:
    assert getattr(git_refs, name) is getattr(git_refs_child_branches, name)


def test_resolve_branch_uses_git_ref_helpers_without_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    full_sha = "a" * 40
    calls: list[tuple[str, str, bool]] = []

    def fake_resolve_commit(repo_dir: str, branch: str, fetch: bool = True) -> str:
        calls.append((repo_dir, branch, fetch))
        return full_sha[:12]

    def fake_run_git(args: list[str], cwd: str = "", check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(["git", *args], 0, stdout=f"{full_sha}\n", stderr="")

    monkeypatch.setattr(review_target, "workspace_mounted", lambda: False)
    monkeypatch.setattr(git_ref_helpers, "_resolve_review_commit", fake_resolve_commit)
    monkeypatch.setattr(review_target, "run_git", fake_run_git)

    resolved = review_target._resolve_branch("/tmp/repo", "feature/demo")

    assert resolved == review_target.ReviewTarget(raw="feature/demo", head_branch="feature/demo", head_sha=full_sha)
    assert calls == [("/tmp/repo", "feature/demo", True)]


def test_classify_target_diff_uses_git_ref_helpers_for_execution_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str, str]] = []

    def fake_effective_diff(repo_dir: str, branch: str, target_branch: str = "main") -> tuple[bool | None, str]:
        seen.append((repo_dir, branch, target_branch))
        return True, "2 changed path(s) on origin"

    monkeypatch.setattr(git_ref_helpers, "_execution_effective_diff", fake_effective_diff)

    verdict, detail = review_target._classify_target_diff(
        "/tmp/repo",
        "I-1-demo/P-2-demo/E-3-demo/_",
        "main",
    )

    assert verdict is review_target.DiffVerdict.VERIFIED
    assert detail == "2 changed path(s) on origin"
    assert seen == [("/tmp/repo", "I-1-demo/P-2-demo/E-3-demo/_", "main")]
