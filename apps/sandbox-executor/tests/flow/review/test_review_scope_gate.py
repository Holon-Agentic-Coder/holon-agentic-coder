from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.review.approval_gates import IterationGates, diff_gate_of, record_iteration_gates
from sandbox_executor.flow.review.scope_gate import scope_gate_blockers
from sandbox_executor.git import run_git
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.review_ensemble import ConsensusVerdict

from tests.review_fakes import clean_reviewer

PLAN_BRANCH = "I-1-demo/P-1-plan/_"
EXECUTION_BRANCH = "I-1-demo/P-1-plan/E-1-exec/_"
PLANS = "holon-knowledge/ledger/plans.jsonl"
PLAN_ROW = {"intent_branch": "I-1-demo/_", "plan_id": "P-1-plan", "ledger_revision": 1}
WIDENED_TOUCH_SET = [{"path": "src/in_scope.py"}, {"path": "src/widened.py"}]
WIDENED_CHANGE = {"src/in_scope.py": "x = 1\n", "src/widened.py": "w = 1\n"}


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(["init", "-b", "main"], cwd=str(repo))
    run_git(["config", "user.name", "Test User"], cwd=str(repo))
    run_git(["config", "user.email", "test@example.com"], cwd=str(repo))
    _commit_files(repo, {"README.md": "init\n"}, "initial commit")
    return repo


def _commit_files(repo: Path, files: dict[str, str], message: str) -> str:
    for rel_path, content in files.items():
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    run_git(["add", *files.keys()], cwd=str(repo))
    run_git(["commit", "-m", message], cwd=str(repo))
    return run_git(["rev-parse", "HEAD"], cwd=str(repo)).stdout.strip()


def _add_plan_branch(repo: Path, plan_branch: str, touch_set: list[dict[str, Any]]) -> None:
    run_git(["checkout", "-b", plan_branch, "main"], cwd=str(repo))
    row = {**PLAN_ROW, "touch_set": touch_set}
    _commit_files(repo, {PLANS: json.dumps(row) + "\n"}, "add plan ledger")
    run_git(["checkout", "main"], cwd=str(repo))


def _add_widened_execution_branch(
    repo: Path, code_files: dict[str, str], correction_fields: dict[str, Any] | None = None
) -> str:
    run_git(["checkout", "-b", EXECUTION_BRANCH, PLAN_BRANCH], cwd=str(repo))
    plans = repo / PLANS
    correction = {
        **PLAN_ROW,
        "ledger_revision": 2,
        "replan_for": "P-1-plan",
        "touch_set": WIDENED_TOUCH_SET,
        **(correction_fields or {}),
    }
    ledger = plans.read_text(encoding="utf-8") + json.dumps(correction) + "\n"
    _commit_files(repo, {PLANS: ledger}, "record correction row")
    return _commit_files(repo, code_files, "widened change")


def _feature_commit(repo: Path, files: dict[str, str], branch: str = "feature") -> str:
    run_git(["checkout", "-b", branch, "main"], cwd=str(repo))
    return _commit_files(repo, files, "feature change")


def _ctx(repo: Path, intent_data: dict[str, Any], plan_branch: str = "") -> FlowContext:
    return FlowContext(
        repo_dir=str(repo),
        target_worktree=str(repo),
        agent="a",
        model="m",
        token_reduce=False,
        intent_data=intent_data,
        plan_branch=plan_branch,
    )


def _facts(head: str) -> IterationGates:
    reviewers = [clean_reviewer(1), clean_reviewer(2), clean_reviewer(3)]
    return IterationGates(head, 1, reviewers, 3, True, [], True, {}, "main", lambda _h: "pf2:f")


