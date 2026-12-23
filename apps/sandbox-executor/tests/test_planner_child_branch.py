from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import calibration_format
from sandbox_executor.budgets import BudgetBreach
from sandbox_executor.entrypoint import execution_workspace, planner
from sandbox_executor.flow import stage_conflicts
from sandbox_executor.ledger import read_merged_rows, validate_ledger_file_unique_ids
from sandbox_executor.plan_paths import is_row_of_plan, plan_file_for_branch, split_plan_branch

from tests.flow.conftest import _flow_repos_template, flow_repos
from tests.flow.decomposition_fakes import AGENT, MODEL, child_branch, publish_child, publish_intent_row
from tests.flow.helpers import _git
from tests.git_global_isolation import isolate_git_global_config
from tests.test_planner import VALID_PLAN, _FakeRunner, stdout_only, write_file

__all__ = ["_flow_repos_template", "flow_repos"]

ROOT = "I-1-root/_"
PLAN = "I-1-root/P-2-CLA-CO5.5/_"
CHILD = child_branch(PLAN, 3)
OLD_CHILD = "I-1-root/P-2-CLA-CO5.5--1-parser/_"
CHILD_PLAN_FILE = "plans/I-1-root/P-2-CLA-CO5.5/P-3-CLA-CO5.5.md"
SMALLER_PLAN = VALID_PLAN.replace("Add the validator", "Add half of the validator")

RunPlanner = Callable[..., int]


@pytest.fixture
def run_planner(flow_repos, tmp_path, monkeypatch) -> RunPlanner:
    host, _origin = flow_repos
    isolate_git_global_config(monkeypatch, tmp_path / "git-global")
    monkeypatch.setattr(execution_workspace, "SANDBOX_WORKSPACE_MOUNT", str(host))
    monkeypatch.setenv("HOLON_TARGET_WORKTREE", str(host))
    monkeypatch.setattr(planner, "get_workspace_dir", lambda: str(host))
    runner = _FakeRunner(lambda model, _prompt_file, _intent_file, prompt: ["pi", "--model", model, prompt])
    monkeypatch.setattr(planner, "get_runner", lambda _agent: runner)
    monkeypatch.setattr(calibration_format, "repository_prettier_failure", lambda *_a, **_k: None)
    monkeypatch.setattr(stage_conflicts, "check_and_resolve_stage_conflicts", lambda **_kwargs: None)

    def run(branch: str, *turns: Any) -> int:
        scripted = list(turns)
        monkeypatch.setattr(planner, "run_turn", lambda cmd, **kw: scripted.pop(0)(cmd, kw["watch_path"]))
        monkeypatch.setattr(sys, "argv", ["planner.py", branch, AGENT, MODEL])
        try:
            planner.main()
        except SystemExit as stopped:
            return int(stopped.code or 0)
        return 0

    return run


def _publish_nested_child(host: Path) -> str:
    _git(host, "push", "-q", "origin", f"origin/main:refs/heads/{PLAN}")
    return publish_child(host, CHILD, PLAN, "parser", "The parser reads both forms")


def _plan_branches(host: Path) -> set[str]:
    heads = _git(host, "for-each-ref", "--format=%(refname:short)", "refs/heads/I-1-root").splitlines()
    return {head for head in heads if split_plan_branch(head)[1]}


def _plan_rows(host: Path, branch: str) -> list[dict[str, Any]]:
    rows = read_merged_rows(str(host / "holon-knowledge/ledger/plans.jsonl"))
    return [row for row in rows if is_row_of_plan(row, branch)]


# why: the host pushes the branch after the container returns, and the next attempt starts from origin
def _host_pushes(host: Path) -> None:
    _git(host, "push", "-q", "origin", CHILD)


def test_the_first_plan_lands_on_the_child_branch_above_the_intent_commit(flow_repos, run_planner):
    host, _origin = flow_repos
    intent_commit = _publish_nested_child(host)

    assert run_planner(CHILD, write_file(VALID_PLAN)) == 0

    assert _plan_branches(host) == {CHILD}
    assert _git(host, "branch", "--show-current") == CHILD
    assert _git(host, "rev-parse", "HEAD^") == intent_commit
    (row,) = _plan_rows(host, CHILD)
    assert (row["plan_id"], row["intent_branch"]) == ("P-3-CLA-CO5.5", PLAN)
    assert row["plan_file"] == plan_file_for_branch(CHILD) == CHILD_PLAN_FILE
    assert "ledger_revision" not in row
    assert _git(host, "show", f"HEAD:{CHILD_PLAN_FILE}").startswith("# Plan for")


