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
from sandbox_executor.flow.stages.plan_amend import AMENDMENT_IN_PLACE_KEY, InPlaceAmendment, revise_plan_args
from sandbox_executor.ledger import read_merged_rows, validate_ledger_file_unique_ids
from sandbox_executor.plan_paths import is_row_of_plan, plan_file_for_branch, split_plan_branch

from tests.flow.conftest import _flow_repos_template, flow_repos
from tests.flow.decomposition_fakes import AGENT, MODEL, child_branch, publish_child, publish_intent_row
from tests.flow.helpers import _append_jsonl, _dispatch_context, _git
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

    def run(branch: str, *turns: Any, extra_args: tuple[str, ...] = ()) -> int:
        scripted = list(turns)
        monkeypatch.setattr(planner, "run_turn", lambda cmd, **kw: scripted.pop(0)(cmd, kw["watch_path"]))
        monkeypatch.setattr(sys, "argv", ["planner.py", branch, AGENT, MODEL, *extra_args])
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
        # why: the host pushes the branch after the container returns, and the next attempt starts from origin
        _git(host, "push", "-q", "origin", CHILD)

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
    _git(host, "push", "-q", "origin", CHILD)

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
    _git(host, "push", "-q", "origin", CHILD)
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


AMENDED_GOAL = "The parser reads both forms and reports the line"


def _published_root_plan(host: Path, run_planner: RunPlanner) -> str:
    publish_intent_row(host, ROOT, "main", slug="parser", goal="The parser reads both forms")
    assert run_planner(ROOT, write_file(VALID_PLAN)) == 0
    plan_branch = _git(host, "branch", "--show-current")
    _git(host, "push", "-q", "origin", plan_branch)
    return plan_branch


def _record_amendment(host: Path, plan_branch: str, **row_fields: Any) -> str:
    row = {"branch": ROOT.removesuffix("/_"), "slug": "parser", "status": "amended", "ledger_revision": 2}
    _append_jsonl(host / "holon-knowledge/ledger/intents.jsonl", {**row, **row_fields})
    _git(host, "commit", "-q", "-am", "intent: record amendment row")
    _git(host, "push", "-q", "origin", plan_branch)
    return _git(host, "rev-parse", "HEAD")


def _prompt_recorder(prompts: list[str]) -> Callable[[list[str], str], Any]:
    def turn(cmd: list[str], watch_path: str) -> Any:
        prompts.append(cmd[-1])
        return write_file(SMALLER_PLAN)(cmd, watch_path)

    return turn


def test_the_host_token_revises_a_root_plan_on_top_of_its_own_tip(flow_repos, run_planner):
    host, _origin = flow_repos
    plan_branch = _published_root_plan(host, run_planner)
    amendment = InPlaceAmendment(("goal", "acceptance_criteria"), plan_branch, 1)
    amended_tip = _record_amendment(
        host, plan_branch, goal=AMENDED_GOAL, **{AMENDMENT_IN_PLACE_KEY: amendment.as_metadata()}
    )
    context = _dispatch_context(host, None, intent_branch=ROOT, plan_branch=plan_branch)
    context.intent_data[AMENDMENT_IN_PLACE_KEY] = amendment.as_metadata()
    host_args = revise_plan_args(context, ROOT.removesuffix("/_"))
    prompts: list[str] = []

    assert run_planner(ROOT, _prompt_recorder(prompts), extra_args=tuple(host_args)) == 0

    assert host_args == [f"--revise-plan={plan_branch}"]
    assert _plan_branches(host) == {plan_branch}
    assert _git(host, "branch", "--show-current") == plan_branch
    assert _git(host, "merge-base", amended_tip, "HEAD") == amended_tip != _git(host, "rev-parse", "HEAD")
    first, second = _plan_rows(host, plan_branch)
    assert (second["plan_id"], second["plan_file"]) == (first["plan_id"], first["plan_file"])
    assert (first.get("ledger_revision", 1), second["ledger_revision"]) == (1, 2)
    assert "Add half of the validator" in _git(host, "show", f"HEAD:{second['plan_file']}")
    notice = prompts[0].split("## Re-plan request", 1)[1]
    assert f"The intent was amended after the plan on '{plan_branch}' was written." in notice
    assert "Amended intent field(s): goal, acceptance_criteria." in notice
    assert f"`git show HEAD:{second['plan_file']}`" in notice
    assert "Do not add a sub-intent list" in notice
    served = json.loads(prompts[0].split("Intent metadata:\n", 1)[1].split("\n\n", 1)[0])
    assert served["goal"] == AMENDED_GOAL


