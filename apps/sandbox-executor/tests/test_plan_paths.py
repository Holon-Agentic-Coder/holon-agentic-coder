import re

import pytest
from sandbox_executor.plan_paths import (
    HISTORICAL_PLANS_VIOLATION,
    PLAN_FILE_PATTERN,
    active_intent_plan_prefix,
    bare_branch,
    calibration_report_candidates,
    calibration_report_for_branch,
    calibration_report_rel,
    disallowed_historical_plan_paths,
    historical_plan_refusal,
    is_calibration_report_path,
    is_child_plan_branch,
    is_row_of_plan,
    legacy_plan_file_rel,
    plan_branch_from_path,
    plan_branch_of,
    plan_file_candidates,
    plan_file_for_branch,
    plan_file_rel,
    recorded_plan_file,
    split_plan_branch,
)

ROOT = "I-1794567515-sleepfix"
PLAN = "P-1794567531-CLA-CS5.5"
EXEC = "E-1794567598-CLA-CS5.5"
CHILD = f"{ROOT}--1-add-the-parser"
CHILD_UNDER_PLAN = f"{ROOT}/P-1794567520-CLA-CO5.5--2-add-the-cli-flag"
NESTED_PARENT_PLAN = "P-1794567520-CLA-CO5.5"
NEW_CHILD = f"{ROOT}/{NESTED_PARENT_PLAN}/{PLAN}"
PARENT_EXECUTION = f"{ROOT}/{NESTED_PARENT_PLAN}/{EXEC}"
GRANDCHILD_PLAN = "P-1794567700-CLA-CS5.5-2"

NESTING_CASES = [
    (f"{ROOT}/{PLAN}/_", ROOT, PLAN),
    (f"{CHILD}/{PLAN}/_", CHILD, PLAN),
    (f"{ROOT}/{NESTED_PARENT_PLAN}/{PLAN}/_", f"{ROOT}/{NESTED_PARENT_PLAN}", PLAN),
    (f"{CHILD_UNDER_PLAN}/{PLAN}/_", CHILD_UNDER_PLAN, PLAN),
    (f"{PARENT_EXECUTION}/{PLAN}/_", PARENT_EXECUTION, PLAN),
    (f"{NEW_CHILD}/{GRANDCHILD_PLAN}/_", NEW_CHILD, GRANDCHILD_PLAN),
]


@pytest.mark.parametrize(("branch", "parent", "plan_id"), NESTING_CASES)
def test_plan_file_and_report_mirror_the_branch_nesting(branch: str, parent: str, plan_id: str) -> None:
    assert split_plan_branch(branch) == (parent, plan_id)
    assert plan_file_for_branch(branch) == f"plans/{parent}/{plan_id}.md"
    assert calibration_report_for_branch(branch) == f"plans/{parent}/{plan_id}_calibration.md"
    assert plan_file_rel(parent, plan_id) == plan_file_for_branch(branch)
    assert calibration_report_rel(f"{parent}/_", plan_id) == calibration_report_for_branch(branch)
    assert re.fullmatch(PLAN_FILE_PATTERN, plan_file_for_branch(branch))
    assert plan_branch_from_path(plan_file_for_branch(branch)) == bare_branch(branch)
    assert plan_branch_from_path(calibration_report_for_branch(branch)) == bare_branch(branch)
    assert is_calibration_report_path(calibration_report_for_branch(branch))


@pytest.mark.parametrize(
    "branch",
    [
        f"{ROOT}/{PLAN}/{EXEC}/_",
        f"{ROOT}/{PLAN}/{EXEC}/calibrated",
        f"origin/{ROOT}/{PLAN}/{EXEC}/_",
        f"refs/remotes/origin/{ROOT}/{PLAN}/_",
        f"refs/heads/{ROOT}/{PLAN}/{EXEC}/_",
    ],
)
def test_every_branch_below_a_plan_resolves_to_that_plan(branch: str) -> None:
    assert plan_branch_of(branch) == f"{ROOT}/{PLAN}"
    assert plan_file_for_branch(branch) == f"plans/{ROOT}/{PLAN}.md"


@pytest.mark.parametrize("child", [NEW_CHILD, f"{PARENT_EXECUTION}/{PLAN}", f"{NEW_CHILD}/{GRANDCHILD_PLAN}"])
def test_an_execution_below_a_child_plan_resolves_to_that_child_and_not_to_an_ancestor(child: str) -> None:
    assert plan_branch_of(f"{child}/{EXEC}/_") == child
    assert plan_branch_of(f"origin/{child}/{EXEC}/calibrated") == child
    assert plan_file_for_branch(f"{child}/{EXEC}/_") == f"plans/{child}.md"


