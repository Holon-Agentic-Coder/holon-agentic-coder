from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.review.delta_review import decide_review_mode
from sandbox_executor.flow.review.delta_review_mode import ReviewMode
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.ledger.fragments import pending_rel_dir

from tests.flow.helpers import _git
from tests.flow_repo_templates import template_name
from tests.repo_templates import copy_template, shared_template
from tests.review_loop_stubs import EXEC_TARGET

LEDGER = "holon-knowledge/ledger/executions.jsonl"
LEDGER_PREFIX = "holon-knowledge/ledger/"


def build_flow_worktree(tmp_path: Path, branch: str = EXEC_TARGET) -> tuple[Path, Path]:
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    (work / ".gitignore").write_text("holon-knowledge/.index/\n.holon/\n", encoding="utf-8")
    (work / LEDGER).parent.mkdir(parents=True, exist_ok=True)
    (work / LEDGER).write_text(json.dumps({"execution_id": "E-base"}) + "\n", encoding="utf-8")
    _git(work, "add", ".gitignore", LEDGER)
    _git(work, "commit", "-q", "-m", "base")
    _git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
    _git(work, "checkout", "-q", "-b", branch)
    (work / "src").mkdir()
    (work / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(work, "add", "src/app.py")
    _git(work, "commit", "-q", "-m", "feature")
    _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    _git(work, "fetch", "-q", "origin")
    return origin, work


def flow_worktree_copy(
    tmp_path_factory: pytest.TempPathFactory, target: Path, branch: str = EXEC_TARGET
) -> tuple[Path, Path]:
    template, _ = shared_template(
        tmp_path_factory,
        template_name("flow-worktree", branch),
        lambda root: (build_flow_worktree(root, branch), None)[1],
    )
    copy_template(template, target)
    return target / "origin.git", target / "work"


def append_row(work: Path, row: dict, rel: str = LEDGER) -> None:
    path = work / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def added_rows(work: Path, rev: str = "HEAD", rel: str = LEDGER) -> list[dict]:
    diff = _git(work, "diff", f"{rev}^", rev, "--", rel, pending_rel_dir(os.path.basename(rel)))
    return [json.loads(line[1:]) for line in diff.splitlines() if line.startswith("+{")]


def ledger_commits(work: Path, rev: str = "HEAD") -> list[str]:
    out = _git(work, "log", "--format=%H", "--grep=^chore(review): record review ledger rows", rev)
    return out.splitlines()


def plan_rows_on_origin(work: Path) -> list[dict[str, Any]]:
    _git(work, "fetch", "-q", "origin")
    return read_merged_rows_at_ref(str(work), f"refs/remotes/origin/{EXEC_TARGET}", "plans.jsonl")


def assert_head_commit_paths(repo: Path, expected: set[str] | None = None, *, forbidden: tuple[str, ...] = ()) -> None:
    paths = set(_git(repo, "show", "--name-only", "--format=", "HEAD").splitlines())
    assert expected is None or paths == expected
    assert paths.isdisjoint(forbidden)


def decide_at_head(context: FlowContext, repo: Path, env: Mapping[str, str] | None = None) -> ReviewMode:
    head = _git(repo, "rev-parse", "HEAD")
    decision = decide_review_mode(context, str(repo), head, env=env or {})
    assert decision.head == head
    return decision
