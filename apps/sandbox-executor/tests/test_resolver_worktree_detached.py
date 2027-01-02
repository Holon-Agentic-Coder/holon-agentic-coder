from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from sandbox_executor import worktree_head
from sandbox_executor.entrypoint.review_loop_prepare import ReviewPreparationError, _validate_mounted_workspace, run_cmd
from sandbox_executor.flow.review.streaming_consolidation import (
    _consolidate_with_verification,
    _ConsolidationRequest,
    _remove_worktree,
)
from sandbox_executor.review_target import ReviewTarget
from sandbox_executor.worktree_head import ReattachStatus, reattach_branch

from tests.process_helpers import checked_git

BRANCH = "I-1-x/P-2-y/E-3-z/_"
TARGET = ReviewTarget(raw=BRANCH, head_branch=BRANCH, head_sha="")


# why: the container marks the mount safe in its own global git config; the shared test config must stay unchanged
def _container_run_cmd(
    args: list[str], cwd: str | None = None, env: dict[str, str] | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    if args[:3] == ["git", "config", "--global"]:
        return subprocess.CompletedProcess(args, 0, "", "")
    return run_cmd(args, cwd=cwd, env=env, check=check)


@pytest.fixture
def main_checkout(tmp_path: Path) -> Path:
    path = tmp_path / "main"
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], capture_output=True, check=True)
    (path / "app.py").write_text("print('one')\n", encoding="utf-8")
    (path / "lib.py").write_text("VALUE = 1\n", encoding="utf-8")
    checked_git(path, "add", "-A")
    checked_git(path, "commit", "-qm", "first")
    checked_git(path, "branch", BRANCH)
    return path


@pytest.fixture
def flow(main_checkout: Path, tmp_path: Path) -> Path:
    path = tmp_path / "flow"
    checked_git(main_checkout, "worktree", "add", "-q", str(path), BRANCH)
    return path


def _resolver(repo: Path, path: Path, start: str = BRANCH) -> Path:
    checked_git(repo, "worktree", "add", "-q", "--detach", str(path), start)
    return path


def _commit(worktree: Path, name: str, content: str) -> str:
    (worktree / name).write_text(content, encoding="utf-8")
    checked_git(worktree, "commit", "-qam", f"fix {name}")
    return checked_git(worktree, "rev-parse", "HEAD")


def _is_detached(worktree: Path) -> bool:
    return subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=worktree, capture_output=True).returncode != 0


def _consolidate(repo_dir: Path, base: str, patches: list[tuple[str, str]]) -> tuple[str, tuple[str, ...], str | None]:
    request = _ConsolidationRequest(str(repo_dir), BRANCH, base, patches, "fix(review): consolidate")
    return _consolidate_with_verification(request, None)


def test_a_resolver_worktree_passes_the_container_preparation_and_stays_detached(flow: Path, tmp_path: Path) -> None:
    resolver = _resolver(flow, tmp_path / "resolver")
    tip = checked_git(flow, "rev-parse", BRANCH)

    prepared = _validate_mounted_workspace(str(resolver), TARGET, _container_run_cmd)

    assert prepared.head_sha == tip
    assert _is_detached(resolver)
    assert checked_git(flow, "symbolic-ref", "--short", "HEAD") == BRANCH


def test_the_container_accepts_the_resolver_while_the_flow_worktree_directory_is_not_visible(
    flow: Path, tmp_path: Path
) -> None:
    resolver = _resolver(flow, tmp_path / "resolver")
    flow.rename(tmp_path / "flow-on-the-host")

    _validate_mounted_workspace(str(resolver), TARGET, _container_run_cmd)

    assert _is_detached(resolver)
    outcome = reattach_branch(str(resolver), BRANCH)
    assert outcome.status is ReattachStatus.REFUSED and "checked out in another worktree" in outcome.message


def test_a_detached_head_that_is_not_the_review_head_is_still_refused(flow: Path, tmp_path: Path) -> None:
    _commit(flow, "app.py", "print('two')\n")
    resolver = _resolver(flow, tmp_path / "resolver", f"{BRANCH}~1")

    with pytest.raises(ReviewPreparationError, match="not at the tip") as refusal:
        _validate_mounted_workspace(str(resolver), TARGET, _container_run_cmd)

    assert f"the mounted resolver worktree '{resolver.resolve()}'" in str(refusal.value)
    assert str(flow.resolve()) not in str(refusal.value)
    assert _is_detached(resolver)


def test_a_resolver_commit_does_not_move_the_branch(flow: Path, tmp_path: Path) -> None:
    resolver = _resolver(flow, tmp_path / "resolver")
    tip = checked_git(flow, "rev-parse", BRANCH)
    _validate_mounted_workspace(str(resolver), TARGET, _container_run_cmd)

    _commit(resolver, "app.py", "print('fixed')\n")

    assert checked_git(flow, "rev-parse", BRANCH) == tip
    assert checked_git(flow, "status", "--porcelain") == ""


