from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from sandbox_executor.flow.review.decomposed_parent_scope import (
    ChildApprovalRecord,
    classify_parent_review_scope,
    is_parent_bookkeeping_path,
)
from sandbox_executor.flow.stages.integration import CHILD_ROW_KEYS, _superseding_row
from sandbox_executor.git import run_git


@dataclass(frozen=True)
class DecomposedRepoFixture:
    repo_dir: str
    base_ref: str
    parent_head: str
    child_a_merge: str
    child_b_merge: str
    children_progress: list[dict[str, object]]


def _write_and_commit(repo_dir: Path, files: dict[str, str | None], message: str) -> str:
    for rel_path, content in files.items():
        target = repo_dir / rel_path
        if content is None:
            target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
    run_git(["add", "-A"], cwd=str(repo_dir))
    run_git(["commit", "-m", message], cwd=str(repo_dir))
    return run_git(["rev-parse", "HEAD"], cwd=str(repo_dir)).stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    run_git(["init", "-b", "main"], cwd=str(repo_dir))
    run_git(["config", "user.name", "Test Bot"], cwd=str(repo_dir))
    run_git(["config", "user.email", "test@example.com"], cwd=str(repo_dir))
    _write_and_commit(
        repo_dir,
        {
            "src/base.py": "BASE = 1\n",
            "src/obsolete.py": "OLD = True\n",
        },
        "initial base commit",
    )
    return repo_dir


def _merge_child(repo_dir: Path, plan_branch: str, child_branch: str, files: dict[str, str | None], msg: str) -> str:
    run_git(["checkout", "-b", child_branch, plan_branch], cwd=str(repo_dir))
    _write_and_commit(repo_dir, files, msg)
    run_git(["checkout", plan_branch], cwd=str(repo_dir))
    run_git(["merge", "--no-ff", child_branch, "-m", f"merge {child_branch}"], cwd=str(repo_dir))
    return run_git(["rev-parse", "HEAD"], cwd=str(repo_dir)).stdout.strip()


def _build_decomposed_fixture(
    tmp_path: Path,
    extra_parent_files: dict[str, str | None] | None = None,
    delete_in_child_b: bool = False,
) -> DecomposedRepoFixture:
    repo_dir = _init_repo(tmp_path)
    base_sha = run_git(["rev-parse", "HEAD"], cwd=str(repo_dir)).stdout.strip()
    run_git(["checkout", "-b", "plan", "main"], cwd=str(repo_dir))
    child_a_merge = _merge_child(repo_dir, "plan", "child-a", {"src/child_a.py": "A = 1\n"}, "add child_a")
    child_b_files: dict[str, str | None] = {"src/child_b.py": "B = 2\n"}
    if delete_in_child_b:
        child_b_files["src/obsolete.py"] = None
    child_b_merge = _merge_child(repo_dir, "plan", "child-b", child_b_files, "add child_b")
    run_git(["checkout", "-b", "parent-exec", "plan"], cwd=str(repo_dir))
    bookkeeping: dict[str, str | None] = {
        "plans/P-1.md": "# Plan\n",
        "executions/E-1.md": "# Execution\n",
        "holon-knowledge/ledger/executions.jsonl": '{"entry_type":"summary"}\n',
    }
    if extra_parent_files:
        bookkeeping.update(extra_parent_files)
    parent_head = _write_and_commit(repo_dir, bookkeeping, "parent bookkeeping and integration")
    children_progress: list[dict[str, object]] = [
        {
            "slug": "child-a",
            "merge_commit": child_a_merge,
            "approval_fingerprint": "fp-child-a-111",
            "pr_number": 101,
        },
        {
            "slug": "child-b",
            "merge_commit": child_b_merge,
            "approval_fingerprint": "fp-child-b-222",
            "pr_number": 102,
        },
    ]
    return DecomposedRepoFixture(
        repo_dir=str(repo_dir),
        base_ref=base_sha,
        parent_head=parent_head,
        child_a_merge=child_a_merge,
        child_b_merge=child_b_merge,
        children_progress=children_progress,
    )


def test_scoped_one_reviewer_when_parent_matches_approved_children_and_bookkeeping(tmp_path: Path) -> None:
    fixture = _build_decomposed_fixture(tmp_path)
    decision = classify_parent_review_scope(
        fixture.repo_dir,
        fixture.base_ref,
        fixture.parent_head,
        fixture.children_progress,
    )
    assert decision.mode == "scoped_one_reviewer"
    assert decision.reviewer_count == 1
    assert decision.run_full_pipeline is True
    assert decision.unapproved_paths == ()
    assert decision.integration_delta_paths == (
        "executions/E-1.md",
        "holon-knowledge/ledger/executions.jsonl",
        "plans/P-1.md",
    )
    assert decision.child_approvals == (
        ChildApprovalRecord("child-a", fixture.child_a_merge, "fp-child-a-111", 101),
        ChildApprovalRecord("child-b", fixture.child_b_merge, "fp-child-b-222", 102),
    )


def test_full_review_when_parent_adds_or_modifies_unapproved_non_bookkeeping_file(tmp_path: Path) -> None:
    fixture = _build_decomposed_fixture(
        tmp_path,
        extra_parent_files={"src/unapproved.py": "EXTRA = 1\n", "src/base.py": "BASE = 2\n"},
    )
    decision = classify_parent_review_scope(
        fixture.repo_dir,
        fixture.base_ref,
        fixture.parent_head,
        fixture.children_progress,
    )
    assert decision.mode == "full"
    assert decision.reviewer_count == 3
    assert decision.run_full_pipeline is True
    assert decision.unapproved_paths == ("src/base.py", "src/unapproved.py")


