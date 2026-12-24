from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.decomposition_rule import DECISION_EXECUTE, DecompositionDecision
from sandbox_executor.entrypoint import planner
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.plan_correction_facts import _numbered_correction_row
from sandbox_executor.flow.stages import plan_decision, widened_plan_row_write
from sandbox_executor.ledger import plan_revisions
from sandbox_executor.ledger.plan_revisions import next_plan_revision, plan_revision_refs
from sandbox_executor.touch_set import TouchSet, TouchSetEntry

from tests.flow.helpers import _git

PLAN_BRANCH = "I-1-x/P-1-AAA/_"
EXECUTION_BRANCH = "I-1-x/P-1-AAA/E-2-AAA/_"
PLAN_PREFIX = "I-1-x/P-1-AAA"
LEDGER_REL = "holon-knowledge/ledger/plans.jsonl"
PLAN_ROW: dict[str, Any] = {"plan_id": "P-1-AAA", "intent_branch": "I-1-x/_", "touch_set": [{"path": "a.py"}]}
REVIEW_ROW: dict[str, Any] = {**PLAN_ROW, "ledger_revision": 2, "correction_recorded_by": "review"}


@dataclass(frozen=True)
class PlanRepos:
    clone: Path
    worktree: Path


def _commit_plan_rows(repo: Path, branch: str, rows: list[dict[str, Any]]) -> None:
    _git(repo, "switch", "-q", branch)
    ledger = repo / LEDGER_REL
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a", encoding="utf-8") as handle:
        handle.writelines(json.dumps(row) + "\n" for row in rows)
    _git(repo, "add", LEDGER_REL)
    _git(repo, "commit", "-q", "-m", f"ledger rows on {branch}")


def _branch_with_rows(repo: Path, branch: str, start: str, rows: list[dict[str, Any]]) -> None:
    _git(repo, "branch", branch, start)
    _commit_plan_rows(repo, branch, rows)
    _git(repo, "switch", "-q", "main")


def _publish_only(repo: Path, branch: str) -> None:
    _git(repo, "push", "-q", "origin", f"{branch}:{branch}")
    _git(repo, "branch", "-q", "-D", branch)


def _plan_repos(tmp_path: Path, *, pushed: bool) -> PlanRepos:
    origin, clone = tmp_path / "origin.git", tmp_path / "clone"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    _git(clone, "commit", "-q", "--allow-empty", "-m", "root")
    _git(clone, "push", "-q", "origin", "main")
    _branch_with_rows(clone, PLAN_BRANCH, "main", [PLAN_ROW])
    _git(clone, "push", "-q", "origin", PLAN_BRANCH)
    _branch_with_rows(clone, EXECUTION_BRANCH, PLAN_BRANCH, [REVIEW_ROW])
    if pushed:
        _publish_only(clone, EXECUTION_BRANCH)
    worktree = tmp_path / "wt"
    _git(clone, "worktree", "add", "-q", str(worktree), PLAN_BRANCH)
    return PlanRepos(clone, worktree)


@pytest.fixture(params=[True, False], ids=["pushed", "local-only"])
def plan_repos(request: pytest.FixtureRequest, tmp_path: Path) -> PlanRepos:
    return _plan_repos(tmp_path, pushed=request.param)


def test_execution_branch_refs_are_visible_from_the_linked_plan_worktree(plan_repos: PlanRepos) -> None:
    listed = _git(
        plan_repos.worktree,
        "for-each-ref",
        "--format=%(refname)",
        f"refs/heads/{PLAN_PREFIX}/",
        f"refs/remotes/origin/{PLAN_PREFIX}/",
    ).splitlines()

    assert {f"refs/heads/{EXECUTION_BRANCH}", f"refs/remotes/origin/{EXECUTION_BRANCH}"} & set(listed)


def _written_rows(monkeypatch: pytest.MonkeyPatch, module: Any) -> list[dict[str, Any]]:
    written: list[dict[str, Any]] = []

    def record_row(_ctx: FlowContext, _branch: str, _ledger: str, row: dict[str, Any], _msg: str) -> None:
        written.append(row)

    monkeypatch.setattr(module, "_append_ledger_row", record_row)
    return written