@pytest.mark.parametrize(
    "branch",
    [
        NEW_CHILD,
        f"{NEW_CHILD}/_",
        f"origin/{NEW_CHILD}/_",
        f"{NEW_CHILD}-2/_",
        f"{PARENT_EXECUTION}/{PLAN}/_",
        f"{NEW_CHILD}/{GRANDCHILD_PLAN}/_",
    ],
)
def test_a_plan_below_a_plan_or_an_execution_is_a_child_plan_branch(branch: str) -> None:
    assert is_child_plan_branch(branch)


@pytest.mark.parametrize(
    "branch",
    [
        "",
        "main",
        PLAN,
        f"{ROOT}/_",
        f"{ROOT}/{PLAN}/_",
        f"{CHILD}/{PLAN}/_",
        f"{CHILD_UNDER_PLAN}/_",
        f"{CHILD_UNDER_PLAN}/{PLAN}/_",
        f"{NEW_CHILD}/{EXEC}/_",
    ],
)
def test_roots_old_children_and_executions_are_not_child_plan_branches(branch: str) -> None:
    assert not is_child_plan_branch(branch)


@pytest.mark.parametrize("branch", [f"{ROOT}/_", f"{CHILD_UNDER_PLAN}/_", "E-1-x", "", "main"])
def test_a_branch_naming_no_plan_has_no_plan_file(branch: str) -> None:
    assert split_plan_branch(branch) == ("", "")
    assert plan_file_for_branch(branch) == ""
    assert calibration_report_for_branch(branch) == ""


def test_legacy_flat_locations_stay_readable_after_the_new_layout() -> None:
    legacy_id = "P-1794192045-c23d4516-claude-agent-claude-opus-5-5"
    assert plan_file_candidates(ROOT, legacy_id) == [f"plans/{ROOT}/{legacy_id}.md", f"plans/{legacy_id}.md"]
    assert calibration_report_candidates(ROOT, legacy_id)[-1] == f"plans/{legacy_id}_calibration.md"
    assert plan_file_rel("", legacy_id) == legacy_plan_file_rel(legacy_id)
    assert re.fullmatch(PLAN_FILE_PATTERN, legacy_plan_file_rel(legacy_id))
    assert re.fullmatch(PLAN_FILE_PATTERN, f"plans/legacy/{legacy_id}.md")
    assert plan_branch_from_path(f"plans/legacy/{legacy_id}.md") == legacy_id
    assert is_calibration_report_path(f"plans/{legacy_id}_calibration.md")


@pytest.mark.parametrize(
    "path",
    ["plans/../P-1.md", "plans/P-x/../../README.md", "plans/sub/P-1.md", "README.md", "plans/I-1-x/notes.md"],
)
def test_the_plan_file_pattern_rejects_foreign_or_escaping_paths(path: str) -> None:
    assert not re.fullmatch(PLAN_FILE_PATTERN, path)


def test_a_recorded_plan_file_wins_and_a_foreign_one_falls_back_to_the_branch() -> None:
    branch = f"{ROOT}/{PLAN}/_"
    assert recorded_plan_file(f"plans/{PLAN}.md", branch) == f"plans/{PLAN}.md"
    assert recorded_plan_file("README.md", branch) == f"plans/{ROOT}/{PLAN}.md"
    assert recorded_plan_file(None, branch) == f"plans/{ROOT}/{PLAN}.md"


def test_a_plan_row_is_matched_on_its_intent_and_plan_id_together() -> None:
    branch = f"{ROOT}/{PLAN}/_"
    assert is_row_of_plan({"plan_id": PLAN, "intent_branch": f"{ROOT}/_"}, branch)
    assert is_row_of_plan({"plan_id": PLAN, "intent_branch": ROOT}, f"{ROOT}/{PLAN}/{EXEC}/_")
    assert not is_row_of_plan({"plan_id": PLAN, "intent_branch": "I-1794567515-other/_"}, branch)
    assert not is_row_of_plan({"plan_id": "P-1-other", "intent_branch": f"{ROOT}/_"}, branch)
    assert not is_row_of_plan({"plan_id": PLAN}, branch)


def test_an_execution_row_is_matched_on_its_full_path_when_the_branch_is_known() -> None:
    from sandbox_executor.flow.git_refs import _latest_execution_summary
    from sandbox_executor.plan_paths import is_row_of_execution

    mine = {"entry_type": "summary", "execution_id": EXEC, "plan_branch": f"{ROOT}/{PLAN}/_", "status": "success"}
    other = {**mine, "plan_branch": f"I-1794567515-other/{PLAN}/_", "status": "failure", "ledger_revision": 2}
    branch = f"refs/remotes/origin/{ROOT}/{PLAN}/{EXEC}/_"
    assert is_row_of_execution(mine, EXEC, branch)
    assert not is_row_of_execution(other, EXEC, branch)
    assert is_row_of_execution(other, EXEC)
    assert is_row_of_execution({"execution_id": EXEC, "plan_branch": "85"}, EXEC, branch)
    assert _latest_execution_summary([mine, other], EXEC, branch) == mine