def test_an_amendment_row_without_recorded_fields_is_named_from_the_row_difference(flow_repos, run_planner):
    host, _origin = flow_repos
    plan_branch = _published_root_plan(host, run_planner)
    _record_amendment(host, plan_branch, goal=AMENDED_GOAL)
    prompts: list[str] = []

    assert run_planner(ROOT, _prompt_recorder(prompts), extra_args=(f"--revise-plan={plan_branch}",)) == 0

    assert "Amended intent field(s): goal." in prompts[0]


def test_the_amendment_notice_stands_in_front_of_pending_replan_feedback(flow_repos, run_planner, monkeypatch):
    host, _origin = flow_repos
    plan_branch = _published_root_plan(host, run_planner)
    monkeypatch.setenv("HOLON_REPLAN_FEEDBACK", "Split the first step.")
    prompts: list[str] = []

    assert run_planner(ROOT, _prompt_recorder(prompts), extra_args=(f"--revise-plan={plan_branch}",)) == 0

    request = prompts[0].split("## Re-plan request", 1)[1]
    assert 0 < request.index("The intent was amended") < request.index("Split the first step.")
    assert "Amended intent field(s): not recorded" in request


@pytest.mark.parametrize(
    "revised",
    [
        "I-2-other/P-2-CLA-CO5.5/_",
        "I-1-root/P-x/_",
        "I-1-root/P-2-CLA-CO5.5",
        "I-1-root/P-2-CLA-CO5.5/P-3-CLA-CO5.5/_",
        "I-1-root/../I-1-root/P-2-CLA-CO5.5/_",
        "I-1-root/P-2-CLA-CO5.5/_",
        "",
    ],
    ids=["other-intent", "malformed-id", "no-branch-suffix", "nested", "path-walk", "absent-branch", "empty"],
)
def test_a_token_naming_no_existing_plan_branch_of_the_intent_is_refused(flow_repos, run_planner, capsys, revised):
    host, _origin = flow_repos
    plan_branch = _published_root_plan(host, run_planner)
    tip = _git(host, "rev-parse", "HEAD")

    assert run_planner(ROOT, write_file(SMALLER_PLAN), extra_args=(f"--revise-plan={revised}",)) == 1

    printed = capsys.readouterr()
    assert f"Error: '{revised}' is not a plan branch" in printed.err or f"branch '{revised}' does not" in printed.out
    assert _plan_branches(host) == {plan_branch}
    assert (_git(host, "rev-parse", "HEAD"), _git(host, "status", "--porcelain")) == (tip, "")
    assert len(_plan_rows(host, plan_branch)) == 1


def test_a_sub_intent_branch_is_never_revised_through_the_token(flow_repos, run_planner, capsys):
    host, _origin = flow_repos
    intent_commit = _publish_nested_child(host)
    nested = child_branch(CHILD, 4)

    assert run_planner(CHILD, write_file(VALID_PLAN), extra_args=(f"--revise-plan={nested}",)) == 1

    assert f"Error: '{nested}' is not a plan branch of the intent '{CHILD}'" in capsys.readouterr().err
    assert _plan_branches(host) == {CHILD}
    assert (_git(host, "rev-parse", CHILD), _plan_rows(host, CHILD)) == (intent_commit, [])
