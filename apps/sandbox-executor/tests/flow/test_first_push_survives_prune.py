import contextlib
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from sandbox_executor.flow import git_refs
from sandbox_executor.flow.partial_salvage import salvage_for_resume
from sandbox_executor.ledger import read_merged_rows_at_ref

from tests.repo_templates import copy_template, shared_template
from tests.test_partial_salvage import EXEC_BRANCH, EXEC_ID, PLAN_PREFIX, _build_work, context, git


@pytest.fixture
def work(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    copy_template(shared_template(tmp_path_factory, "first-push-survives-prune", _build_work)[0], tmp_path)
    repo = tmp_path / "work"
    (repo / "tests" / "conftest.py").write_text("# interrupted\n", encoding="utf-8")
    return repo


def prune_before_ledger_worktree(monkeypatch: pytest.MonkeyPatch, repo: Path) -> None:
    original = git_refs._ledger_worktree

    @contextlib.contextmanager
    def pruned_first(*args: object, **kwargs: object) -> Iterator[str]:
        git(repo, "fetch", "--prune", "origin")
        with original(*args, **kwargs) as worktree:
            yield worktree

    monkeypatch.setattr(git_refs, "_ledger_worktree", pruned_first)


def published_tip_and_partial_commit(repo: Path) -> tuple[str, str]:
    tip = git(repo, "ls-remote", "origin", EXEC_BRANCH).split()[0]
    return tip, git(repo, "rev-parse", f"{tip}~1")


def partial_head_on_origin(repo: Path) -> str:
    published_rows = read_merged_rows_at_ref(str(repo), f"refs/remotes/origin/{EXEC_BRANCH}", "executions.jsonl")
    summaries = [row for row in published_rows if row.get("execution_id") == EXEC_ID]
    return summaries[-1]["partial_head"]


def assert_partial_work_commit(repo: Path, sha: str) -> None:
    assert git(repo, "log", "-1", "--format=%s", sha).startswith(f"execute: {EXEC_ID} partial work (interrupted)")


def test_local_only_branch_is_published_with_its_row(work: Path) -> None:
    assert salvage_for_resume(context(work), PLAN_PREFIX, set())[1] is None
    _, partial = published_tip_and_partial_commit(work)
    assert_partial_work_commit(work, partial)
    assert partial_head_on_origin(work) == partial


def test_publish_survives_a_concurrent_prune(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prune_before_ledger_worktree(monkeypatch, work)
    assert salvage_for_resume(context(work), PLAN_PREFIX, set())[1] is None
    tip, partial = published_tip_and_partial_commit(work)
    assert_partial_work_commit(work, partial)
    assert partial_head_on_origin(work) == partial
    assert git(work, "rev-parse", f"refs/remotes/origin/{EXEC_BRANCH}") == tip
    assert git(work, "rev-parse", f"refs/heads/{EXEC_BRANCH}") == tip


def test_failed_first_push_leaves_no_staged_ref_and_next_resume_publishes(work: Path, tmp_path: Path) -> None:
    origin_url = git(work, "remote", "get-url", "origin")
    git(work, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    assert salvage_for_resume(context(work), PLAN_PREFIX, set())[1] is not None
    staged = subprocess.run(["git", "rev-parse", "--verify", "-q", f"refs/remotes/origin/{EXEC_BRANCH}"], cwd=work)
    assert staged.returncode != 0
    git(work, "remote", "set-url", "origin", origin_url)
    assert git(work, "ls-remote", "origin", EXEC_BRANCH) == ""
    local_partial = git(work, "rev-parse", f"refs/heads/{EXEC_BRANCH}")
    assert_partial_work_commit(work, local_partial)
    assert salvage_for_resume(context(work), PLAN_PREFIX, set())[1] is None
    published_rows = read_merged_rows_at_ref(str(work), f"refs/remotes/origin/{EXEC_BRANCH}", "executions.jsonl")
    summaries = [row for row in published_rows if row.get("execution_id") == EXEC_ID]
    assert len(summaries) == 1
    assert summaries[0]["partial_head"] == local_partial