@pytest.mark.parametrize(
    ("branch", "expected"),
    [
        (f"{ROOT}/_", f"plans/{ROOT}/"),
        (ROOT, f"plans/{ROOT}/"),
        (f"{ROOT}/{PLAN}/_", f"plans/{ROOT}/"),
        (f"{ROOT}/{PLAN}/{EXEC}/_", f"plans/{ROOT}/"),
        (f"origin/{ROOT}/{PLAN}/{EXEC}/_", f"plans/{ROOT}/"),
        (f"refs/heads/{ROOT}/{PLAN}/{EXEC}/_", f"plans/{ROOT}/"),
        (f"refs/remotes/origin/{ROOT}/{EXEC}/_", f"plans/{ROOT}/"),
        (f"{CHILD}/{PLAN}/_", f"plans/{CHILD}/"),
        (f"{CHILD_UNDER_PLAN}/{PLAN}/_", f"plans/{CHILD_UNDER_PLAN}/"),
        (f"{CHILD_UNDER_PLAN}/_", f"plans/{CHILD_UNDER_PLAN}/"),
        (f"{ROOT}/{NESTED_PARENT_PLAN}/{PLAN}/_", f"plans/{ROOT}/{NESTED_PARENT_PLAN}/"),
        (f"{PARENT_EXECUTION}/{PLAN}/{EXEC}/_", f"plans/{PARENT_EXECUTION}/"),
        (f"{ROOT}/{EXEC}/{NESTED_PARENT_PLAN}--1-parser/_", f"plans/{ROOT}/{EXEC}/{NESTED_PARENT_PLAN}--1-parser/"),
    ],
)
def test_active_intent_plan_prefix_resolves_intent_and_nested_branches(branch: str, expected: str) -> None:
    assert active_intent_plan_prefix(branch) == expected


@pytest.mark.parametrize(
    "branch",
    ["", "   ", "main", "HEAD", "feature-x", "P-1-only", "E-1-only", f"{ROOT}/../I-other/{PLAN}/_"],
)
def test_active_intent_plan_prefix_returns_empty_for_non_intent_or_unsafe_branches(branch: str) -> None:
    assert active_intent_plan_prefix(branch) == ""


def test_disallowed_historical_plan_paths_allows_only_active_intent_and_non_plan_files() -> None:
    branch = f"{ROOT}/{PLAN}/{EXEC}/_"
    paths = [
        "README.md",
        "apps/sandbox-executor/src/sandbox_executor/plan_paths.py",
        f"plans/{ROOT}/{PLAN}.md",
        f"./plans/{ROOT}/{PLAN}_calibration.md",
        f"plans\\{ROOT}\\notes.md",
        "plans/I-other/P-old.md",
        "plans/P-legacy.md",
        "plans/legacy/P-old.md",
        f"plans/{ROOT}/../I-other/P-1.md",
        "plans/I-other/P-old.md",
        "plans",
    ]
    assert disallowed_historical_plan_paths(paths, branch) == [
        "plans/I-other/P-old.md",
        "plans/P-legacy.md",
        "plans/legacy/P-old.md",
        f"plans/{ROOT}/../I-other/P-1.md",
        "plans",
    ]


def test_disallowed_historical_plan_paths_fails_closed_on_non_intent_branch() -> None:
    paths = ["README.md", f"plans/{ROOT}/{PLAN}.md", "plans/legacy/P-old.md"]
    assert disallowed_historical_plan_paths(paths, "feature-x") == [
        f"plans/{ROOT}/{PLAN}.md",
        "plans/legacy/P-old.md",
    ]
    assert disallowed_historical_plan_paths(paths, "") == [
        f"plans/{ROOT}/{PLAN}.md",
        "plans/legacy/P-old.md",
    ]


def test_historical_plan_refusal_formats_allowed_prefix_and_unresolved_branch() -> None:
    branch = f"{ROOT}/{PLAN}/{EXEC}/_"
    assert historical_plan_refusal([f"plans/{ROOT}/{PLAN}.md", "docs/readme.md"], branch) is None

    out_of_scope = historical_plan_refusal(["plans/I-other/P-1.md"], branch)
    assert out_of_scope is not None
    assert out_of_scope.startswith(f"{HISTORICAL_PLANS_VIOLATION}: ")
    assert f"plans/{ROOT}/" in out_of_scope
    assert "plans/I-other/P-1.md" in out_of_scope

    unresolved = historical_plan_refusal([f"plans/{ROOT}/{PLAN}.md"], "feature-x")
    assert unresolved is not None
    assert unresolved.startswith(f"{HISTORICAL_PLANS_VIOLATION}: ")
    assert "feature-x" in unresolved
    assert f"plans/{ROOT}/{PLAN}.md" in unresolved
