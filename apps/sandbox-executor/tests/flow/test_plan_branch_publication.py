from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from sandbox_executor.flow import stage5
from sandbox_executor.flow.context import FlowStage, StageResult
from sandbox_executor.flow.target_sync_hooks import at_stage_boundary
from sandbox_executor.flow.target_sync_result import SyncBoundary

from tests.flow.test_stage5_target_content import (
    EXECUTION_BRANCH,
    OWN,
    PLAN_BRANCH,
    TAKEN,
    _commit,
    _context,
    _git,
    _record_a_split,
    _tree_of_the_plan_after,
)
from tests.flow.test_stage5_target_content import repo as repo

HIDDEN = "src/hidden.py"
CHILD = "src/child.py"
PLAN_FILE = "plans/I-1-demo/P-2-ANA-G4N.md"
LEDGER_ROW = "holon-knowledge/ledger/pending/plans/I-1-demo.jsonl"


def _move_target(repo: Path) -> None:
    other = repo.parent / "other"
    subprocess.run(["git", "clone", "-q", "--no-hardlinks", str(repo.parent / "origin.git"), str(other)], check=True)
    _commit(other, "src/of_main.py", "main\n")
    _git(other, "push", "-q", "origin", "main")
    _git(repo, "fetch", "-q", "origin")


def _start_stage_3_again(repo: Path, lines: list[str] | None = None) -> StageResult | None:
    _move_target(repo)
    context = _context(repo, scope=[OWN])
    if lines is not None:
        context.log = lines.append
    return at_stage_boundary(context, FlowStage.EXECUTE, SyncBoundary.STAGE_START)


def _published_files(repo: Path) -> set[str]:
    origin = repo.parent / "origin.git"
    return set(_git(origin, "ls-tree", "-r", "--name-only", PLAN_BRANCH).splitlines())


def _publish_child_code(repo: Path) -> None:
    _git(repo, "checkout", "-q", PLAN_BRANCH)
    _commit(repo, CHILD, "child\n")
    _git(repo, "push", "-q", "origin", PLAN_BRANCH)


def test_code_only_the_local_plan_branch_holds_is_not_published(repo: Path) -> None:
    _commit(repo, HIDDEN, "hidden\n")
    moved = _git(repo, "rev-parse", "HEAD")
    _git(repo, "branch", "-f", PLAN_BRANCH, moved)
    lines: list[str] = []

    failure = _start_stage_3_again(repo, lines)

    assert failure is None
    assert "src/of_main.py" in _published_files(repo) and HIDDEN not in _published_files(repo)
    assert any(moved[:12] in line and HIDDEN in line for line in lines)


def _at_the_change(_repo: Path, hidden: str) -> str:
    return hidden


def _after_it_was_taken_back(repo: Path, hidden: str) -> str:
    return _tree_of_the_plan_after(repo, hidden)


def _at_a_merge_that_joins_it(repo: Path, hidden: str) -> str:
    return _tree_of_the_plan_after(repo, PLAN_BRANCH, hidden)


@pytest.mark.parametrize("split", [False, True], ids=["one flow", "split"])
@pytest.mark.parametrize(
    "place",
    [_at_the_change, _after_it_was_taken_back, _at_a_merge_that_joins_it],
    ids=["at the change", "taken back", "joined"],
)
def test_a_history_that_holds_the_code_is_not_published(
    repo: Path, place: Callable[[Path, str], str], split: bool
) -> None:
    if split:
        _record_a_split(repo)
    _git(repo, "checkout", "-q", "-B", EXECUTION_BRANCH, PLAN_BRANCH)
    _commit(repo, HIDDEN, "hidden\n")
    hidden = _git(repo, "rev-parse", "HEAD")
    _git(repo, "branch", "-f", PLAN_BRANCH, place(repo, hidden))
    assert _git(repo, "merge-base", "--is-ancestor", hidden, PLAN_BRANCH) == ""

    assert _start_stage_3_again(repo) is None

    assert hidden not in _git(repo.parent / "origin.git", "rev-list", PLAN_BRANCH).split()
    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))
    assert (readiness.ready, readiness.out_of_scope_files) == (False, (HIDDEN,))


def test_code_inside_a_merge_of_the_target_is_not_published(repo: Path) -> None:
    _git(repo, "checkout", "-q", PLAN_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "--no-commit", "main")
    (repo / HIDDEN).write_text("hidden\n")
    _git(repo, "add", "--", HIDDEN)
    _git(repo, "commit", "-q", "-m", "sync: merge main")

    assert _start_stage_3_again(repo) is None
    assert "src/of_main.py" in _published_files(repo) and HIDDEN not in _published_files(repo)


def test_a_merged_child_change_taken_back_locally_stays_published(repo: Path) -> None:
    _publish_child_code(repo)
    _git(repo, "rm", "-q", "--", CHILD)
    _git(repo, "commit", "-q", "-m", "take the child back")

    assert _start_stage_3_again(repo) is None
    assert {CHILD, "src/of_main.py"} <= _published_files(repo)


def test_code_on_a_plan_branch_origin_does_not_know_stops_with_the_reason(repo: Path) -> None:
    _git(repo, "checkout", "-q", PLAN_BRANCH)
    _commit(repo, HIDDEN, "hidden\n")
    _git(repo, "push", "-q", "origin", f":refs/heads/{PLAN_BRANCH}")

    failure = _start_stage_3_again(repo)

    assert failure is not None and HIDDEN in str(failure.error) and "is not on origin" in str(failure.error)
    assert not _git(repo, "ls-remote", "origin", f"refs/heads/{PLAN_BRANCH}")


@pytest.mark.parametrize("split", [False, True], ids=["one part", "with a merged child"])
def test_unpushed_plan_commits_are_still_published(repo: Path, split: bool) -> None:
    if split:
        _publish_child_code(repo)
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "src/added_by_main.py", "main\n")
    _git(repo, "rm", "-q", "--", TAKEN)
    _git(repo, "commit", "-q", "-m", "delete on main")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", PLAN_BRANCH)
    _commit(repo, PLAN_FILE, "plan\n")
    _commit(repo, LEDGER_ROW, "{}\n")
    _git(repo, "merge", "-q", "--no-ff", "-m", "sync: merge main", "main")
    unpushed = _git(repo, "rev-parse", "HEAD")

    assert _start_stage_3_again(repo) is None
    assert _git(repo.parent / "origin.git", "merge-base", "--is-ancestor", unpushed, PLAN_BRANCH) == ""
    assert {PLAN_FILE, LEDGER_ROW, "src/of_main.py"} <= _published_files(repo)
    assert (CHILD in _published_files(repo)) is split
