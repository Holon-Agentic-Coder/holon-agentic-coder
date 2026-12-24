from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
from sandbox_executor.entrypoint import review_loop_prepare
from sandbox_executor.flow.review.streaming_consolidation import (
    _consolidate_with_verification,
    _ConsolidationRequest,
    _create_worktree,
    _remove_worktree,
)
from sandbox_executor.review_target import ReviewTarget
from sandbox_executor.worktree_head import ReattachStatus, reattach_branch

from tests.git_global_isolation import isolate_git_global_config
from tests.process_helpers import checked_git

BRANCH = "I-1-x/P-2-y/E-3-z/_"


@dataclass(frozen=True)
class _Repos:
    main: Path
    flow: Path
    scratch: Path


@pytest.fixture
def repos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Repos:
    isolate_git_global_config(monkeypatch, tmp_path / "home")
    main = tmp_path / "main"
    subprocess.run(["git", "init", "-q", "-b", "main", str(main)], capture_output=True, check=True)
    (main / "app.py").write_text("print('one')\n", encoding="utf-8")
    checked_git(main, "add", "-A")
    checked_git(main, "commit", "-qm", "first")
    checked_git(main, "branch", BRANCH)
    flow = tmp_path / "flow"
    checked_git(main, "worktree", "add", "-q", str(flow), BRANCH)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    return _Repos(main, flow, scratch)


def _tip(repos: _Repos) -> str:
    return checked_git(repos.main, "rev-parse", f"refs/heads/{BRANCH}")


def _resolver_worktree(repos: _Repos, key: str) -> Path:
    resolver = Path(_create_worktree(str(repos.flow), _tip(repos), str(repos.scratch), key))
    target = ReviewTarget(raw=BRANCH, head_branch=BRANCH, head_sha="")
    prepared = review_loop_prepare._validate_mounted_workspace(str(resolver), target)
    assert prepared.head_sha == checked_git(resolver, "rev-parse", "HEAD")
    return resolver


def _is_detached(worktree: Path) -> bool:
    return subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=worktree, capture_output=True).returncode != 0


def _commit_file(worktree: Path, name: str, text: str) -> None:
    (worktree / name).write_text(text, encoding="utf-8")
    checked_git(worktree, "add", "-A")
    checked_git(worktree, "commit", "-qm", f"resolve {name}")


def _collected_patch(worktree: Path, base: str) -> str:
    checked_git(worktree, "add", "-A")
    return checked_git(worktree, "diff", "--cached", "--binary", base, strip=False)


def _consolidate(repos: _Repos, base: str, patches: list[tuple[str, str]]) -> tuple[str, tuple[str, ...], str | None]:
    request = _ConsolidationRequest(str(repos.flow), BRANCH, base, patches, "fix(review): consolidate")
    return _consolidate_with_verification(request, None)


def test_a_resolver_worktree_stays_detached_through_the_container_preparation(repos: _Repos) -> None:
    tip = _tip(repos)

    resolver = _resolver_worktree(repos, "finding-1")

    assert _is_detached(resolver)
    assert checked_git(resolver, "rev-parse", "HEAD") == tip
    assert _tip(repos) == tip


def test_a_resolver_commit_moves_no_branch_and_consolidation_leaves_the_flow_worktree_clean(repos: _Repos) -> None:
    base = _tip(repos)
    resolver = _resolver_worktree(repos, "finding-1")

    _commit_file(resolver, "fix.py", "fixed = True\n")

    assert _tip(repos) == base
    assert checked_git(repos.flow, "status", "--porcelain") == ""
    new_sha, applied, error = _consolidate(repos, base, [("finding-1", _collected_patch(resolver, base))])

    assert error is None and applied == ("finding-1",)
    assert _tip(repos) == new_sha != base
    assert checked_git(repos.flow, "show", f"{BRANCH}:fix.py") == "fixed = True"
    assert (repos.flow / "fix.py").read_text(encoding="utf-8") == "fixed = True\n"
    assert checked_git(repos.flow, "status", "--porcelain") == ""


