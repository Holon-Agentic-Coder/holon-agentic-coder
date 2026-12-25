from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.review.approval_gates import IterationGates, diff_gate_of, record_iteration_gates
from sandbox_executor.flow.review.scope_gate import scope_gate_blockers
from sandbox_executor.flow.stages.touch_set_guard import touch_set_violation
from sandbox_executor.flow.trusted_widenings import _record_accepted, _record_widening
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
    repo, origin = tmp_path / "repo", tmp_path / "origin.git"
    repo.mkdir()
    run_git(["init", "-q", "--bare", "-b", "main", str(origin)], cwd=str(tmp_path))
    run_git(["init", "-b", "main"], cwd=str(repo))
    run_git(["remote", "add", "origin", str(origin)], cwd=str(repo))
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


def _add_plan_branch(repo: Path, plan_branch: str, touch_set: list[dict[str, Any]], *, published: bool = True) -> None:
    run_git(["checkout", "-b", plan_branch, "main"], cwd=str(repo))
    row = {**PLAN_ROW, "touch_set": touch_set}
    _commit_files(repo, {PLANS: json.dumps(row) + "\n"}, "add plan ledger")
    run_git(["checkout", "main"], cwd=str(repo))
    if published:
        run_git(["push", "-q", "origin", f"{plan_branch}:refs/heads/{plan_branch}"], cwd=str(repo))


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


@pytest.mark.parametrize("forged_ref", [f"refs/heads/{PLAN_BRANCH}", f"refs/remotes/origin/{PLAN_BRANCH}"])
def test_a_plan_ref_origin_does_not_hold_never_widens_the_scope(tmp_path: Path, forged_ref: str) -> None:
    repo = _init_repo(tmp_path)
    _add_plan_branch(repo, PLAN_BRANCH, [{"path": "src/in_scope.py"}])
    run_git(["checkout", "-b", "forged", PLAN_BRANCH], cwd=str(repo))
    forged_row = {**PLAN_ROW, "ledger_revision": 2, "touch_set": [{"path": "src/planned.py"}]}
    forged = _commit_files(repo, {PLANS: json.dumps(forged_row) + "\n"}, "forge plan row")
    run_git(["update-ref", "-d", f"refs/remotes/origin/{PLAN_BRANCH}"], cwd=str(repo))
    run_git(["update-ref", forged_ref, forged], cwd=str(repo))
    head = _feature_commit(repo, {"src/in_scope.py": "x = 1\n", "src/planned.py": "z = 3\n"})
    ctx = _ctx(repo, {"scope": ["src/in_scope.py"], "target_branch": "main"}, plan_branch=PLAN_BRANCH)

    blockers = scope_gate_blockers(ctx, str(repo), head, base_branch="main")

    assert blockers == (_no_state_blocker("src/planned.py"),)
    assert touch_set_violation(ctx, ["src/in_scope.py", "src/planned.py"]) == ["src/planned.py"]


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


def _no_state_blocker(path: str) -> str:
    return (
        f"changed file outside intent scope and plan touch set: {path} (no host record of a widening for P-1-plan; "
        "the way on is a re-plan that records it in the touch set)"
    )


def _gate(repo: Path, head: str, intent: dict[str, Any] | None = None) -> tuple[tuple[str, ...], FlowContext]:
    ctx = _ctx(repo, intent or {"scope": ["src/in_scope.py"], "target_branch": "main"}, plan_branch=PLAN_BRANCH)
    return scope_gate_blockers(ctx, str(repo), head, base_branch="main"), ctx


def _widened_repo(tmp_path: Path, extra_files: dict[str, str] | None = None) -> tuple[Path, str]:
    repo = _init_repo(tmp_path)
    _add_plan_branch(repo, PLAN_BRANCH, [{"path": "src/in_scope.py"}])
    return repo, _add_widened_execution_branch(repo, {**WIDENED_CHANGE, **(extra_files or {})})


def test_a_host_recorded_widening_allows_the_widened_file_with_the_plan_branch_unchanged(tmp_path: Path) -> None:
    repo, head = _widened_repo(tmp_path)
    _record_widening(str(repo), "P-1-plan", ["src/widened.py"], "review widening", "run-1")

    blockers, _ctx_used = _gate(repo, head)

    assert blockers == ()
    assert "src/widened.py" not in _plan_branch_paths(repo)