def _flow_context(plan_repos: PlanRepos) -> FlowContext:
    return FlowContext(
        target_worktree=str(plan_repos.worktree),
        plan_branch=PLAN_BRANCH,
        execution_branch=EXECUTION_BRANCH,
        token_reduce=False,
    )


def test_a_review_row_only_on_the_execution_branch_raises_the_next_plan_revision(plan_repos: PlanRepos) -> None:
    assert next_plan_revision(str(plan_repos.worktree), PLAN_BRANCH) == 3


def test_refs_of_sibling_plans_and_child_sub_intents_are_not_read(tmp_path: Path) -> None:
    repos = _plan_repos(tmp_path, pushed=False)
    raised = {**PLAN_ROW, "ledger_revision": 7}
    _branch_with_rows(repos.clone, "I-1-x/P-9-BBB/_", "main", [raised])
    _branch_with_rows(repos.clone, f"{PLAN_PREFIX}/P-4-CCC/_", PLAN_BRANCH, [raised])

    refs = plan_revision_refs(str(repos.worktree), PLAN_BRANCH)

    assert refs == (
        f"refs/heads/{EXECUTION_BRANCH}",
        f"refs/heads/{PLAN_BRANCH}",
        f"refs/remotes/origin/{PLAN_BRANCH}",
    )
    assert next_plan_revision(str(repos.worktree), PLAN_BRANCH) == 3


def test_a_same_plan_id_row_of_another_intent_does_not_raise_the_revision(tmp_path: Path) -> None:
    repos = _plan_repos(tmp_path, pushed=False)
    _commit_plan_rows(repos.clone, EXECUTION_BRANCH, [{**PLAN_ROW, "intent_branch": "I-2-y/_", "ledger_revision": 9}])

    assert next_plan_revision(str(repos.worktree), PLAN_BRANCH) == 3


def test_without_a_foreign_row_the_numbering_is_unchanged(tmp_path: Path) -> None:
    origin, clone = tmp_path / "origin.git", tmp_path / "clone"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    _git(clone, "commit", "-q", "--allow-empty", "-m", "root")
    _branch_with_rows(clone, PLAN_BRANCH, "main", [PLAN_ROW])
    _git(clone, "switch", "-q", PLAN_BRANCH)

    assert next_plan_revision(str(clone), PLAN_BRANCH) == 2


def test_a_failed_ref_listing_falls_back_to_the_working_tree_ledger(tmp_path: Path) -> None:
    ledger = tmp_path / LEDGER_REL
    ledger.parent.mkdir(parents=True)
    ledger.write_text(json.dumps({**PLAN_ROW, "ledger_revision": 4}) + "\n", encoding="utf-8")

    assert next_plan_revision(str(tmp_path / "missing"), PLAN_BRANCH) == 1
    assert next_plan_revision(str(tmp_path), PLAN_BRANCH) == 5


def test_the_planner_numbers_its_row_with_the_shared_rule() -> None:
    assert planner.next_plan_revision is plan_revisions.next_plan_revision
    assert not hasattr(planner, "_next_plan_revision")


def test_the_decision_back_fill_numbers_above_the_execution_branch_row(
    plan_repos: PlanRepos, monkeypatch: pytest.MonkeyPatch
) -> None:
    written = _written_rows(monkeypatch, plan_decision)

    plan_decision._backfill_plan_row(_flow_context(plan_repos), dict(PLAN_ROW), DecompositionDecision(DECISION_EXECUTE))

    assert [row["ledger_revision"] for row in written] == [3]


def test_the_stage_widening_numbers_above_the_execution_branch_row(
    plan_repos: PlanRepos, monkeypatch: pytest.MonkeyPatch
) -> None:
    written = _written_rows(monkeypatch, widened_plan_row_write)
    widened = TouchSet((TouchSetEntry("a.py"), TouchSetEntry("b.py")))

    error = widened_plan_row_write._persist_widened_plan_touch_set(_flow_context(plan_repos), widened, [])

    assert error is None
    assert [row["ledger_revision"] for row in written] == [3]


def test_the_review_widening_row_is_raised_to_the_shared_revision() -> None:
    assert _numbered_correction_row({**REVIEW_ROW}, 4)["ledger_revision"] == 4


def test_the_review_widening_row_keeps_its_local_revision_without_a_known_plan() -> None:
    assert _numbered_correction_row({**REVIEW_ROW}, 0)["ledger_revision"] == 2