def test_two_concurrent_resolvers_resetting_to_their_start_keep_both_commits(repos: _Repos) -> None:
    base = _tip(repos)
    first, second = _resolver_worktree(repos, "finding-1"), _resolver_worktree(repos, "finding-2")

    _commit_file(first, "one.py", "one = 1\n")
    _commit_file(second, "two.py", "two = 2\n")
    checked_git(first, "reset", "--soft", base)
    checked_git(first, "commit", "-qm", "fix(review): finding-1")
    assert _tip(repos) == base
    checked_git(second, "reset", "--soft", base)
    checked_git(second, "commit", "-qm", "fix(review): finding-2")
    assert _tip(repos) == base
    patches = [("finding-1", _collected_patch(first, base)), ("finding-2", _collected_patch(second, base))]

    new_sha, applied, error = _consolidate(repos, base, patches)

    assert error is None and applied == ("finding-1", "finding-2")
    assert _tip(repos) == new_sha
    assert checked_git(repos.flow, "ls-tree", "--name-only", BRANCH).split() == ["app.py", "one.py", "two.py"]
    assert checked_git(repos.flow, "status", "--porcelain") == ""


def test_reattach_refuses_a_branch_whose_holding_worktree_directory_is_not_visible(repos: _Repos) -> None:
    resolver = Path(_create_worktree(str(repos.flow), _tip(repos), str(repos.scratch), "finding-1"))
    os.rename(repos.flow, repos.flow.with_name("flow-moved-away"))

    outcome = reattach_branch(str(resolver), BRANCH)

    assert outcome.status is ReattachStatus.REFUSED
    assert os.path.realpath(outcome.held_by) == os.path.realpath(repos.flow)
    assert "checked out in another worktree" in outcome.message
    assert _is_detached(resolver)


def test_the_flow_worktree_is_reattached_after_the_engine_removes_a_resolver_worktree(repos: _Repos) -> None:
    resolver = Path(_create_worktree(str(repos.flow), _tip(repos), str(repos.scratch), "finding-1"))
    checked_git(repos.flow, "checkout", "-q", "--detach")
    checked_git(resolver, "symbolic-ref", "HEAD", f"refs/heads/{BRANCH}")
    _remove_worktree(str(repos.flow), str(resolver))

    outcome = reattach_branch(str(repos.flow), BRANCH)

    assert outcome.status is ReattachStatus.REATTACHED
    assert checked_git(repos.flow, "symbolic-ref", "--short", "HEAD") == BRANCH


def test_consolidation_refuses_when_the_branch_moved_and_changes_nothing(repos: _Repos) -> None:
    base = _tip(repos)
    resolver = _resolver_worktree(repos, "finding-1")
    _commit_file(resolver, "fix.py", "fixed = True\n")
    patch = _collected_patch(resolver, base)
    _commit_file(repos.flow, "operator.py", "operator = True\n")
    moved = _tip(repos)

    _sha, applied, error = _consolidate(repos, base, [("finding-1", patch)])

    assert error is not None and "refusing to advance" in error and applied == ()
    assert _tip(repos) == moved
    assert not (repos.flow / "fix.py").exists()
    assert checked_git(repos.flow, "status", "--porcelain") == ""


def test_consolidation_never_moves_a_branch_another_worktree_holds(repos: _Repos) -> None:
    base = _tip(repos)
    resolver = _resolver_worktree(repos, "finding-1")
    _commit_file(resolver, "fix.py", "fixed = True\n")
    request = _ConsolidationRequest(
        str(repos.main), BRANCH, base, [("finding-1", _collected_patch(resolver, base))], "fix(review): consolidate"
    )

    _sha, applied, error = _consolidate_with_verification(request, None)

    assert error is not None and "checked out in another worktree" in error and applied == ()
    assert _tip(repos) == base
    assert checked_git(repos.flow, "status", "--porcelain") == ""
