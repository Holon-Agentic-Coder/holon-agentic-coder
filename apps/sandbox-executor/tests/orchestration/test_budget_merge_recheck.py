from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor import cli
from sandbox_executor.module_budget_guard import MODULE_BUDGET_CONFIG
from sandbox_executor.orchestration.budget_merge_recheck import (
    BudgetViolation,
    RecheckError,
    changed_hygiene_paths,
    evaluate_merged_budget,
    recheck_open_prs,
)
from tests.flow.helpers import _git
from tests.ledger_conflict_repos import FLOW_BRANCH, build_flow_repos, commit_on

from scripts import check_module_budgets

FEATURE = "apps/demo/src/demo/feature.py"
LEGACY = "apps/demo/src/demo/legacy.py"
SCRIPT = "scripts/tool.py"
BASE = "origin/main"
OLD_BASE = "old-base"
LINE = "value = 1\n"


def _budgets(limit: int, overrides: dict[str, int] | None = None, exclude: tuple[str, ...] = ()) -> str:
    entries = [{"path": path, "reason": "generated"} for path in exclude]
    return json.dumps({"default_max_lines": limit, "exclude": entries, "overrides": overrides or {}}, indent=2) + "\n"


@pytest.fixture
def work(tmp_path: Path) -> Path:
    base_files = {
        MODULE_BUDGET_CONFIG: _budgets(10),
        FEATURE: LINE * 2,
        LEGACY: LINE * 3,
        SCRIPT: LINE * 3,
        "README.md": "base\n",
    }
    _, repository = build_flow_repos(tmp_path, base_files)
    _git(repository, "tag", OLD_BASE, BASE)
    return repository


def _ci_budget_check_on_merge(work: Path) -> int:
    _git(work, "checkout", "-q", "-B", "merged", BASE)
    _git(work, "merge", "-q", "--no-edit", FLOW_BRANCH)
    exit_code = check_module_budgets.main(
        ["--root", str(work), "--config", str(work / MODULE_BUDGET_CONFIG), "--base", "none"]
    )
    _git(work, "checkout", "-q", FLOW_BRANCH)
    return exit_code


def test_pr_clean_on_its_old_base_is_stale_once_main_tightens_the_budget(work: Path) -> None:
    head = commit_on(work, FLOW_BRANCH, {FEATURE: LINE * 8}, "grow feature")
    commit_on(work, "main", {MODULE_BUDGET_CONFIG: _budgets(5)}, "tighten budget")

    before = evaluate_merged_budget(str(work), OLD_BASE, head, pr_number=7)
    after = evaluate_merged_budget(str(work), BASE, head, pr_number=7)

    assert (before.status, before.violations, before.rerun_from) == ("clean", (), None)
    assert (after.pr_number, after.head_sha, after.status) == (7, head, "stale_budget")
    assert after.violations == (BudgetViolation(FEATURE, 8, 5),)
    assert after.rerun_from == "review"


def test_the_recheck_agrees_with_the_ci_budget_check_on_the_merged_result(work: Path) -> None:
    commit_on(work, FLOW_BRANCH, {FEATURE: LINE * 8}, "grow feature")
    commit_on(work, "main", {MODULE_BUDGET_CONFIG: _budgets(5)}, "tighten budget")
    assert evaluate_merged_budget(str(work), BASE, FLOW_BRANCH).status == "stale_budget"
    assert _ci_budget_check_on_merge(work) == 1

    commit_on(work, FLOW_BRANCH, {FEATURE: LINE * 5}, "shorten feature")
    assert evaluate_merged_budget(str(work), BASE, FLOW_BRANCH).status == "clean"
    assert _ci_budget_check_on_merge(work) == 0


def test_a_module_at_its_limit_is_clean_and_an_override_is_honoured(work: Path) -> None:
    head = commit_on(work, FLOW_BRANCH, {FEATURE: LINE * 5, LEGACY: LINE * 9}, "grow modules")
    commit_on(work, "main", {MODULE_BUDGET_CONFIG: _budgets(5, {LEGACY: 9})}, "tighten budget")
    assert evaluate_merged_budget(str(work), BASE, head).status == "clean"

    commit_on(work, "main", {MODULE_BUDGET_CONFIG: _budgets(5, {LEGACY: 8})}, "lower override")
    assert evaluate_merged_budget(str(work), BASE, head).violations == (BudgetViolation(LEGACY, 9, 8),)


