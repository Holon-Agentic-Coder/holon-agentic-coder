from __future__ import annotations

import dataclasses
import subprocess
from pathlib import Path

import pytest
from sandbox_executor.flow.github.ci_final_head import check_final_head_ci
from sandbox_executor.flow.github.ci_final_head_rerun import (
    _bookkeeping_only,
    _git_changed_paths,
    _pr_own_changed_paths,
)

from tests.shallow_wrapper_helpers import checked_git
from tests.test_final_head_timing_rerun import BRANCH, GATE, RerunFakes, _check, _ctx, _status

GIT_IDENTITY = (
    "-c",
    "user.name=Test",
    "-c",
    "user.email=test@example.com",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "core.hooksPath=/dev/null",
)
BOOKKEEPING_FILES = ["executions/E-1.md", "holon-knowledge/ledger/pending/row.json", "plans/x.md"]


def _commit(repo: Path, files: dict[str, str], message: str) -> None:
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    checked_git(repo, "add", "--", *files)
    checked_git(repo, *GIT_IDENTITY, "commit", "-q", "-m", message)


def _change_main_and_return_to_pr(repo: Path, files: dict[str, str]) -> None:
    checked_git(repo, "checkout", "-q", "main")
    _commit(repo, files, "main moves on")
    checked_git(repo, "checkout", "-q", "pr")


@pytest.fixture
def pr_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    checked_git(repo, "init", "-q", "-b", "main")
    _commit(repo, {"src/app.py": "app\n", "src/shared.py": "shared\n"}, "base")
    checked_git(repo, "checkout", "-q", "-b", "pr")
    _commit(repo, {"src/feature.py": "feature\n"}, "own feature")
    approved = checked_git(repo, "rev-parse", "HEAD")
    _change_main_and_return_to_pr(repo, {"src/main_only.py": "main\n", "docs/guide.md": "guide\n"})
    return repo, approved


def _merge_main_resolving_shared(repo: Path) -> None:
    merge = subprocess.run(["git", *GIT_IDENTITY, "merge", "-q", "--no-edit", "main"], cwd=repo, capture_output=True)
    assert merge.returncode != 0
    (repo / "src/shared.py").write_text("resolved by hand\n")
    checked_git(repo, "add", "src/shared.py")
    checked_git(repo, *GIT_IDENTITY, "commit", "-q", "--no-edit")


def _own_paths_after_merging_main(
    repo: Path, approved: str, own_files: dict[str, str] | None = None
) -> list[str] | None:
    checked_git(repo, *GIT_IDENTITY, "merge", "-q", "--no-edit", "main")
    if own_files:
        _commit(repo, own_files, "after the merge")
    return _pr_own_changed_paths(str(repo), {})(approved, checked_git(repo, "rev-parse", "HEAD"))


def test_a_clean_merge_of_main_lists_no_own_paths(pr_repo: tuple[Path, str]) -> None:
    repo, approved = pr_repo
    assert _own_paths_after_merging_main(repo, approved) == []
    assert _git_changed_paths(str(repo), {})(approved, checked_git(repo, "rev-parse", "HEAD")) == [
        "docs/guide.md",
        "src/main_only.py",
    ]


def test_bookkeeping_after_a_clean_merge_stays_bookkeeping_only(pr_repo: tuple[Path, str]) -> None:
    repo, approved = pr_repo
    bookkeeping = dict.fromkeys(BOOKKEEPING_FILES, "note\n")
    assert _own_paths_after_merging_main(repo, approved, bookkeeping) == BOOKKEEPING_FILES


def test_an_own_code_commit_after_approval_is_listed(pr_repo: tuple[Path, str]) -> None:
    repo, approved = pr_repo
    assert _own_paths_after_merging_main(repo, approved, {"src/app.py": "app changed\n"}) == ["src/app.py"]


def test_a_conflict_resolved_in_the_merge_after_an_own_commit_is_listed(pr_repo: tuple[Path, str]) -> None:
    repo, approved = pr_repo
    _commit(repo, {"src/shared.py": "pr side\n"}, "own shared change")
    _change_main_and_return_to_pr(repo, {"src/shared.py": "main side\n"})
    _merge_main_resolving_shared(repo)
    assert "src/shared.py" in (
        _pr_own_changed_paths(str(repo), {})(approved, checked_git(repo, "rev-parse", "HEAD")) or []
    )