def test_a_changed_file_in_no_recorded_set_is_still_refused(tmp_path: Path) -> None:
    repo, head = _widened_repo(tmp_path, {"src/stray.py": "s = 1\n"})
    _record_widening(str(repo), "P-1-plan", ["src/widened.py"], "review widening", "run-1")

    blockers, _ctx_used = _gate(repo, head)

    assert blockers == ("changed file outside intent scope and plan touch set: src/stray.py",)


def test_a_forged_execution_branch_row_without_a_host_record_is_ignored_logged_and_ends_in_a_replan(
    tmp_path: Path,
) -> None:
    repo, head = _widened_repo(tmp_path)

    blockers, ctx = _gate(repo, head)

    assert blockers == (_no_state_blocker("src/widened.py"),)
    assert any("ignored execution-branch plan row (not host-recorded): src/widened.py" in line for line in ctx.logs)
    assert ctx.review_state["blocked_on"]["head_sha"] == head
    assert "the way on is a re-plan" in ctx.review_state["blocked_on"]["reason"]


def test_an_execution_branch_row_is_ignored_even_beside_a_host_record_of_another_file(tmp_path: Path) -> None:
    repo, head = _widened_repo(tmp_path)
    _record_widening(str(repo), "P-1-plan", ["src/other.py"], "review widening", "run-1")

    blockers, ctx = _gate(repo, head)

    assert blockers == ("changed file outside intent scope and plan touch set: src/widened.py",)
    assert any("ignored execution-branch plan row (not host-recorded)" in line for line in ctx.logs)


@pytest.mark.parametrize("location", ["canonical", "pending"])
def test_an_uncommitted_worktree_plans_row_is_ignored(tmp_path: Path, location: str) -> None:
    repo = _init_repo(tmp_path)
    _add_plan_branch(repo, PLAN_BRANCH, [{"path": "src/in_scope.py"}])
    run_git(["checkout", "-b", EXECUTION_BRANCH, PLAN_BRANCH], cwd=str(repo))
    head = _commit_files(repo, WIDENED_CHANGE, "widened change")
    forged = {**PLAN_ROW, "ledger_revision": 5, "touch_set": WIDENED_TOUCH_SET}
    target = repo / (PLANS if location == "canonical" else "holon-knowledge/ledger/pending/plans/forged.jsonl")
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(forged) + "\n")

    blockers, _ctx_used = _gate(repo, head)

    assert blockers == (_no_state_blocker("src/widened.py"),)


REFUSED_ADDITION_CASES = [
    pytest.param("src/*.py", {}, "wildcard entry src/*.py", id="wildcard"),
    pytest.param("src/", {}, "directory entry src/", id="trailing-slash"),
    pytest.param("src/pkg", {"src/pkg/mod.py": "m = 1\n"}, "directory entry src/pkg", id="directory-at-the-head"),
]


@pytest.mark.parametrize(("addition", "extra_files", "reason"), REFUSED_ADDITION_CASES)
def test_a_host_widening_that_is_not_an_exact_file_is_refused_and_logged(
    tmp_path: Path, addition: str, extra_files: dict[str, str], reason: str
) -> None:
    repo, head = _widened_repo(tmp_path, extra_files)
    _record_widening(str(repo), "P-1-plan", [addition], "review widening", "run-1")

    blockers, ctx = _gate(repo, head)

    assert "changed file outside intent scope and plan touch set: src/widened.py" in blockers
    assert any(f"refused host-recorded widening of P-1-plan ({reason})" in line for line in ctx.logs)


@pytest.mark.parametrize("excluding_list", ["out_of_scope", "reserved"])
def test_a_host_widening_of_an_excluded_file_not_named_in_scope_is_refused(tmp_path: Path, excluding_list: str) -> None:
    repo, head = _widened_repo(tmp_path)
    _record_widening(str(repo), "P-1-plan", ["src/widened.py"], "review widening", "run-1")
    intent = {"scope": ["src/in_scope.py"], "target_branch": "main", excluding_list: ["src/widened.py"]}

    blockers, ctx = _gate(repo, head, intent)

    assert blockers == ("changed file outside intent scope and plan touch set: src/widened.py",)
    assert any("refused host-recorded widening of P-1-plan (excluded by intent:" in line for line in ctx.logs)