def test_violations_cover_both_source_roots_in_path_order(work: Path) -> None:
    head = commit_on(work, FLOW_BRANCH, {SCRIPT: LINE * 7, FEATURE: LINE * 6}, "grow modules")
    commit_on(work, "main", {MODULE_BUDGET_CONFIG: _budgets(5)}, "tighten budget")
    violations = evaluate_merged_budget(str(work), BASE, head).violations
    assert violations == (BudgetViolation(FEATURE, 6, 5), BudgetViolation(SCRIPT, 7, 5))


def test_a_textual_conflict_is_reported_without_violations(work: Path) -> None:
    flow_files = {"README.md": "flow\n", FEATURE: LINE * 8, LEGACY: LINE * 3 + "flow = 1\n"}
    main_files = {"README.md": "main\n", MODULE_BUDGET_CONFIG: _budgets(5), LEGACY: "main = 1\n" + LINE * 3}
    head = commit_on(work, FLOW_BRANCH, flow_files, "edit readme")
    commit_on(work, "main", main_files, "edit readme on main")
    result = evaluate_merged_budget(str(work), BASE, head)
    assert (result.status, result.head_sha, result.violations, result.rerun_from) == ("conflict", head, (), None)
    assert "README.md" in result.detail
    assert LEGACY not in result.detail


@pytest.mark.parametrize("bad_ref", ["no-such-ref", "--output=leak.txt", "^origin/main", "", " "])
def test_an_unresolvable_ref_is_an_error_rather_than_a_conflict(work: Path, bad_ref: str) -> None:
    bad_head = evaluate_merged_budget(str(work), BASE, bad_ref)
    bad_base = evaluate_merged_budget(str(work), bad_ref, FLOW_BRANCH)
    assert (bad_head.status, bad_head.head_sha) == ("error", None)
    assert (bad_base.status, bad_base.head_sha) == ("error", _git(work, "rev-parse", FLOW_BRANCH))
    assert f"'{bad_ref}'" in bad_head.detail and f"'{bad_ref}'" in bad_base.detail


def test_a_missing_worktree_is_an_error(tmp_path: Path) -> None:
    assert evaluate_merged_budget(str(tmp_path / "absent"), BASE, "HEAD").status == "error"


def test_a_configuration_missing_from_the_merged_tree_is_an_error(work: Path) -> None:
    head = commit_on(work, FLOW_BRANCH, {FEATURE: LINE * 4}, "edit feature")
    result = evaluate_merged_budget(str(work), BASE, head, config_path="absent.json")
    assert result.status == "error"
    assert "absent.json" in result.detail


@pytest.mark.parametrize(
    "malformed",
    [
        "{",
        "[]",
        '{"default_max_lines": 5}',
        '{"default_max_lines": 5, "exclude": [], "overrides": {}, "extra": 1}',
        '{"default_max_lines": true, "exclude": [], "overrides": {}}',
        '{"default_max_lines": 0, "exclude": [], "overrides": {}}',
        '{"default_max_lines": 5, "exclude": {}, "overrides": {}}',
        '{"default_max_lines": 5, "exclude": [], "overrides": []}',
        '{"default_max_lines": 5, "exclude": [], "overrides": {"scripts/tool.py": "9"}}',
        '{"default_max_lines": 5, "exclude": ["scripts/"], "overrides": {}}',
        '{"default_max_lines": 5, "exclude": [{"path": "scripts/", "reason": " "}], "overrides": {}}',
        '{"default_max_lines": 5, "exclude": [{"path": "../scripts/", "reason": "x"}], "overrides": {}}',
    ],
)
def test_a_malformed_configuration_is_an_error_as_it_is_in_ci(work: Path, malformed: str) -> None:
    commit_on(work, "main", {MODULE_BUDGET_CONFIG: malformed}, "break configuration")
    result = evaluate_merged_budget(str(work), BASE, FLOW_BRANCH)
    assert result.status == "error"
    assert "malformed" in result.detail
    with pytest.raises(check_module_budgets.ConfigError):
        check_module_budgets.parse_config(malformed)


