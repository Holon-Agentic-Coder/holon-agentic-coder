from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.stages.children import _sync_sub_intent_plan_branch
from sandbox_executor.ledger import read_merged_rows

from tests.flow.helpers import _git
from tests.flow.sync_boundary_repos import BASE, LEDGER, ledger_conflict
from tests.flow_repo_templates import FlowCommit, flow_history_copy
from tests.ledger_conflict_repos import FLOW_BRANCH

PLAN = FLOW_BRANCH
CHILD_FILE = "src/child.py"


def _repos(tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, *commits: FlowCommit) -> tuple[Path, Path]:
    repos = flow_history_copy(tmp_path_factory, tmp_path, BASE, commits)
    return repos.origin, repos.work


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _push_child_merge(tmp_path: Path, origin: Path, files: dict[str, str]) -> str:
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", "-b", PLAN, str(origin), str(other))
    _git(other, "checkout", "-q", "-b", "child")
    for rel, text in files.items():
        _write(other, rel, text)
    _git(other, "add", "-A")
    _git(other, "commit", "-q", "-m", "child change")
    _git(other, "checkout", "-q", PLAN)
    _git(other, "merge", "-q", "--no-ff", "-m", "Merge child pull request", "child")
    _git(other, "push", "-q", "origin", f"HEAD:refs/heads/{PLAN}")
    return _git(other, "rev-parse", "HEAD")


def _context(work: Path) -> FlowContext:
    return FlowContext(
        target_worktree=str(work),
        intent_data={"intent_id": "I-1", "slug": "x", "target_branch": "main"},
        intent_branch="I-1-x/_",
        plan_branch=PLAN,
        execution_branch=None,
        token_reduce=False,
    )


def _contains(repo: Path, ancestor: str, descendant: str) -> bool:
    return _git(repo, "merge-base", "--is-ancestor", ancestor, descendant) == ""


def _row_ids(repo: Path) -> set[str]:
    return {str(row.get("execution_id")) for row in read_merged_rows(str(repo / LEDGER))}


def test_the_sub_intent_boundary_takes_in_a_parent_moved_by_a_child_merge(tmp_path_factory, tmp_path):
    origin, work = _repos(tmp_path_factory, tmp_path, *ledger_conflict(1))
    remote_tip = _push_child_merge(tmp_path, origin, {CHILD_FILE: "child = 1\n"})

    failure = _sync_sub_intent_plan_branch(_context(work), {"plan_branch": PLAN}, 2)

    assert failure is None, failure.error
    local_tip = _git(work, "rev-parse", f"refs/heads/{PLAN}")
    assert _contains(work, remote_tip, local_tip)
    assert _git(origin, "rev-parse", f"refs/heads/{PLAN}") == local_tip
    assert _contains(work, _git(work, "rev-parse", "origin/main"), local_tip)
    assert {"E-base", "E-main-1", "E-flow-1"} <= _row_ids(work)
    assert json.loads((work / LEDGER).read_text(encoding="utf-8").splitlines()[0])["execution_id"] == "E-base"
