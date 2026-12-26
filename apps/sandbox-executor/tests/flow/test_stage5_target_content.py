from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from sandbox_executor.flow import stage5
from sandbox_executor.flow.context import FlowContext

PLAN_BRANCH = "I-1-demo/P-2-ANA-G4N/_"
EXECUTION_BRANCH = "I-1-demo/P-2-ANA-G4N/E-3-ANA-G4N/_"
TAKEN = "src/taken.py"
OWN = "src/own.py"


def _git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=Holon Test", "-c", "user.email=test@holon.invalid", "-c", "commit.gpgsign=false"]
    result = subprocess.run(["git", *identity, *args], cwd=repo, capture_output=True, text=True, check=True)
    return result.stdout.strip()


def _commit(repo: Path, path: str, text: str) -> None:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text)
    _git(repo, "add", "--", path)
    _git(repo, "commit", "-q", "-m", f"change {path}")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    _git(work, "remote", "add", "origin", str(origin))
    _commit(work, TAKEN, "old\n")
    _git(work, "branch", PLAN_BRANCH)
    _git(work, "checkout", "-q", "-b", EXECUTION_BRANCH, PLAN_BRANCH)
    _commit(work, OWN, "own\n")
    _commit(work, TAKEN, "new\n")
    _git(work, "checkout", "-q", "main")
    _commit(work, TAKEN, "middle\n")
    _commit(work, TAKEN, "new\n")
    _git(work, "push", "-q", "origin", "main")
    _git(work, "checkout", "-q", EXECUTION_BRANCH)
    _git(work, "merge", "-q", "--no-ff", "-m", "merge main", "main")
    return work


def _context(repo: Path, **intent: object) -> FlowContext:
    return FlowContext(
        target_worktree=str(repo),
        plan_branch=PLAN_BRANCH,
        execution_branch=EXECUTION_BRANCH,
        intent_data={"target_branch": "main", **intent},
    )


def _changed(repo: Path) -> list[str]:
    files, _head, error = stage5._stage5_diff_files(_context(repo))
    assert error is None
    return files


def test_a_file_the_target_branch_holds_with_the_same_content_is_not_a_change(repo: Path) -> None:
    assert _changed(repo) == [OWN]


def test_stage_5_is_ready_when_only_a_file_taken_over_by_the_target_lies_outside_the_touch_set(repo: Path) -> None:
    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))

    assert (readiness.ready, readiness.out_of_scope_files) == (True, ())


@pytest.mark.parametrize(
    "content",
    ["old\n", "middle\n", "other\n"],
    ids=["back to the version of the plan", "back to a later old version of the target", "edited again"],
)
def test_a_file_that_differs_from_the_target_stays_a_change(repo: Path, content: str) -> None:
    _commit(repo, TAKEN, content)

    assert _changed(repo) == [OWN, TAKEN]


def test_a_deleted_file_stays_a_change(repo: Path) -> None:
    _git(repo, "rm", "-q", "--", TAKEN)
    _git(repo, "commit", "-q", "-m", "delete")

    assert _changed(repo) == [OWN, TAKEN]


def test_a_renamed_file_stays_a_change_under_both_names(repo: Path) -> None:
    _git(repo, "mv", TAKEN, "src/moved.py")
    _git(repo, "commit", "-q", "-m", "rename")

    assert _changed(repo) == ["src/moved.py", OWN, TAKEN]


def test_a_mode_change_stays_a_change(repo: Path) -> None:
    _git(repo, "update-index", "--chmod=+x", TAKEN)
    _git(repo, "commit", "-q", "-m", "mode")

    assert _changed(repo) == [OWN, TAKEN]


def test_a_target_branch_missing_on_origin_changes_nothing(repo: Path) -> None:
    _git(repo.parent / "origin.git", "update-ref", "-d", "refs/heads/main")

    assert _changed(repo) == [OWN, TAKEN]


def test_an_unreadable_origin_changes_nothing(repo: Path) -> None:
    _git(repo, "remote", "set-url", "origin", str(repo.parent / "gone.git"))

    assert _changed(repo) == [OWN, TAKEN]


def test_local_references_cannot_hide_a_change(repo: Path) -> None:
    _commit(repo, TAKEN, "other\n")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "branch", "-f", "main", "HEAD")

    assert _changed(repo) == [OWN, TAKEN]
