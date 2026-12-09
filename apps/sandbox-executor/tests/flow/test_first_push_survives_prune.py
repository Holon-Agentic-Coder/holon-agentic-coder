import contextlib
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from sandbox_executor.flow import git_refs
from sandbox_executor.flow.partial_salvage import salvage_for_resume

from tests.repo_templates import copy_template, shared_template
from tests.test_partial_salvage import EXEC_BRANCH, EXEC_ID, _build_work, context, git, prefix, rows


@pytest.fixture
def work(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    copy_template(shared_template(tmp_path_factory, "first-push-survives-prune", _build_work)[0], tmp_path)
    return tmp_path / "work"


def interrupt_executor_edit(repo: Path) -> None:
    (repo / "tests" / "conftest.py").write_text("# interrupted\n", encoding="utf-8")


def prune_before_ledger_worktree(monkeypatch: pytest.MonkeyPatch, repo: Path) -> None:
    original = git_refs._ledger_worktree

    @contextlib.contextmanager
    def pruned_first(*args: object, **kwargs: object) -> Iterator[str]:
        git(repo, "fetch", "--prune", "origin")
        with original(*args, **kwargs) as worktree:
            yield worktree

    monkeypatch.setattr(git_refs, "_ledger_worktree", pruned_first)


def origin_tip(repo: Path) -> str:
    return git(repo, "ls-remote", "origin", EXEC_BRANCH).split()[0]


def partial_head_on_origin(repo: Path) -> str:
    summaries = [r for r in rows(repo, f"refs/remotes/origin/{EXEC_BRANCH}") if r.get("execution_id") == EXEC_ID]
    return summaries[-1]["partial_head"]


def partial_work_commit(repo: Path) -> str:
    return git(repo, "rev-parse", f"{origin_tip(repo)}~1")


def assert_partial_work_commit(repo: Path, sha: str) -> None:
    assert git(repo, "log", "-1", "--format=%s", sha).startswith(f"execute: {EXEC_ID} partial work (interrupted)")


def test_local_only_branch_is_published_with_its_row(work: Path) -> None:
    interrupt_executor_edit(work)
    assert salvage_for_resume(context(work), prefix(), set())[1] is None
    partial = partial_work_commit(work)
    assert_partial_work_commit(work, partial)
    assert partial_head_on_origin(work) == partial


def test_publish_survives_a_concurrent_prune(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    interrupt_executor_edit(work)
    prune_before_ledger_worktree(monkeypatch, work)
    assert salvage_for_resume(context(work), prefix(), set())[1] is None
    partial = partial_work_commit(work)
    assert_partial_work_commit(work, partial)
    assert partial_head_on_origin(work) == partial
    assert git(work, "rev-parse", f"refs/remotes/origin/{EXEC_BRANCH}") == origin_tip(work)
    assert git(work, "rev-parse", f"refs/heads/{EXEC_BRANCH}") == origin_tip(work)


def test_failed_first_push_leaves_no_staged_ref_and_next_resume_publishes(work: Path, tmp_path: Path) -> None:
    origin_url = git(work, "remote", "get-url", "origin")
    git(work, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    interrupt_executor_edit(work)
    assert salvage_for_resume(context(work), prefix(), set())[1] is not None
    staged = subprocess.run(["git", "rev-parse", "--verify", "-q", f"refs/remotes/origin/{EXEC_BRANCH}"], cwd=work)
    assert staged.returncode != 0
    git(work, "remote", "set-url", "origin", origin_url)
    assert git(work, "ls-remote", "origin", EXEC_BRANCH) == ""
    local_partial = git(work, "rev-parse", f"refs/heads/{EXEC_BRANCH}")
    assert_partial_work_commit(work, local_partial)
    assert salvage_for_resume(context(work), prefix(), set())[1] is None
    summaries = [r for r in rows(work, f"refs/remotes/origin/{EXEC_BRANCH}") if r.get("execution_id") == EXEC_ID]
    assert len(summaries) == 1
    assert summaries[0]["partial_head"] == local_partial