@pytest.mark.parametrize("run_from", ["flow", "main"])
def test_consolidation_moves_branch_and_flow_worktree_stays_clean(
    main_checkout: Path, flow: Path, tmp_path: Path, run_from: str
) -> None:
    base = checked_git(flow, "rev-parse", BRANCH)
    resolver = _resolver(flow, tmp_path / "resolver")
    _commit(resolver, "app.py", "print('fixed')\n")
    patch = checked_git(resolver, "diff", "--binary", base, strip=False)

    new_sha, applied, error = _consolidate(flow if run_from == "flow" else main_checkout, base, [("F-1", patch)])

    assert error is None and applied == ("F-1",)
    assert checked_git(flow, "rev-parse", BRANCH) == new_sha != base
    assert checked_git(flow, "rev-parse", "HEAD") == new_sha
    assert checked_git(flow, "status", "--porcelain") == ""
    assert (flow / "app.py").read_text(encoding="utf-8") == "print('fixed')\n"


def test_two_concurrent_resolvers_resetting_to_their_own_start_keep_both_commits(flow: Path, tmp_path: Path) -> None:
    base = checked_git(flow, "rev-parse", BRANCH)
    first, second = _resolver(flow, tmp_path / "first"), _resolver(flow, tmp_path / "second")
    _validate_mounted_workspace(str(first), TARGET, _container_run_cmd)
    _validate_mounted_workspace(str(second), TARGET, _container_run_cmd)
    assert _is_detached(first) and _is_detached(second)
    _commit(first, "app.py", "print('first fix')\n")
    _commit(second, "lib.py", "VALUE = 2\n")
    patches = [
        (name, checked_git(where, "diff", "--binary", base, strip=False))
        for name, where in (("F-1", first), ("F-2", second))
    ]
    checked_git(first, "reset", "-q", "--hard", base)
    checked_git(second, "reset", "-q", "--hard", base)
    assert checked_git(flow, "rev-parse", BRANCH) == base

    new_sha, applied, error = _consolidate(flow, base, patches)

    assert error is None and applied == ("F-1", "F-2")
    assert checked_git(flow, "rev-parse", "HEAD") == new_sha
    assert checked_git(flow, "status", "--porcelain") == ""
    assert (flow / "app.py").read_text(encoding="utf-8") == "print('first fix')\n"
    assert (flow / "lib.py").read_text(encoding="utf-8") == "VALUE = 2\n"


def test_without_the_held_branch_rule_concurrent_resolvers_move_the_branch(
    flow: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worktree_head, "worktree_holding_branch", lambda *_args, **_kwargs: None)
    base = checked_git(flow, "rev-parse", BRANCH)
    first, second = _resolver(flow, tmp_path / "first"), _resolver(flow, tmp_path / "second")
    _validate_mounted_workspace(str(first), TARGET, _container_run_cmd)
    _validate_mounted_workspace(str(second), TARGET, _container_run_cmd)
    assert not _is_detached(first) and not _is_detached(second)

    first_commit = _commit(first, "app.py", "print('first fix')\n")
    assert checked_git(flow, "rev-parse", BRANCH) == first_commit != base
    second_commit = _commit(second, "lib.py", "VALUE = 2\n")
    assert checked_git(flow, "rev-parse", BRANCH) == second_commit != first_commit

    checked_git(first, "reset", "-q", "--hard", base)
    assert checked_git(flow, "rev-parse", BRANCH) == base


def test_consolidation_refuses_to_move_a_branch_whose_holder_is_not_reachable(
    main_checkout: Path, flow: Path, tmp_path: Path
) -> None:
    base = checked_git(flow, "rev-parse", BRANCH)
    resolver = _resolver(flow, tmp_path / "resolver")
    _commit(resolver, "app.py", "print('fixed')\n")
    patch = checked_git(resolver, "diff", "--binary", base, strip=False)
    flow.rename(tmp_path / "flow-on-the-host")

    _new_sha, applied, error = _consolidate(main_checkout, base, [("F-1", patch)])

    assert error is not None and "not reachable" in error and applied == ()
    assert checked_git(main_checkout, "rev-parse", BRANCH) == base


def test_a_removed_resolver_worktree_no_longer_blocks_reattaching_the_flow_worktree(
    main_checkout: Path, flow: Path, tmp_path: Path
) -> None:
    checked_git(flow, "checkout", "-q", "--detach")
    resolver = tmp_path / "resolver"
    checked_git(main_checkout, "worktree", "add", "-q", str(resolver), BRANCH)
    assert reattach_branch(str(flow), BRANCH).held_by

    _remove_worktree(str(main_checkout), str(resolver))

    assert reattach_branch(str(flow), BRANCH).status is ReattachStatus.REATTACHED
    assert checked_git(flow, "symbolic-ref", "--short", "HEAD") == BRANCH