def test_excluded_modules_and_files_outside_the_source_roots_are_ignored(work: Path) -> None:
    oversized = LINE * 9
    generated = "apps/demo/src/demo/generated/schema.py"
    outside = ("apps/demo/tests/test_demo.py", "tools/build.py", "apps/demo/src/demo/data.txt", "myscripts/x.py")
    grown = {FEATURE: oversized, generated: oversized, **dict.fromkeys(outside, oversized)}
    head = commit_on(work, FLOW_BRANCH, grown, "grow ignored files")
    exclude = (FEATURE, "apps/demo/src/demo/generated/")
    commit_on(work, "main", {MODULE_BUDGET_CONFIG: _budgets(5, exclude=exclude)}, "tighten budget")
    assert evaluate_merged_budget(str(work), BASE, head).status == "clean"

    commit_on(work, "main", {MODULE_BUDGET_CONFIG: _budgets(5)}, "drop exclusions")
    violations = evaluate_merged_budget(str(work), BASE, head).violations
    assert [violation.path for violation in violations] == [FEATURE, generated]


def test_an_unreadable_module_is_skipped_and_named(work: Path) -> None:
    (work / LEGACY).write_bytes(b"name = '\xff\xfe'\n" * 9)
    _git(work, "commit", "-q", "-a", "-m", "latin module")
    commit_on(work, "main", {MODULE_BUDGET_CONFIG: _budgets(5)}, "tighten budget")
    result = evaluate_merged_budget(str(work), BASE, FLOW_BRANCH)
    assert result.status == "clean"
    assert LEGACY in result.detail


def test_changed_hygiene_paths_reports_the_budget_file_and_ignores_other_edits(work: Path) -> None:
    commit_on(work, "main", {"README.md": "unrelated\n"}, "edit readme")
    assert changed_hygiene_paths(str(work), OLD_BASE, BASE) == ()
    commit_on(work, "main", {MODULE_BUDGET_CONFIG: _budgets(5)}, "tighten budget")
    assert changed_hygiene_paths(str(work), OLD_BASE, BASE) == (MODULE_BUDGET_CONFIG,)
    assert changed_hygiene_paths(str(work), OLD_BASE, BASE, ("README.md",)) == ("README.md",)


@pytest.mark.parametrize("unknown", ["no-such-ref", "--output=leak.txt"])
def test_changed_hygiene_paths_refuses_an_unknown_base(work: Path, unknown: str) -> None:
    with pytest.raises(RecheckError, match=unknown):
        changed_hygiene_paths(str(work), unknown, BASE)
    with pytest.raises(RecheckError, match=unknown):
        changed_hygiene_paths(str(work), BASE, unknown)
    assert not (work / "leak.txt").exists()


def test_changed_hygiene_paths_refuses_a_missing_worktree(tmp_path: Path) -> None:
    with pytest.raises(RecheckError):
        changed_hygiene_paths(str(tmp_path / "absent"), BASE, BASE)


def test_one_failing_pr_does_not_stop_the_others(work: Path) -> None:
    head = commit_on(work, FLOW_BRANCH, {FEATURE: LINE * 8}, "grow feature")
    commit_on(work, "main", {MODULE_BUDGET_CONFIG: _budgets(5)}, "tighten budget")
    report = recheck_open_prs(str(work), BASE, [(1, "no-such-ref"), (2, head), (3, OLD_BASE)], OLD_BASE)
    assert [(result.pr_number, result.status) for result in report.results] == [
        (1, "error"),
        (2, "stale_budget"),
        (3, "clean"),
    ]
    assert report.changed_paths == (MODULE_BUDGET_CONFIG,)
    assert not report.passed
    assert "3 (1 clean, 1 stale_budget, 0 conflict, 1 error)" in report.summary


@pytest.mark.parametrize("config_path", ["custom.json", "./custom.json"])
def test_a_change_to_a_custom_configuration_triggers_the_recheck(work: Path, config_path: str) -> None:
    commit_on(work, "main", {"custom.json": _budgets(1)}, "add custom budget")
    report = recheck_open_prs(str(work), BASE, [(1, FLOW_BRANCH)], OLD_BASE, config_path)
    assert report.changed_paths == ("custom.json",)
    assert report.results[0].status == "stale_budget"


def _repository_state(work: Path) -> tuple[str, ...]:
    return (
        _git(work, "symbolic-ref", "HEAD"),
        _git(work, "rev-parse", "HEAD"),
        _git(work, "for-each-ref"),
        _git(work, "status", "--porcelain"),
    )