def test_a_host_widening_named_exactly_in_scope_beats_an_exclusion(tmp_path: Path) -> None:
    repo, head = _widened_repo(tmp_path)
    _record_widening(str(repo), "P-1-plan", ["src/widened.py"], "review widening", "run-1")
    intent = {"scope": ["src/in_scope.py"], "root_scope": ["src/widened.py"], "target_branch": "main"}
    intent["out_of_scope"] = ["src/"]

    blockers, ctx = _gate(repo, head, intent)

    assert blockers == ()
    assert not any("refused host-recorded widening" in line for line in ctx.logs)


def test_a_malformed_host_record_is_read_as_no_record(tmp_path: Path) -> None:
    repo, head = _widened_repo(tmp_path)
    _record_widening(str(repo), "P-1-plan", ["src/widened.py"], "review widening", "run-1")
    (state_file,) = (Path(os.environ["HOME"]) / ".holon" / "flow-trust").glob("*.json")
    state_file.write_text("{broken", encoding="utf-8")

    blockers, _ctx_used = _gate(repo, head)

    assert blockers == (_no_state_blocker("src/widened.py"),)


def test_a_plan_with_glob_and_directory_entries_keeps_its_widening(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    accepted = [{"path": "src/in_scope.py"}, {"path": "src/pkg/"}, {"path": "lib/*.py"}]
    _add_plan_branch(repo, PLAN_BRANCH, accepted)
    files = {**WIDENED_CHANGE, "src/pkg/mod.py": "m = 1\n", "lib/util.py": "u = 1\n"}
    head = _add_widened_execution_branch(repo, files)
    _record_accepted(str(repo), "P-1-plan", accepted, "run-0")
    _record_widening(str(repo), "P-1-plan", ["src/widened.py"], "review widening", "run-1")

    blockers, ctx = _gate(repo, head)

    assert blockers == ()
    assert not any("refused host-recorded widening" in line for line in ctx.logs)


def _repo_with_plan_rows(root: Path, rows: list[dict[str, Any]]) -> tuple[Path, str]:
    root.mkdir()
    repo = _init_repo(root)
    run_git(["checkout", "-b", PLAN_BRANCH, "main"], cwd=str(repo))
    _commit_files(repo, {PLANS: "".join(json.dumps(row) + "\n" for row in rows)}, "plan rows")
    run_git(["push", "-q", "origin", f"{PLAN_BRANCH}:refs/heads/{PLAN_BRANCH}"], cwd=str(repo))
    run_git(["checkout", "-b", EXECUTION_BRANCH, PLAN_BRANCH], cwd=str(repo))
    return repo, _commit_files(repo, {**WIDENED_CHANGE, "src/stray.py": "s = 1\n"}, "change")


def test_row_order_and_equal_revision_duplicates_do_not_change_the_result(tmp_path: Path) -> None:
    first = {**PLAN_ROW, "touch_set": [{"path": "src/in_scope.py"}]}
    second = {**PLAN_ROW, "ledger_revision": 2, "touch_set": WIDENED_TOUCH_SET}
    duplicate = {**second, "touch_set": list(reversed(WIDENED_TOUCH_SET))}
    results = []
    for index, rows in enumerate(([first, second, duplicate], [duplicate, first, second], [second, duplicate, first])):
        repo, head = _repo_with_plan_rows(tmp_path / f"order-{index}", rows)
        results.append(_gate(repo, head)[0])

    assert results == [(_no_state_blocker("src/stray.py"),)] * 3


@pytest.mark.parametrize("published", [True, False])
def test_only_a_plan_branch_row_origin_holds_widens_the_gate(tmp_path: Path, published: bool) -> None:
    repo = _init_repo(tmp_path)
    _add_plan_branch(repo, PLAN_BRANCH, [{"path": "src/planned.py"}], published=published)
    head = _feature_commit(repo, {"src/planned.py": "p = 1\n"})

    blockers, ctx = _gate(repo, head)

    assert blockers == (() if published else (_no_state_blocker("src/planned.py"),))
    assert ("blocked_on" in ctx.review_state) is not published


def test_an_unlistable_origin_is_reported_without_a_replan_halt(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _add_plan_branch(repo, PLAN_BRANCH, [{"path": "src/planned.py"}])
    head = _feature_commit(repo, {"src/planned.py": "p = 1\n"})
    run_git(["remote", "set-url", "origin", str(tmp_path / "missing.git")], cwd=str(repo))

    blockers, ctx = _gate(repo, head)

    assert blockers == (
        "changed file outside intent scope and plan touch set: src/planned.py (origin could not be listed to "
        "verify the plan branch of P-1-plan; retry once origin is reachable)",
    )
    assert "blocked_on" not in ctx.review_state