def test_changed_file_outside_scope_and_plan_blocks_approval(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    head = _feature_commit(repo, {"src/in_scope.py": "x = 1\n", "src/extra.py": "y = 2\n"})
    ctx = _ctx(repo, {"scope": ["src/in_scope.py"], "target_branch": "main"})

    expected = "changed file outside intent scope and plan touch set: src/extra.py"
    assert scope_gate_blockers(ctx, str(repo), head, base_branch="main") == (expected,)

    record_iteration_gates(ctx, _facts(head), ConsensusVerdict.APPROVED)
    gate = diff_gate_of(ctx)
    assert gate is not None and gate.approved is False
    assert any(f"[Review Loop] Scope gate blocker: {expected}" in line for line in ctx.logs)


def test_file_in_plan_touch_set_but_not_intent_scope_is_allowed(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _add_plan_branch(repo, PLAN_BRANCH, [{"path": "src/planned.py"}])
    head = _feature_commit(repo, {"src/in_scope.py": "x = 1\n", "src/planned.py": "z = 3\n"})
    ctx = _ctx(repo, {"scope": ["src/in_scope.py"], "target_branch": "main"}, plan_branch=PLAN_BRANCH)

    assert scope_gate_blockers(ctx, str(repo), head, base_branch="main") == ()

    record_iteration_gates(ctx, _facts(head), ConsensusVerdict.APPROVED)
    gate = diff_gate_of(ctx)
    assert gate is not None and gate.approved is True


def test_scope_expansion_string_and_dict_entries_are_allowed(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    head = _feature_commit(
        repo,
        {
            "src/in_scope.py": "x = 1\n",
            "src/expanded_str.py": "a = 1\n",
            "src/expanded_dict.py": "b = 2\n",
        },
    )
    ctx = _ctx(
        repo,
        {
            "scope": ["src/in_scope.py"],
            "scope_expansion": ["src/expanded_str.py (new)", {"path": "new: src/expanded_dict.py"}],
            "target_branch": "main",
        },
    )

    assert scope_gate_blockers(ctx, str(repo), head, base_branch="main") == ()


def test_metadata_generated_ledger_plan_and_execution_paths_are_ignored(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    head = _feature_commit(
        repo,
        {
            "holon-knowledge/ledger/executions.jsonl": "{}\n",
            "plans/I-1/P-1.md": "# plan\n",
            "executions/I-1/E-1.md": "# exec\n",
            ".holon/state.json": "{}\n",
            "apps/sandbox-executor/src/sandbox_executor/flow/lazy_exports.json": "{}\n",
        },
    )
    ctx = _ctx(repo, {"scope": ["src/in_scope.py"], "target_branch": "main"})

    assert scope_gate_blockers(ctx, str(repo), head, base_branch="main") == ()


def test_fail_open_on_missing_scope_non_git_or_unresolvable_refs(tmp_path: Path) -> None:
    non_git = tmp_path / "plain"
    non_git.mkdir()
    plain_ctx = _ctx(non_git, {"scope": ["src/in_scope.py"]})
    assert scope_gate_blockers(plain_ctx, str(non_git), "HEAD") == ()
    assert scope_gate_blockers(plain_ctx, "", "HEAD") == ()

    repo = _init_repo(tmp_path)
    head = _feature_commit(repo, {"src/extra.py": "y = 2\n"})
    no_scope_ctx = _ctx(repo, {"target_branch": "main"})
    empty_scope_ctx = _ctx(repo, {"scope": [], "target_branch": "main"})
    scoped_ctx = _ctx(repo, {"scope": ["src/in_scope.py"], "target_branch": "main"})

    assert scope_gate_blockers(no_scope_ctx, str(repo), head, base_branch="main") == ()
    assert scope_gate_blockers(empty_scope_ctx, str(repo), head, base_branch="main") == ()
    assert scope_gate_blockers(scoped_ctx, str(repo), "", base_branch="main") == ()
    assert scope_gate_blockers(scoped_ctx, str(repo), None, base_branch="main") == ()
    assert scope_gate_blockers(scoped_ctx, str(repo), "0" * 40, base_branch="main") == ()
    assert scope_gate_blockers(scoped_ctx, str(repo), head, base_branch="nonexistent-base") == ()


def _plan_branch_paths(repo: Path) -> list[str]:
    rows = read_merged_rows_at_ref(str(repo), PLAN_BRANCH, "plans.jsonl")
    return [entry["path"] for row in rows for entry in row["touch_set"]]


def test_a_correction_row_only_on_the_execution_branch_allows_the_widened_file(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _add_plan_branch(repo, PLAN_BRANCH, [{"path": "src/in_scope.py"}])
    head = _add_widened_execution_branch(repo, WIDENED_CHANGE)
    ctx = _ctx(repo, {"scope": ["src/in_scope.py"], "target_branch": "main"}, plan_branch=PLAN_BRANCH)

    assert scope_gate_blockers(ctx, str(repo), head, base_branch="main") == ()
    assert "src/widened.py" not in _plan_branch_paths(repo)


def test_a_changed_file_in_no_plan_row_or_correction_is_still_refused(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _add_plan_branch(repo, PLAN_BRANCH, [{"path": "src/in_scope.py"}])
    head = _add_widened_execution_branch(repo, {**WIDENED_CHANGE, "src/stray.py": "s = 1\n"})
    ctx = _ctx(repo, {"scope": ["src/in_scope.py"], "target_branch": "main"}, plan_branch=PLAN_BRANCH)

    expected = "changed file outside intent scope and plan touch set: src/stray.py"
    assert scope_gate_blockers(ctx, str(repo), head, base_branch="main") == (expected,)


IGNORED_ROW_CASES = [
    pytest.param(
        {"plan_id": "P-2-other", "replan_for": "", "supersedes_plan_id": "P-1-plan"},
        {},
        "not a row of this plan",
        id="names-this-plan-only-as-superseded",
    ),
    pytest.param({"plan_id": "P-2-other"}, {}, "not a row of this plan", id="names-this-plan-only-as-replan-for"),
    pytest.param(
        {"plan_id": "", "replan_for": "", "plan_branch": PLAN_BRANCH}, {}, "no own plan branch", id="no-own-plan-branch"
    ),
    pytest.param(
        {"plan_branch": "I-1-demo/P-2-other/_"},
        {},
        "own plan branch names another plan",
        id="own-plan-branch-names-another-plan",
    ),
    pytest.param({"ledger_revision": 1}, {}, "revision not above plan branch", id="revision-equal-to-plan-branch"),
    pytest.param(
        {"touch_set": [*WIDENED_TOUCH_SET, {"path": "src/*.py"}]}, {}, "wildcard entry src/*.py", id="wildcard-entry"
    ),
    pytest.param(
        {"touch_set": [*WIDENED_TOUCH_SET, {"path": "docs/"}]}, {}, "directory entry docs/", id="trailing-slash-entry"
    ),
    pytest.param(
        {"touch_set": [*WIDENED_TOUCH_SET, {"path": "src/pkg"}]},
        {"src/pkg/mod.py": "m = 1\n"},
        "directory entry src/pkg",
        id="entry-is-a-directory-at-the-head",
    ),
]


@pytest.mark.parametrize(("correction_fields", "extra_files", "reason"), IGNORED_ROW_CASES)
def test_an_execution_branch_row_that_is_no_correction_of_this_plan_is_ignored_and_logged(
    tmp_path: Path, correction_fields: dict[str, Any], extra_files: dict[str, str], reason: str
) -> None:
    repo = _init_repo(tmp_path)
    _add_plan_branch(repo, PLAN_BRANCH, [{"path": "src/in_scope.py"}])
    head = _add_widened_execution_branch(repo, {**WIDENED_CHANGE, **extra_files}, correction_fields)
    ctx = _ctx(repo, {"scope": ["src/in_scope.py"], "target_branch": "main"}, plan_branch=PLAN_BRANCH)

    blockers = scope_gate_blockers(ctx, str(repo), head, base_branch="main")

    assert "changed file outside intent scope and plan touch set: src/widened.py" in blockers
    assert any(f"Scope gate: ignored execution-branch plan row ({reason}" in line for line in ctx.logs)


@pytest.mark.parametrize("excluding_list", ["out_of_scope", "reserved"])
def test_an_execution_branch_row_naming_a_file_the_intent_excludes_is_ignored_and_logged(
    tmp_path: Path, excluding_list: str
) -> None:
    repo = _init_repo(tmp_path)
    _add_plan_branch(repo, PLAN_BRANCH, [{"path": "src/in_scope.py"}])
    head = _add_widened_execution_branch(repo, WIDENED_CHANGE)
    intent = {"scope": ["src/in_scope.py"], "target_branch": "main", excluding_list: ["src/widened.py"]}
    ctx = _ctx(repo, intent, plan_branch=PLAN_BRANCH)

    blockers = scope_gate_blockers(ctx, str(repo), head, base_branch="main")

    assert blockers == ("changed file outside intent scope and plan touch set: src/widened.py",)
    expected = f"excluded by intent: src/widened.py matched the intent's {excluding_list} list"
    assert any(expected in line for line in ctx.logs)


def test_an_execution_branch_row_with_a_malformed_touch_set_never_crashes_or_passes(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _add_plan_branch(repo, PLAN_BRANCH, [{"path": "src/in_scope.py"}])
    head = _add_widened_execution_branch(repo, WIDENED_CHANGE, {"touch_set": "src/widened.py"})
    ctx = _ctx(repo, {"scope": ["src/in_scope.py"], "target_branch": "main"}, plan_branch=PLAN_BRANCH)

    blockers = scope_gate_blockers(ctx, str(repo), head, base_branch="main")

    assert blockers == ("changed file outside intent scope and plan touch set: src/widened.py",)
