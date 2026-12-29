from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from sandbox_executor.worktree_head import (
    ReattachStatus,
    head_guard,
    read_head_state,
    reattach_branch,
    restore_branch,
    worktree_holding_branch,
)

from tests.process_helpers import checked_git

BRANCH = "I-1-x/P-2-y/E-3-z/_"
LEDGER = Path("holon-knowledge") / "ledger" / "executions.jsonl"


def _uncommitted_state(repo: Path) -> tuple[str, str, str]:
    return (
        checked_git(repo, "status", "--porcelain", "--untracked-files=all"),
        checked_git(repo, "diff"),
        checked_git(repo, "diff", "--cached"),
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "flow"
    subprocess.run(["git", "init", "-q", "-b", BRANCH, str(path)], capture_output=True, check=True)
    (path / LEDGER).parent.mkdir(parents=True)
    (path / LEDGER).write_text('{"execution_id": "E-1"}\n', encoding="utf-8")
    (path / "app.py").write_text("print('one')\n", encoding="utf-8")
    checked_git(path, "add", "-A")
    checked_git(path, "commit", "-qm", "first")
    (path / "app.py").write_text("print('two')\n", encoding="utf-8")
    checked_git(path, "commit", "-qam", "second")
    return path


def _leave_changes_as_stage_4_does(repo: Path) -> None:
    (repo / "app.py").write_text("print('edited')\n", encoding="utf-8")
    (repo / "notes.txt").write_text("scratch\n", encoding="utf-8")
    with (repo / LEDGER).open("a", encoding="utf-8") as ledger:
        ledger.write('{"action_id": "ACT-REV-1"}\n')


def test_a_head_on_the_branch_is_left_alone(repo: Path) -> None:
    before = _uncommitted_state(repo)

    outcome = reattach_branch(str(repo), BRANCH)

    assert outcome.status is ReattachStatus.ON_BRANCH
    assert checked_git(repo, "symbolic-ref", "--short", "HEAD") == BRANCH
    assert _uncommitted_state(repo) == before


def test_a_head_detached_at_the_tip_is_reattached_and_keeps_every_uncommitted_change(repo: Path) -> None:
    tip = checked_git(repo, "rev-parse", "HEAD")
    checked_git(repo, "checkout", "-q", "--detach", "HEAD")
    _leave_changes_as_stage_4_does(repo)
    checked_git(repo, "add", "notes.txt")
    before = _uncommitted_state(repo)
    state = read_head_state(str(repo), BRANCH)
    assert state.detached_at_tip and not state.detached_elsewhere and not state.on_branch

    outcome = reattach_branch(str(repo), BRANCH)

    assert outcome.status is ReattachStatus.REATTACHED
    assert f"HEAD was detached at its tip {tip[:12]}" in outcome.message
    assert checked_git(repo, "symbolic-ref", "--short", "HEAD") == BRANCH
    assert checked_git(repo, "rev-parse", "HEAD") == tip
    assert _uncommitted_state(repo) == before
    assert '"ACT-REV-1"' in (repo / LEDGER).read_text(encoding="utf-8")


def test_a_head_detached_elsewhere_is_refused_and_nothing_changes(repo: Path) -> None:
    parent = checked_git(repo, "rev-parse", "HEAD~1")
    tip = checked_git(repo, "rev-parse", "HEAD")
    checked_git(repo, "checkout", "-q", "--detach", "HEAD~1")
    _leave_changes_as_stage_4_does(repo)
    before = _uncommitted_state(repo)

    outcome = reattach_branch(str(repo), BRANCH)

    assert outcome.status is ReattachStatus.REFUSED
    assert parent[:12] in outcome.message and tip[:12] in outcome.message and f"'{BRANCH}'" in outcome.message
    assert "refusing to re-attach" in outcome.message
    assert subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=repo).returncode != 0
    assert checked_git(repo, "rev-parse", "HEAD") == parent
    assert _uncommitted_state(repo) == before


def test_a_missing_local_branch_is_refused(repo: Path) -> None:
    checked_git(repo, "checkout", "-q", "--detach", "HEAD")

    outcome = reattach_branch(str(repo), "feature/gone")

    assert outcome.status is ReattachStatus.REFUSED
    assert "the local branch 'feature/gone' does not exist" in outcome.message


def test_another_checked_out_branch_is_refused(repo: Path) -> None:
    checked_git(repo, "checkout", "-q", "-b", "operator-work")

    outcome = reattach_branch(str(repo), BRANCH)

    assert outcome.status is ReattachStatus.REFUSED
    assert checked_git(repo, "symbolic-ref", "--short", "HEAD") == "operator-work"


def test_the_guard_names_the_step_and_reattaches_after_a_block_that_detaches(repo: Path) -> None:
    logs: list[str] = []

    with head_guard(str(repo), BRANCH, "reviewer ensemble (iteration 2)", logs.append) as guard:
        checked_git(repo, "checkout", "-q", "--detach", "HEAD")
        _leave_changes_as_stage_4_does(repo)

    assert guard.outcome is not None and guard.outcome.status is ReattachStatus.REATTACHED
    assert not guard.refused
    assert checked_git(repo, "symbolic-ref", "--short", "HEAD") == BRANCH
    assert any("reviewer ensemble (iteration 2) left the worktree HEAD detached at" in line for line in logs)
    assert "app.py" in checked_git(repo, "status", "--porcelain")