def test_the_child_plan_is_written_from_the_childs_own_intent(flow_repos, run_planner):
    host, _origin = flow_repos
    publish_intent_row(host, PLAN, "main", slug="parent", goal="The parent goal")
    publish_child(host, CHILD, PLAN, "parser", "The parser reads both forms")
    prompts: list[str] = []

    def turn(cmd: list[str], watch_path: str) -> Any:
        prompts.append(cmd[-1])
        return write_file(VALID_PLAN)(cmd, watch_path)

    assert run_planner(CHILD, turn) == 0

    served = json.loads(prompts[0].split("Intent metadata:\n", 1)[1].split("\n\n", 1)[0])
    assert (served["branch"], served["goal"]) == (CHILD.removesuffix("/_"), "The parser reads both forms")


def test_two_replans_amend_the_child_branch_with_rising_revisions(flow_repos, run_planner):
    host, _origin = flow_repos
    _publish_nested_child(host)

    for plan_text in (VALID_PLAN, SMALLER_PLAN, VALID_PLAN):
        assert run_planner(CHILD, write_file(plan_text)) == 0
        _host_pushes(host)

    assert _plan_branches(host) == {CHILD}
    assert [row.get("ledger_revision", 1) for row in _plan_rows(host, CHILD)] == [1, 2, 3]
    validate_ledger_file_unique_ids(str(host / "holon-knowledge/ledger/plans.jsonl"))
    assert _git(host, "rev-list", "--count", f"origin/{PLAN}..HEAD") == "4"


def test_a_backfilled_revision_is_counted(flow_repos, run_planner):
    host, _origin = flow_repos
    _publish_nested_child(host)
    assert run_planner(CHILD, write_file(VALID_PLAN)) == 0
    (first,) = _plan_rows(host, CHILD)
    with (host / "holon-knowledge/ledger/plans.jsonl").open("a", encoding="utf-8") as ledger:
        ledger.write(json.dumps({**first, "ledger_revision": 4}) + "\n")
    _git(host, "commit", "-q", "-am", "plan: decision recorded")
    _host_pushes(host)

    assert run_planner(CHILD, write_file(SMALLER_PLAN)) == 0

    assert max(row.get("ledger_revision", 1) for row in _plan_rows(host, CHILD)) == 5


@pytest.mark.parametrize(
    "failed_turns",
    [
        [stdout_only("")] * 3,
        [write_file("# Plan\n\ncut off", breach=BudgetBreach("plan", "turn", 300, 300))] * 3,
    ],
    ids=["silent", "budget-stop-after-a-partial-plan"],
)
def test_a_failed_replan_fails_and_leaves_the_earlier_plan_unchanged(flow_repos, run_planner, failed_turns):
    host, _origin = flow_repos
    _publish_nested_child(host)
    assert run_planner(CHILD, write_file(VALID_PLAN)) == 0
    _host_pushes(host)
    earlier_plan = (host / CHILD_PLAN_FILE).read_text(encoding="utf-8")

    assert run_planner(CHILD, *failed_turns) == 1

    assert (host / CHILD_PLAN_FILE).read_text(encoding="utf-8") == earlier_plan
    assert _git(host, "diff", "--stat", f"origin/{CHILD}", "HEAD", "--", CHILD_PLAN_FILE) == ""
    assert _git(host, "status", "--porcelain", "--", "plans") == ""
    assert len(_plan_rows(host, CHILD)) == 1


@pytest.mark.parametrize("branch", [ROOT, OLD_CHILD], ids=["root", "old-form-child"])
def test_an_intent_branch_still_gets_a_new_plan_branch(flow_repos, run_planner, branch):
    host, _origin = flow_repos
    publish_intent_row(host, branch, "main", slug="parser", goal="The parser reads both forms")

    assert run_planner(branch, write_file(VALID_PLAN)) == 0

    plan_branch = _git(host, "branch", "--show-current")
    parent, plan_id = split_plan_branch(plan_branch)
    assert parent == branch.removesuffix("/_") and plan_id.endswith("-CLA-CO5.5")
    (row,) = _plan_rows(host, plan_branch)
    assert row["intent_branch"] == branch
    assert row["plan_file"] == f"plans/{parent}/{plan_id}.md"