def test_a_conflict_resolution_alone_is_listed_through_the_combined_diff(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    checked_git(repo, "init", "-q", "-b", "main")
    _commit(repo, {"src/shared.py": "shared\n"}, "base")
    checked_git(repo, "checkout", "-q", "-b", "pr")
    _commit(repo, {"src/shared.py": "pr side\n"}, "own shared change before approval")
    approved = checked_git(repo, "rev-parse", "HEAD")
    _change_main_and_return_to_pr(repo, {"src/shared.py": "main side\n", "src/main_only.py": "main\n"})
    _merge_main_resolving_shared(repo)
    assert _pr_own_changed_paths(str(repo), {})(approved, checked_git(repo, "rev-parse", "HEAD")) == ["src/shared.py"]


def test_an_unknown_revision_fails_closed(pr_repo: tuple[Path, str]) -> None:
    repo, _approved = pr_repo
    assert _pr_own_changed_paths(str(repo), {})("0" * 40, checked_git(repo, "rev-parse", "HEAD")) is None


def _beside_approved_head(repo: Path, files: dict[str, str]) -> str:
    checked_git(repo, "checkout", "-q", "-b", "approved")
    _commit(repo, files, "approved side")
    approved = checked_git(repo, "rev-parse", "HEAD")
    checked_git(repo, "checkout", "-q", "pr")
    return approved


def test_a_beside_approved_head_with_only_bookkeeping_lists_only_the_branch_changes(pr_repo: tuple[Path, str]) -> None:
    repo, _approved = pr_repo
    approved = _beside_approved_head(repo, {"plans/approved.md": "note\n"})
    _commit(repo, {"executions/E-1.md": "note\n"}, "bookkeeping")
    assert _git_changed_paths(str(repo), {})(approved, checked_git(repo, "rev-parse", "HEAD")) == ["executions/E-1.md"]
    assert _pr_own_changed_paths(str(repo), {})(approved, checked_git(repo, "rev-parse", "HEAD")) == [
        "executions/E-1.md"
    ]


def test_a_rewrite_that_dropped_approved_code_is_not_bookkeeping_only(pr_repo: tuple[Path, str]) -> None:
    repo, _approved = pr_repo
    approved = _beside_approved_head(repo, {"src/fix.py": "fix\n"})
    _commit(repo, {"plans/x.md": "note\n"}, "bookkeeping")
    paths = _git_changed_paths(str(repo), {})(approved, checked_git(repo, "rev-parse", "HEAD"))
    assert paths == ["plans/x.md", "src/fix.py"]
    assert not _bookkeeping_only(paths)
    assert not _bookkeeping_only(_pr_own_changed_paths(str(repo), {})(approved, checked_git(repo, "rev-parse", "HEAD")))


def test_a_target_side_approved_head_with_code_keeps_the_tree_diff(pr_repo: tuple[Path, str]) -> None:
    repo, _approved = pr_repo
    paths = _git_changed_paths(str(repo), {})(
        checked_git(repo, "rev-parse", "main"), checked_git(repo, "rev-parse", "HEAD")
    )
    assert paths == ["docs/guide.md", "src/feature.py", "src/main_only.py"]


def test_an_approved_side_with_code_and_bookkeeping_after_merging_main_uses_three_dot(
    pr_repo: tuple[Path, str],
) -> None:
    repo, _approved = pr_repo
    approved = _beside_approved_head(repo, {"src/fix.py": "fix\n", "plans/approved.md": "note\n"})
    checked_git(repo, *GIT_IDENTITY, "merge", "-q", "--no-edit", "main")
    assert _git_changed_paths(str(repo), {})(approved, checked_git(repo, "rev-parse", "HEAD")) == [
        "docs/guide.md",
        "src/fix.py",
        "src/main_only.py",
    ]
    assert _pr_own_changed_paths(str(repo), {})(approved, checked_git(repo, "rev-parse", "HEAD")) == ["src/fix.py"]


def test_an_unknown_revision_fails_closed_for_the_plain_listing(pr_repo: tuple[Path, str]) -> None:
    repo, _approved = pr_repo
    assert _git_changed_paths(str(repo), {})("0" * 40, checked_git(repo, "rev-parse", "HEAD")) is None


def _timing_gate_check_after_merging_main(
    repo: Path, approved: str, own_files: dict[str, str]
) -> tuple[RerunFakes, dict]:
    checked_git(repo, *GIT_IDENTITY, "merge", "-q", "--no-edit", "main")
    _commit(repo, own_files, "after the merge")
    fakes = RerunFakes(
        _status([_check("macos-unit", "fail")]),
        _status([_check("macos-unit", "pass")]),
        steps={"macos-unit": [GATE]},
        approved=approved,
        final=checked_git(repo, "rev-parse", "HEAD"),
    )
    seams = dataclasses.replace(fakes.seams(), changed_paths=None)
    return fakes, check_final_head_ci(_ctx(repo), str(repo), BRANCH, seams)


def test_a_timing_gate_failure_after_a_clean_merge_of_main_is_rerun(pr_repo: tuple[Path, str]) -> None:
    repo, approved = pr_repo
    fakes, record = _timing_gate_check_after_merging_main(repo, approved, dict.fromkeys(BOOKKEEPING_FILES, "note\n"))
    assert record["state"] == "success"
    assert record["timing_rerun"]["attempted"] is True
    assert fakes.dispatched == [_check("macos-unit", "fail")["link"].split("/runs/")[1].split("/")[0]]
    assert fakes.diff_calls == []


def test_a_timing_gate_failure_after_an_own_code_commit_is_not_rerun(pr_repo: tuple[Path, str]) -> None:
    repo, approved = pr_repo
    fakes, record = _timing_gate_check_after_merging_main(repo, approved, {"src/app.py": "app changed\n"})
    assert fakes.dispatched == []
    assert record["state"] != "success"
