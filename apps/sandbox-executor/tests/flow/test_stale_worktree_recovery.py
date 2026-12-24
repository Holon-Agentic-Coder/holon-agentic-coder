from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from sandbox_executor.flow import FlowContext, FlowStage
from sandbox_executor.flow.resume_guard import _resume_context_error
from sandbox_executor.flow.stale_worktree import _bring_stale_worktree_to_head, _StaleStatus

from tests.process_helpers import checked_git

BRANCH = "I-1-x/P-2-y/E-3-z/_"
LEDGER = "holon-knowledge/ledger/executions.jsonl"


@dataclass(frozen=True)
class StaleRepos:
    main: Path
    flow: Path
    resolver: Path
    before: str


def _commit_and_move_branch(resolver: Path, message: str) -> str:
    previous = checked_git(resolver, "rev-parse", "HEAD")
    checked_git(resolver, "add", "-A")
    checked_git(resolver, "commit", "-qm", message)
    head = checked_git(resolver, "rev-parse", "HEAD")
    checked_git(resolver, "update-ref", f"refs/heads/{BRANCH}", head, previous)
    return head


def build_stale_flow_worktree(tmp_path: Path) -> StaleRepos:
    main = tmp_path / "main"
    subprocess.run(["git", "init", "-q", "-b", "main", str(main)], capture_output=True, check=True)
    (main / "app.py").write_text("print('one')\n", encoding="utf-8")
    (main / "old.py").write_text("old = True\n", encoding="utf-8")
    (main / LEDGER).parent.mkdir(parents=True)
    (main / LEDGER).write_text('{"execution_id": "E-1"}\n', encoding="utf-8")
    checked_git(main, "add", "-A")
    checked_git(main, "commit", "-qm", "first")
    checked_git(main, "branch", BRANCH)
    flow, resolver = tmp_path / "flow", tmp_path / "resolver"
    checked_git(main, "worktree", "add", "-q", str(flow), BRANCH)
    checked_git(main, "worktree", "add", "-q", "--detach", str(resolver), BRANCH)
    before = checked_git(main, "rev-parse", BRANCH)
    (resolver / "app.py").write_text("print('two')\n", encoding="utf-8")
    (resolver / "new.py").write_text("new = True\n", encoding="utf-8")
    (resolver / "old.py").unlink()
    _commit_and_move_branch(resolver, "fix(review): resolver")
    return StaleRepos(main, flow, resolver, before)


def add_ledger_commit(repos: StaleRepos) -> str:
    with (repos.resolver / LEDGER).open("a", encoding="utf-8") as ledger:
        ledger.write('{"action_id": "ACT-REV-1"}\n')
    return _commit_and_move_branch(repos.resolver, "chore(ledger): record")


def worktree_snapshot(worktree: Path) -> tuple[str, str, dict[str, bytes]]:
    files = {
        str(path.relative_to(worktree)): path.read_bytes()
        for path in sorted(worktree.rglob("*"))
        if path.is_file() and ".git" not in path.relative_to(worktree).parts
    }
    status = checked_git(worktree, "status", "--porcelain", "--untracked-files=all")
    return checked_git(worktree, "write-tree"), status, files


def test_a_stale_index_equal_to_the_reverse_of_the_advance_is_brought_to_the_head(tmp_path: Path) -> None:
    repos = build_stale_flow_worktree(tmp_path)
    (repos.flow / "scratch.txt").write_text("operator notes\n", encoding="utf-8")
    assert checked_git(repos.flow, "status", "--porcelain", "--untracked-files=no") != ""

    verdict = _bring_stale_worktree_to_head(str(repos.flow), BRANCH, dry_run=False)

    assert verdict.status is _StaleStatus.RECOVERED
    assert verdict.base_sha == repos.before
    assert verdict.paths == ("app.py", "new.py", "old.py")
    assert checked_git(repos.flow, "status", "--porcelain") == "?? scratch.txt"
    assert (repos.flow / "app.py").read_text(encoding="utf-8") == "print('two')\n"
    assert (repos.flow / "new.py").read_text(encoding="utf-8") == "new = True\n"
    assert not (repos.flow / "old.py").exists()
    assert (repos.flow / "scratch.txt").read_text(encoding="utf-8") == "operator notes\n"


