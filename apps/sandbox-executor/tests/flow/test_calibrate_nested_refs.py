from __future__ import annotations

import copy
import json
import logging
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import sandbox_executor.calibration.actual_evidence as actual_evidence
import sandbox_executor.calibration.refs as calibration_refs
import sandbox_executor.calibration_diff as calibration_diff
import sandbox_executor.flow.stages.calibrate as calibrate_stage
import sandbox_executor.git_revisions as git_revisions
from sandbox_executor.calibration import PredictedMetrics, generate_calibration, parse_actual_metrics
from sandbox_executor.flow import FlowContext, StageStatus, run_calibrate_stage
from sandbox_executor.ref_names import calibration_branch

from tests.calibrate_scenarios import own_copy, run_guarded_template
from tests.repo_templates import shared_template

ROOT_INTENT = "I-1794000000-root/_"
CHILD_INTENT = "I-1794000000-root--1-child/_"
PLAN_ID = "P-1794000001-ab12cd34-a-m"
EXEC_ID = "E-1794000002-ef56ab78-a-m"
PLAN = f"I-1794000000-root--1-child/{PLAN_ID}/_"
EXEC = f"I-1794000000-root--1-child/{PLAN_ID}/{EXEC_ID}/_"


def git(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return res.stdout.strip()


def commit_file(repo: Path, rel: str, text: str) -> str:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    git(repo, "add", rel)
    git(repo, "commit", "-qm", f"add {rel}")
    return git(repo, "rev-parse", "HEAD")


def _summary_row() -> str:
    row = {"entry_type": "summary", "execution_id": EXEC_ID, "plan_branch": PLAN, "exit_code": 0, "duration": 12.0}
    return json.dumps(row) + "\n"


def _plan_markdown() -> str:
    return (
        f"# Plan\n\n- **Plan ID:** {PLAN_ID}\n\n## Overall Plan Metrics\n\n| metric | value |\n| --- | --- |\n"
        "| p_success_pred | 0.8 |\n| entropy_pred | 2.0 |\n| impact_pred | 40.0 |\n| cost_pred | 5.0 |\n"
        "| learning_value_pred | 2.0 |\n"
    )


# why: an unresolvable plan ref must never reach `git diff` as a bare name, or git exits 128 "ambiguous argument"
def make_nested_layout(tmp_path: Path) -> SimpleNamespace:
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    host = tmp_path / "host"
    git(tmp_path, "clone", "-q", str(origin), str(host))
    git(host, "checkout", "-qb", "main")
    commit_file(host, "holon-knowledge/ledger/executions.jsonl", "")
    for branch, rel in (
        (ROOT_INTENT, "intents/root.md"),
        (CHILD_INTENT, "intents/child.md"),
        (PLAN, f"plans/{PLAN_ID}.md"),
    ):
        git(host, "checkout", "-qb", branch)
        commit_file(host, rel, _plan_markdown() if rel.startswith("plans/") else "intent\n")
    git(host, "checkout", "-qb", EXEC)
    commit_file(host, "holon-knowledge/ledger/executions.jsonl", _summary_row())
    commit_file(host, "src/child.py", "print('child')\nprint('nested')\n")
    git(host, "push", "-q", "origin", "main", ROOT_INTENT, CHILD_INTENT, PLAN, EXEC)
    git(host, "checkout", "-q", "main")
    return SimpleNamespace(origin=origin, host=host)


def drop_plan_ref(layout: SimpleNamespace, case: str) -> None:
    if case == "local":
        return
    git(layout.host, "branch", "-D", PLAN)
    git(layout.host, "update-ref", "-d", f"refs/remotes/origin/{PLAN}")
    if case == "absent":
        git(layout.host, "push", "-q", "origin", "--delete", PLAN)


@pytest.fixture(scope="session")
def nested_layout_template(tmp_path_factory: pytest.TempPathFactory, hermetic_git_config: str) -> SimpleNamespace:
    root, built = shared_template(tmp_path_factory, "calibrate-nested-layout", make_nested_layout)
    return SimpleNamespace(root=root, repos=built)


@pytest.fixture(scope="session")
def nested_layout_absent_template(
    nested_layout_template: SimpleNamespace, tmp_path_factory: pytest.TempPathFactory, hermetic_git_config: str
) -> SimpleNamespace:
    def build(root: Path) -> SimpleNamespace:
        own = own_copy(nested_layout_template, root)
        drop_plan_ref(own, "absent")
        return own

    root, built = shared_template(tmp_path_factory, "calibrate-nested-absent-layout", build)
    return SimpleNamespace(root=root, repos=built)


@pytest.fixture
def layout(nested_layout_template: SimpleNamespace, tmp_path: Path) -> SimpleNamespace:
    return own_copy(nested_layout_template, tmp_path)


@pytest.fixture
def layout_absent(nested_layout_absent_template: SimpleNamespace, tmp_path: Path) -> SimpleNamespace:
    return own_copy(nested_layout_absent_template, tmp_path / "absent")


@pytest.fixture
def absent_report(
    nested_layout_absent_template: SimpleNamespace,
    tmp_path_factory: pytest.TempPathFactory,
    gh_write_guard: list[str],
    network_guard_fixture: list[str],
) -> SimpleNamespace:
    def build(root: Path) -> SimpleNamespace:
        own = own_copy(nested_layout_absent_template, root)
        warnings: list[str] = []

        class Collector(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                warnings.append(record.getMessage())

        logger = logging.getLogger()
        handler = Collector(logging.WARNING)
        logger.addHandler(handler)
        try:
            report = generate_calibration(EXEC, target_worktree=str(own.host))
        finally:
            logger.removeHandler(handler)
        return SimpleNamespace(report=report, warnings=warnings)

    _, built = run_guarded_template(
        tmp_path_factory, "calibrate-nested-absent-report", build, (gh_write_guard, network_guard_fixture)
    )
    return SimpleNamespace(report=copy.deepcopy(built.report), warnings=list(built.warnings))


@pytest.mark.parametrize(
    ("case", "diff_base"),
    [("local", "plan"), ("remote_only", "plan"), ("absent", "merge_base_fallback")],
)
def test_generate_calibration_on_nested_layout(
    layout: SimpleNamespace, absent_report: SimpleNamespace, case: str, diff_base: str
) -> None:
    if case == "absent":
        report = absent_report.report
    else:
        drop_plan_ref(layout, case)
        report = generate_calibration(EXEC, target_worktree=str(layout.host))
    assert report.plan_id == PLAN_ID
    assert report.execution_id == EXEC_ID
    assert report.actual.files_changed == 1
    assert report.actual.insertions == 2
    assert ("merge_base_fallback" in report.markdown_content) is (diff_base == "merge_base_fallback")
    if diff_base == "plan":
        assert report.base_sha == git(layout.host, "rev-parse", f"origin/{PLAN}")


def test_absent_plan_ref_degrades_with_a_warning(absent_report: SimpleNamespace) -> None:
    assert absent_report.report.base_sha is None
    assert any(PLAN in msg and CHILD_INTENT in msg for msg in absent_report.warnings)


def test_absent_plan_ref_keeps_plan_branch_ledger_match_and_skips_a_ledger_only_tip(
    layout_absent: SimpleNamespace,
) -> None:
    git(layout_absent.host, "checkout", "-q", EXEC)
    row = {"entry_type": "summary", "execution_id": "E-1794000009-other-a-m", "plan_branch": PLAN, "exit_code": 0}
    commit_file(
        layout_absent.host, "holon-knowledge/ledger/executions.jsonl", json.dumps({**row, "duration": 34.0}) + "\n"
    )
    git(layout_absent.host, "push", "-q", "origin", EXEC)
    git(layout_absent.host, "checkout", "-q", "main")
    report = generate_calibration(EXEC, target_worktree=str(layout_absent.host))
    assert report.actual.duration_seconds == 34.0
    assert (report.actual.files_changed, report.actual.insertions) == (1, 2)
    assert "merge_base_fallback" in report.markdown_content


@pytest.mark.parametrize(
    ("plan_ref", "missing", "diff_base", "diff_range"),
    [
        ("I-1-a/P-2-b/_", "gone", "plan", f"refs/heads/I-1-a/P-2-b/_...refs/heads/{EXEC}"),
        ("I-9-gone/P-9-gone/_", "gone", "merge_base_fallback", f"refs/heads/main...refs/heads/{EXEC}"),
        ("I-9-gone/P-9-gone/_", "gone|main", "first_parent_fallback", f"refs/heads/{EXEC}~1..refs/heads/{EXEC}"),
    ],
)
def test_parse_actual_metrics_diff_argv_ends_with_a_separator(
    plan_ref: str,
    missing: str,
    diff_base: str,
    diff_range: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def fake_git(args, **_kwargs):
        calls.append(list(args))
        if args[:2] == ["rev-parse", "--verify"]:
            verifies = not any(word in args[-1] for word in missing.split("|"))
            return SimpleNamespace(returncode=0 if verifies else 1, stdout=f"{'c' * 40}\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="1\n" if args[0] in ("rev-list", "merge-base") else "", stderr="")

    monkeypatch.setattr(calibration_refs, "run_git", fake_git)
    monkeypatch.setattr(calibration_diff, "run_git", fake_git)
    monkeypatch.setattr(git_revisions, "run_git", fake_git)
    monkeypatch.setattr(actual_evidence, "read_git_file", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(os.path, "exists", lambda _path: False)
    _actual, meta = parse_actual_metrics(EXEC_ID, plan_ref, PredictedMetrics(), execution_branch=EXEC)
    diff = next(c for c in calls if c[0] == "diff")
    assert diff[2:] == [diff_range, "--"]
    assert meta["diff_base"] == diff_base
    if diff_base == "plan":
        assert ["rev-list", "--count", "--merges", f"refs/heads/{plan_ref}..refs/heads/{EXEC}", "--"] in calls
    else:
        assert not [c for c in calls if c[0] == "merge-base" and "--is-ancestor" not in c]


@pytest.mark.parametrize("case", ["local", "absent"])
def test_stage_5_commits_the_report_on_a_nested_layout(
    layout: SimpleNamespace,
    case: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drop_plan_ref(layout, case)
    git(layout.host, "checkout", "-qb", "operator-work", "main")
    ctx = FlowContext(target_worktree=str(layout.host), execution_branch=EXEC, agent="a", model="m", skip_push=True)
    monkeypatch.setattr(calibrate_stage, "sync_before_calibration", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(calibrate_stage, "check_final_head_ci", lambda *_args, **_kwargs: {"state": "success"})
    result = run_calibrate_stage(ctx)
    assert result.status == StageStatus.SUCCESS, result.error
    calibrated = result.payload["calibrated_branch"]
    assert calibrated == calibration_branch(EXEC)
    assert calibrated.endswith("/calibrated")
    report_rel = f"plans/I-1794000000-root--1-child/{PLAN_ID}_calibration.md"
    subjects = git(layout.host, "log", "--format=%s", f"refs/heads/{EXEC}").splitlines()
    assert f"chore(calibration): add calibration report for {PLAN_ID}" in subjects
    report = git(layout.host, "show", f"refs/heads/{EXEC}:{report_rel}")
    assert "Fallback calibration generated" not in report
    assert git(layout.host, "rev-parse", f"refs/heads/{EXEC}") == git(
        layout.host, "rev-parse", f"refs/heads/{calibrated}"
    )
    assert git(layout.host, "symbolic-ref", "--short", "HEAD") == "operator-work"