def test_a_recheck_leaves_branch_refs_index_and_worktree_unchanged(work: Path) -> None:
    commit_on(work, FLOW_BRANCH, {FEATURE: LINE * 8}, "grow feature")
    commit_on(work, "main", {MODULE_BUDGET_CONFIG: _budgets(5)}, "tighten budget")
    (work / "untracked.txt").write_text("local\n", encoding="utf-8")
    (work / SCRIPT).write_text("edited = 1\n", encoding="utf-8")
    before = _repository_state(work)
    recheck_open_prs(str(work), BASE, [(1, FLOW_BRANCH)], OLD_BASE)
    assert _repository_state(work) == before


def _run_command(work: Path, *options: str) -> int:
    args = cli.build_parser().parse_args(["recheck-budget-prs", "--target-worktree", str(work), *options])
    return args._run(args)


def test_command_exits_zero_for_a_clean_pr(work: Path, capsys: pytest.CaptureFixture[str]) -> None:
    head = commit_on(work, FLOW_BRANCH, {FEATURE: LINE * 4}, "edit feature")
    commit_on(work, "main", {MODULE_BUDGET_CONFIG: _budgets(5)}, "tighten budget")
    assert _run_command(work, "--pr", f"12:{head}") == 0
    assert "1 clean" in capsys.readouterr().out


def test_command_exits_zero_when_no_hygiene_configuration_changed(
    work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    head = commit_on(work, FLOW_BRANCH, {FEATURE: LINE * 12}, "exceed the old budget")
    commit_on(work, "main", {"README.md": "unrelated\n"}, "edit readme")
    assert _run_command(work, "--pr", f"12:{head}") == 1
    capsys.readouterr()
    assert _run_command(work, "--old-base", OLD_BASE, "--pr", f"12:{head}") == 0
    assert "no hygiene configuration changed" in capsys.readouterr().out


def test_command_names_the_stale_module_and_the_stage_to_rerun(work: Path, capsys: pytest.CaptureFixture[str]) -> None:
    head = commit_on(work, FLOW_BRANCH, {FEATURE: LINE * 8}, "grow feature")
    commit_on(work, "main", {MODULE_BUDGET_CONFIG: _budgets(5)}, "tighten budget")
    assert _run_command(work, "--old-base", OLD_BASE, "--pr", f"12:{head}") == 1
    assert f"PR #12: {FEATURE} has 8 lines, limit 5; rerun_from=review" in capsys.readouterr().out


def test_command_exits_one_for_a_conflict(work: Path, capsys: pytest.CaptureFixture[str]) -> None:
    head = commit_on(work, FLOW_BRANCH, {"README.md": "flow\n"}, "edit readme")
    commit_on(work, "main", {"README.md": "main\n"}, "edit readme on main")
    assert _run_command(work, "--pr", f"12:{head}") == 1
    assert "PR #12: conflict: " in capsys.readouterr().out


def test_command_exits_one_for_an_unknown_old_base(work: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _run_command(work, "--old-base", "no-such-ref") == 1
    assert "no-such-ref" in capsys.readouterr().err


def test_command_json_reports_clean_stale_and_uncomparable_runs(work: Path, capsys: pytest.CaptureFixture[str]) -> None:
    head = commit_on(work, FLOW_BRANCH, {FEATURE: LINE * 8}, "grow feature")
    commit_on(work, "main", {MODULE_BUDGET_CONFIG: _budgets(5)}, "tighten budget")

    assert _run_command(work, "--json", "--base-ref", OLD_BASE, "--pr", f"12:{head}") == 0
    clean = json.loads(capsys.readouterr().out)
    assert (clean["passed"], clean["changed_paths"], clean["results"][0]["status"]) == (True, [], "clean")

    assert _run_command(work, "--json", "--old-base", OLD_BASE, "--pr", f"12:{head}") == 1
    stale = json.loads(capsys.readouterr().out)
    assert (stale["passed"], stale["changed_paths"]) == (False, [MODULE_BUDGET_CONFIG])
    assert stale["results"] == [
        {
            "pr_number": 12,
            "head_sha": head,
            "status": "stale_budget",
            "violations": [{"path": FEATURE, "lines": 8, "limit": 5}],
            "rerun_from": "review",
            "detail": "",
        }
    ]

    assert _run_command(work, "--json", "--old-base", "no-such-ref") == 1
    assert "no-such-ref" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize("malformed", ["12", "12:", "12: ", ":HEAD", "0:HEAD", "x:HEAD"])
def test_command_refuses_a_malformed_pr_value(malformed: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as refusal:
        cli.build_parser().parse_args(["recheck-budget-prs", "--pr", malformed])
    assert refusal.value.code == 2
    assert "--pr" in capsys.readouterr().err