def test_the_guard_repairs_and_re_raises_the_blocks_own_exception(repo: Path) -> None:
    logs: list[str] = []

    with pytest.raises(RuntimeError, match="turn crashed"), head_guard(str(repo), BRANCH, "resolver turn", logs.append):
        checked_git(repo, "checkout", "-q", "--detach", "HEAD")
        raise RuntimeError("turn crashed")

    assert checked_git(repo, "symbolic-ref", "--short", "HEAD") == BRANCH


def test_the_guard_reports_a_refusal_when_the_block_moves_head_to_another_commit(repo: Path) -> None:
    logs: list[str] = []

    with head_guard(str(repo), BRANCH, "resolver turn", logs.append) as guard:
        checked_git(repo, "checkout", "-q", "--detach", "HEAD~1")

    assert guard.refused
    assert subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=repo).returncode != 0


def test_the_guard_is_not_armed_when_the_branch_was_not_checked_out(repo: Path) -> None:
    checked_git(repo, "checkout", "-q", "--detach", "HEAD~1")
    logs: list[str] = []

    with head_guard(str(repo), BRANCH, "reviewer ensemble", logs.append) as guard:
        pass

    assert guard.outcome is None
    assert logs == []


def test_restore_falls_back_to_a_plain_checkout_that_carries_changes(repo: Path) -> None:
    checked_git(repo, "checkout", "-q", "--detach", "HEAD~1")
    (repo / "notes.txt").write_text("scratch\n", encoding="utf-8")
    logs: list[str] = []

    restore_branch(str(repo), BRANCH, "Stage 4 review loop", logs.append)

    assert checked_git(repo, "symbolic-ref", "--short", "HEAD") == BRANCH
    assert (repo / "notes.txt").exists()
    assert any("checked out" in line for line in logs)


def test_restore_leaves_a_directory_that_is_not_a_git_worktree_alone(tmp_path: Path) -> None:
    logs: list[str] = []

    restore_branch(str(tmp_path), BRANCH, "Stage 4 review loop", logs.append)

    assert logs == []


def _detached_worktree(repo: Path, path: Path) -> Path:
    checked_git(repo, "worktree", "add", "-q", "--detach", str(path), BRANCH)
    return path


def test_a_worktree_detached_at_the_tip_stays_detached_while_another_worktree_holds_the_branch(
    repo: Path, tmp_path: Path
) -> None:
    resolver = _detached_worktree(repo, tmp_path / "resolver")
    tip = checked_git(resolver, "rev-parse", "HEAD")

    outcome = reattach_branch(str(resolver), BRANCH)

    assert outcome.status is ReattachStatus.REFUSED
    assert os.path.realpath(outcome.held_by) == os.path.realpath(repo)
    assert f"'{BRANCH}' is checked out in another worktree" in outcome.message
    assert f"stays detached at {tip[:12]}" in outcome.message
    assert subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=resolver).returncode != 0
    assert worktree_holding_branch(str(repo), BRANCH) is None


def test_a_detached_flow_worktree_with_no_other_holder_is_reattached(repo: Path, tmp_path: Path) -> None:
    checked_git(repo, "checkout", "-q", "-b", "operator-work")
    flow = _detached_worktree(repo, tmp_path / "flow-linked")

    outcome = reattach_branch(str(flow), BRANCH)

    assert outcome.status is ReattachStatus.REATTACHED
    assert outcome.held_by == ""
    assert checked_git(flow, "symbolic-ref", "--short", "HEAD") == BRANCH


def test_a_holder_whose_directory_moved_away_still_holds_the_branch(repo: Path, tmp_path: Path) -> None:
    checked_git(repo, "checkout", "-q", "--detach", "HEAD")
    holder = tmp_path / "holder"
    checked_git(repo, "worktree", "add", "-q", str(holder), BRANCH)
    holder.rename(tmp_path / "moved-away")

    outcome = reattach_branch(str(repo), BRANCH)

    assert outcome.status is ReattachStatus.REFUSED
    assert os.path.realpath(outcome.held_by) == os.path.realpath(holder)
    assert "checked out in another worktree" in outcome.message


def test_a_holder_with_a_relative_gitdir_entry_resolves_against_its_admin_dir(repo: Path, tmp_path: Path) -> None:
    checked_git(repo, "checkout", "-q", "--detach", "HEAD")
    holder = tmp_path / "holder"
    checked_git(repo, "worktree", "add", "-q", str(holder), BRANCH)
    admin_dir = Path(checked_git(holder, "rev-parse", "--absolute-git-dir"))
    (admin_dir / "gitdir").write_text(os.path.relpath(holder / ".git", admin_dir) + "\n", encoding="utf-8")

    holder_path = worktree_holding_branch(str(repo), BRANCH)

    assert holder_path is not None
    assert os.path.realpath(holder_path) == os.path.realpath(holder)


def test_restore_does_not_check_out_a_branch_held_by_another_worktree(repo: Path, tmp_path: Path) -> None:
    resolver = _detached_worktree(repo, tmp_path / "resolver")
    checked_git(resolver, "checkout", "-q", "-b", "scratch")
    checked_git(resolver, "checkout", "-q", "--detach", "HEAD")
    logs: list[str] = []

    restore_branch(str(resolver), BRANCH, "resolver turn", logs.append)

    assert subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=resolver).returncode != 0
    assert not any("could not check out" in line for line in logs)
    assert any("checked out in another worktree" in line for line in logs)