def test_full_review_when_child_lacks_approval_fingerprint(tmp_path: Path) -> None:
    fixture = _build_decomposed_fixture(tmp_path)
    fixture.children_progress[1]["approval_fingerprint"] = ""
    decision = classify_parent_review_scope(
        fixture.repo_dir,
        fixture.base_ref,
        fixture.parent_head,
        fixture.children_progress,
    )
    assert decision.mode == "full"
    assert decision.reviewer_count == 3
    assert decision.run_full_pipeline is True
    assert "approval_fingerprint" in decision.reason


def test_full_review_when_child_lacks_merge_commit(tmp_path: Path) -> None:
    fixture = _build_decomposed_fixture(tmp_path)
    fixture.children_progress[0]["merge_commit"] = None
    decision = classify_parent_review_scope(
        fixture.repo_dir,
        fixture.base_ref,
        fixture.parent_head,
        fixture.children_progress,
    )
    assert decision.mode == "full"
    assert decision.reviewer_count == 3
    assert decision.run_full_pipeline is True
    assert "merge_commit" in decision.reason


def test_full_review_when_parent_modifies_approved_child_file_beyond_child_change(tmp_path: Path) -> None:
    fixture = _build_decomposed_fixture(
        tmp_path,
        extra_parent_files={"src/child_a.py": "A = 1\nEXTRA_ON_PARENT = 99\n"},
    )
    decision = classify_parent_review_scope(
        fixture.repo_dir,
        fixture.base_ref,
        fixture.parent_head,
        fixture.children_progress,
    )
    assert decision.mode == "full"
    assert decision.reviewer_count == 3
    assert decision.run_full_pipeline is True
    assert decision.unapproved_paths == ("src/child_a.py",)


def test_superseding_row_preserves_child_approval_fingerprint() -> None:
    assert "approval_fingerprint" in CHILD_ROW_KEYS
    summary_row = {"entry_type": "summary", "execution_id": "E-1", "ledger_revision": 1}
    payload = {
        "plan_branch": "I-1/P-1/_",
        "children_progress": [
            {
                "slug": "child-a",
                "intent_branch": "I-a",
                "execution_branch": "I-a/P-a/E-a/_",
                "pr_number": 10,
                "pr_url": "https://example.test/pr/10",
                "merge_commit": "abc123",
                "approval_fingerprint": "fp-abc123",
            },
            {
                "slug": "child-b",
                "intent_branch": "I-b",
                "execution_branch": "I-b/P-b/E-b/_",
                "pr_number": 11,
                "pr_url": "https://example.test/pr/11",
                "merge_commit": "def456",
            },
        ],
    }
    row = _superseding_row(summary_row, payload)
    assert row["children"][0]["approval_fingerprint"] == "fp-abc123"
    assert row["children"][1]["approval_fingerprint"] is None


def test_fail_closed_on_empty_children_and_invalid_refs(tmp_path: Path) -> None:
    fixture = _build_decomposed_fixture(tmp_path)
    empty_decision = classify_parent_review_scope(fixture.repo_dir, fixture.base_ref, fixture.parent_head, [])
    assert empty_decision.mode == "full"
    assert empty_decision.reviewer_count == 3
    assert empty_decision.run_full_pipeline is True

    bad_base = classify_parent_review_scope(
        fixture.repo_dir,
        "--option-ref",
        fixture.parent_head,
        fixture.children_progress,
    )
    assert bad_base.mode == "full"
    assert bad_base.reviewer_count == 3
    assert bad_base.run_full_pipeline is True

    fixture.children_progress[0]["merge_commit"] = "0000000000000000000000000000000000000000"
    bad_commit = classify_parent_review_scope(
        fixture.repo_dir,
        fixture.base_ref,
        fixture.parent_head,
        fixture.children_progress,
    )
    assert bad_commit.mode == "full"
    assert bad_commit.reviewer_count == 3
    assert bad_commit.run_full_pipeline is True


def test_child_file_deletion_stays_scoped_and_worktree_stays_untouched(tmp_path: Path) -> None:
    fixture = _build_decomposed_fixture(tmp_path, delete_in_child_b=True)
    run_git(["checkout", "main"], cwd=fixture.repo_dir)
    head_before = run_git(["rev-parse", "HEAD"], cwd=fixture.repo_dir).stdout.strip()
    status_before = run_git(["status", "--porcelain"], cwd=fixture.repo_dir).stdout

    decision = classify_parent_review_scope(
        fixture.repo_dir,
        fixture.base_ref,
        fixture.parent_head,
        fixture.children_progress,
    )

    head_after = run_git(["rev-parse", "HEAD"], cwd=fixture.repo_dir).stdout.strip()
    status_after = run_git(["status", "--porcelain"], cwd=fixture.repo_dir).stdout
    assert decision.mode == "scoped_one_reviewer"
    assert decision.reviewer_count == 1
    assert decision.run_full_pipeline is True
    assert decision.unapproved_paths == ()
    assert head_after == head_before
    assert status_after == status_before


def test_is_parent_bookkeeping_path_normalizes_separators_and_dot_prefix() -> None:
    assert is_parent_bookkeeping_path("plans/P-1.md") is True
    assert is_parent_bookkeeping_path("./executions/E-1.md") is True
    assert is_parent_bookkeeping_path(".\\holon-knowledge\\ledger\\executions.jsonl") is True
    assert is_parent_bookkeeping_path("src/plans/not_bookkeeping.py") is False