def test_a_later_ledger_commit_with_its_path_staged_is_recovered(tmp_path: Path) -> None:
    repos = build_stale_flow_worktree(tmp_path)
    add_ledger_commit(repos)

    verdict = _bring_stale_worktree_to_head(str(repos.flow), BRANCH, dry_run=False)

    assert verdict.status is _StaleStatus.RECOVERED
    assert verdict.base_sha == repos.before
    assert LEDGER in verdict.paths
    assert checked_git(repos.flow, "status", "--porcelain") == ""
    assert '"ACT-REV-1"' in (repos.flow / LEDGER).read_text(encoding="utf-8")


def test_a_later_ledger_commit_with_its_path_not_staged_is_recovered(tmp_path: Path) -> None:
    repos = build_stale_flow_worktree(tmp_path)
    add_ledger_commit(repos)
    (repos.flow / LEDGER).write_bytes((repos.resolver / LEDGER).read_bytes())
    checked_git(repos.flow, "add", LEDGER)

    verdict = _bring_stale_worktree_to_head(str(repos.flow), BRANCH, dry_run=False)

    assert verdict.status is _StaleStatus.RECOVERED
    assert verdict.paths == ("app.py", "new.py", "old.py")
    assert checked_git(repos.flow, "status", "--porcelain") == ""


def _assert_refused_untouched(repos: StaleRepos, offending: str) -> None:
    before = worktree_snapshot(repos.flow)

    verdict = _bring_stale_worktree_to_head(str(repos.flow), BRANCH, dry_run=False)

    assert verdict.status is _StaleStatus.REFUSED
    assert offending in verdict.reason
    assert worktree_snapshot(repos.flow) == before


def test_a_stale_index_plus_one_real_edit_is_left_as_it_is(tmp_path: Path) -> None:
    repos = build_stale_flow_worktree(tmp_path)
    (repos.flow / "app.py").write_text("print('operator')\n", encoding="utf-8")

    _assert_refused_untouched(repos, "app.py")


def test_a_stale_index_plus_one_real_staged_change_is_left_as_it_is(tmp_path: Path) -> None:
    repos = build_stale_flow_worktree(tmp_path)
    (repos.flow / "operator.py").write_text("operator = True\n", encoding="utf-8")
    checked_git(repos.flow, "add", "operator.py")

    _assert_refused_untouched(repos, "operator.py")


def test_a_stale_index_with_an_untracked_file_at_an_added_path_is_left_as_it_is(tmp_path: Path) -> None:
    repos = build_stale_flow_worktree(tmp_path)
    (repos.flow / "new.py").write_text("operator draft\n", encoding="utf-8")

    _assert_refused_untouched(repos, "new.py")


def test_a_dry_run_only_reports(tmp_path: Path) -> None:
    repos = build_stale_flow_worktree(tmp_path)
    before = worktree_snapshot(repos.flow)

    verdict = _bring_stale_worktree_to_head(str(repos.flow), BRANCH, dry_run=True)

    assert verdict.status is _StaleStatus.WOULD_RECOVER
    assert verdict.base_sha == repos.before
    assert worktree_snapshot(repos.flow) == before


def test_a_clean_worktree_needs_nothing(tmp_path: Path) -> None:
    repos = build_stale_flow_worktree(tmp_path)
    _bring_stale_worktree_to_head(str(repos.flow), BRANCH, dry_run=False)

    verdict = _bring_stale_worktree_to_head(str(repos.flow), BRANCH, dry_run=False)

    assert verdict.status is _StaleStatus.CLEAN


def test_the_resume_checks_pass_with_the_resolver_commit_still_unpushed(tmp_path: Path) -> None:
    repos = build_stale_flow_worktree(tmp_path)
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], capture_output=True, check=True)
    checked_git(repos.main, "remote", "add", "origin", str(origin))
    checked_git(repos.main, "push", "-q", "origin", f"{repos.before}:refs/heads/{BRANCH}")
    context = FlowContext(target_worktree=str(repos.flow), intent_data={"slug": "x"}, execution_branch=BRANCH)

    assert _resume_context_error(context, FlowStage.REVIEW, None) is None

    assert checked_git(repos.flow, "status", "--porcelain") == ""
    assert checked_git(repos.flow, "rev-list", "--count", f"origin/{BRANCH}..HEAD") == "1"
