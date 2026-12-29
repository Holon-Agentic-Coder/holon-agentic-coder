from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from sandbox_executor.flow import stage5

from tests.flow.test_stage5_target_content import (
    EXECUTION_BRANCH,
    OWN,
    PART,
    PLAN_BRANCH,
    _commit,
    _context,
    _git,
)
from tests.flow.test_stage5_target_content import repo as repo

HIDDEN = "src/hidden.py"


def _parents(repo: Path) -> list[str]:
    stored = _git(repo, "--no-replace-objects", "cat-file", "commit", "HEAD").split("\n\n")[0]
    return [line.removeprefix("parent ") for line in stored.splitlines() if line.startswith("parent ")]


def _move_head_to(repo: Path, tree_of: str, *parents: str) -> None:
    commits = [_git(repo, "rev-parse", parent) for parent in parents]
    linked = [argument for commit in commits for argument in ("-p", commit)]
    head = _git(repo, "commit-tree", f"{tree_of}^{{tree}}", *linked, "-m", "another shape")
    _git(repo, "reset", "-q", "--hard", head)
    assert _parents(repo) == commits


def _plain_commit(repo: Path) -> None:
    before = _git(repo, "rev-parse", "HEAD")
    _commit(repo, HIDDEN, "hidden\n")
    assert _parents(repo) == [before]


def _target_as_first_parent(repo: Path) -> None:
    _plain_commit(repo)
    _move_head_to(repo, "HEAD", "main", "HEAD")


HISTORIES = {"plain commit": _plain_commit, "target commit as first parent": _target_as_first_parent}


def _named_files(repo: Path) -> tuple[bool, tuple[str, ...]]:
    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))
    return readiness.ready, readiness.out_of_scope_files


@pytest.mark.parametrize("history", HISTORIES.values(), ids=HISTORIES.keys())
def test_a_file_outside_the_touch_set_is_named_whatever_the_history_looks_like(
    repo: Path, history: Callable[[Path], None]
) -> None:
    history(repo)

    assert _named_files(repo) == (False, (HIDDEN,))


def test_a_second_branch_named_like_a_part_does_not_make_a_flow_split(repo: Path) -> None:
    _git(repo, "checkout", "-q", PLAN_BRANCH)
    _commit(repo, HIDDEN, "hidden\n")
    _git(repo, "push", "-q", "origin", PLAN_BRANCH, f"main:refs/heads/{PART}")
    _git(repo, "checkout", "-q", "-B", EXECUTION_BRANCH)
    _commit(repo, OWN, "own\n")

    assert _named_files(repo) == (False, (HIDDEN,))


def test_a_healthy_unsplit_flow_is_ready(repo: Path) -> None:
    assert _named_files(repo) == (True, ())
