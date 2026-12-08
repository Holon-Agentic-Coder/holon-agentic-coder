from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.calibration import (
    CalibrationCommitError,
    CalibrationFormatError,
    format_calibration_report,
    record_calibration_action,
    run_calibrate,
)
from sandbox_executor.calibration_format import CI_MATCHING_PRETTIER, LINT_DOCS_PRETTIER, PRETTIER_PASSES
from sandbox_executor.cli import main as cli_main
from sandbox_executor.ledger import merged_jsonl_text, read_merged_rows_at_ref, read_merged_text
from sandbox_executor.plan_artifact_format import FenceFormatOutcome, FenceFormatStatus

from tests.calibrate_scenarios import (
    approved_at_execution_head,
    build_calibration_commit_repo,
    own_path_copy,
    run_guarded_template,
)
from tests.repo_templates import shared_template
from tests.test_plan_artifact_format import (
    OVERLONG_STATEMENT,
    RUFF_PYPROJECT,
    passes_ruff_format_check,
    python_fence,
)

_REAL_EXECUTIONS_LEDGER = Path(__file__).resolve().parents[3] / "holon-knowledge" / "ledger" / "executions.jsonl"
_EXEC_BRANCH = "I-1-cal/P-2/E-3/_"
_GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "Calibration Test",
    "GIT_AUTHOR_EMAIL": "calibration-test@example.invalid",
    "GIT_COMMITTER_NAME": "Calibration Test",
    "GIT_COMMITTER_EMAIL": "calibration-test@example.invalid",
}


def _noop(*_args: object, **_kwargs: object) -> None:
    return None


def _noop_report_format(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sandbox_executor.calibration.run.format_calibration_report", _noop)


def _raise_ledger_denied(*_args: object, **_kwargs: object) -> None:
    raise PermissionError("ledger denied")


def _fingerprint(path: Path) -> tuple[int, str]:
    if not path.exists():
        return (-1, "")
    data = path.read_bytes()
    return (data.count(b"\n"), hashlib.sha256(data).hexdigest())


@pytest.fixture
def guard_real_ledger():
    before = _fingerprint(_REAL_EXECUTIONS_LEDGER)
    yield
    assert _fingerprint(_REAL_EXECUTIONS_LEDGER) == before, "Real executions.jsonl was modified"


@pytest.fixture(scope="session")
def calibration_commit_repo_template(tmp_path_factory: pytest.TempPathFactory, hermetic_git_config: str) -> Path:
    root, _ = shared_template(
        tmp_path_factory, "calibration-commit-repo", lambda r: build_calibration_commit_repo(r, _EXEC_BRANCH)
    )
    return root


@pytest.fixture
def calibration_repo(calibration_commit_repo_template: Path, tmp_path, monkeypatch, guard_real_ledger):
    for key, value in _GIT_IDENTITY.items():
        monkeypatch.setenv(key, value)
    repo = own_path_copy(calibration_commit_repo_template, tmp_path)

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout

    return repo, git


@pytest.fixture
def _template_guards(
    monkeypatch,
    gh_write_guard: list[str],
    network_guard_fixture: list[str],
) -> tuple[list[str], list[str]]:
    for key, value in _GIT_IDENTITY.items():
        monkeypatch.setenv(key, value)
    return (gh_write_guard, network_guard_fixture)


@pytest.fixture
def calibrated_committed_template(
    calibration_commit_repo_template: Path,
    tmp_path_factory: pytest.TempPathFactory,
    guard_real_ledger,
    _template_guards: tuple[list[str], list[str]],
) -> SimpleNamespace:
    def build(root: Path) -> SimpleNamespace:
        repo = own_path_copy(calibration_commit_repo_template, root)
        with pytest.MonkeyPatch.context() as mp:
            _noop_report_format(mp)
            report = run_calibrate(_EXEC_BRANCH, target_worktree=str(repo), skip_commit=False)
        return SimpleNamespace(report=report)

    root, built = run_guarded_template(tmp_path_factory, "calibration-commit-committed", build, _template_guards)
    return SimpleNamespace(root=root, report=built.report)


@pytest.fixture
def calibrated_committed(calibrated_committed_template: SimpleNamespace, tmp_path, monkeypatch, guard_real_ledger):
    for key, value in _GIT_IDENTITY.items():
        monkeypatch.setenv(key, value)
    repo = own_path_copy(calibrated_committed_template.root, tmp_path / "committed")

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout

    return repo, git, copy.deepcopy(calibrated_committed_template.report)


@pytest.fixture
def calibrated_skip_commit_template(
    calibration_commit_repo_template: Path,
    tmp_path_factory: pytest.TempPathFactory,
    guard_real_ledger,
    _template_guards: tuple[list[str], list[str]],
) -> SimpleNamespace:
    def build(root: Path) -> SimpleNamespace:
        repo = own_path_copy(calibration_commit_repo_template, root)
        ledger = repo / "holon-knowledge" / "ledger" / "executions.jsonl"
        before, merged_before = ledger.read_bytes(), _merged_ledger_text(repo)
        with pytest.MonkeyPatch.context() as mp:
            _noop_report_format(mp)
            report = run_calibrate(_EXEC_BRANCH, target_worktree=str(repo), skip_commit=True)
        return SimpleNamespace(report=report, before=before, merged_before=merged_before)

    root, built = run_guarded_template(tmp_path_factory, "calibration-commit-skip-commit", build, _template_guards)
    return SimpleNamespace(root=root, report=built.report, before=built.before, merged_before=built.merged_before)


@pytest.fixture
def calibrated_skip_commit(calibrated_skip_commit_template: SimpleNamespace, tmp_path, monkeypatch, guard_real_ledger):
    for key, value in _GIT_IDENTITY.items():
        monkeypatch.setenv(key, value)
    repo = own_path_copy(calibrated_skip_commit_template.root, tmp_path / "skip-commit")
    return SimpleNamespace(
        repo=repo,
        report=copy.deepcopy(calibrated_skip_commit_template.report),
        before=calibrated_skip_commit_template.before,
        merged_before=calibrated_skip_commit_template.merged_before,
    )


_FRAGMENT_REL = "holon-knowledge/ledger/pending/executions/I-1-cal.jsonl"


def _merged_ledger_text(repo: Path) -> str:
    return read_merged_text(str(repo / "holon-knowledge" / "ledger" / "executions.jsonl")) or ""


def _ref_ledger_text(repo: Path, ref: str) -> str:
    return merged_jsonl_text(read_merged_rows_at_ref(str(repo), ref, "executions.jsonl"))


def _cal_rows(ledger_text: str) -> list[dict]:
    rows = [json.loads(line) for line in ledger_text.splitlines() if line.strip()]
    return [r for r in rows if str(r.get("action_id", "")).startswith("ACT-CAL-")]


def test_run_calibrate_commit_failure_warning_redacts_credentials(calibration_repo, caplog, monkeypatch):
    repo, _ = calibration_repo
    caplog.set_level("WARNING", logger="sandbox_executor.calibration")
    sample_value = "ghp_" + "C" * 36

    def raise_cred_error(*_args, **_kwargs):
        raise RuntimeError(f"credential helper {sample_value}")

    _noop_report_format(monkeypatch)
    monkeypatch.setattr("sandbox_executor.calibration.run.calibration_commit_env", raise_cred_error)
    with pytest.raises(CalibrationCommitError) as excinfo:
        run_calibrate(_EXEC_BRANCH, target_worktree=str(repo), skip_commit=False)

    messages = [rec.getMessage() for rec in caplog.records]
    assert any("Git commit of calibration report" in m and "*******" in m for m in messages)
    assert all(sample_value not in m for m in messages)
    assert "*******" in str(excinfo.value)
    assert sample_value not in str(excinfo.value)


_HOOK_SECRET = "ghp_" + "H" * 36


def _install_rejecting_pre_commit_hook(repo: Path, git) -> None:
    hooks_dir = repo / ".git" / "test-hooks"
    hooks_dir.mkdir()
    hook = hooks_dir / "pre-commit"
    hook.write_text(f"#!/bin/sh\necho 'pre-commit rejected with {_HOOK_SECRET}' >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    git("config", "core.hooksPath", str(hooks_dir))


def test_run_calibrate_rejected_report_commit_raises_redacted_error(calibration_repo, capsys, monkeypatch):
    repo, git = calibration_repo
    _install_rejecting_pre_commit_hook(repo, git)
    _noop_report_format(monkeypatch)
    with pytest.raises(CalibrationCommitError) as excinfo:
        run_calibrate(_EXEC_BRANCH, target_worktree=str(repo), skip_commit=False)

    message = str(excinfo.value)
    assert "plans/I-1-cal/P-2_calibration.md" in message
    assert "pre-commit rejected" in message
    assert _HOOK_SECRET not in message
    assert "committed" not in capsys.readouterr().out
    head_has_report = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "-e", f"HEAD:{_REPORT_REL}"], capture_output=True
    )
    assert head_has_report.returncode != 0
    assert _cal_rows(_ref_ledger_text(repo, "HEAD")) == []
    assert git("log", "--format=%s", "-1").strip() == "feature"


def test_cli_calibrate_rejected_report_commit_exits_one_with_redacted_error(calibration_repo, capsys, monkeypatch):
    repo, git = calibration_repo
    _install_rejecting_pre_commit_hook(repo, git)
    test_args = ["holon", "calibrate", _EXEC_BRANCH, "--target-worktree", str(repo)]
    _noop_report_format(monkeypatch)
    monkeypatch.setattr(sys, "argv", test_args)
    with pytest.raises(SystemExit) as excinfo:
        cli_main()

    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert f"Error during calibration: Git commit of calibration report {_REPORT_REL} failed" in captured.err
    assert _HOOK_SECRET not in captured.err
    assert "committed" not in captured.out


def test_run_calibrate_appends_and_commits_act_cal(calibrated_committed):
    repo, git, report = calibrated_committed

    ledger_rel = "holon-knowledge/ledger/executions.jsonl"
    rows = _cal_rows(_merged_ledger_text(repo))
    assert len(rows) == 1
    row = rows[0]
    assert list(row.keys()) == [
        "action_id",
        "execution_id",
        "action",
        "category",
        "target",
        "outcome",
        "entry_type",
        "action_origin",
        "labels",
        "error_context",
        "plan_branch",
        "execution_branch",
        "evaluated_commit_sha",
        "predicted_metrics",
        "actual_metrics",
        "calibration_deltas",
        "calibration_report_path",
        "created_at",
        "touch_set_accuracy",
        "calibration_agent",
        "calibration_model",
        "plan_agent",
        "plan_model",
    ]
    assert (row["entry_type"], row["action_origin"]) == ("action", "calibration")
    assert row["outcome"] == "success"
    assert row["action"] == "Calibration report generated for plan P-2"
    assert row["execution_id"].startswith("CAL-P-2-")
    assert row["plan_branch"] == "I-1-cal/P-2/_"
    assert row["execution_branch"] == _EXEC_BRANCH
    assert row["target"] == report.calibrated_branch
    assert row["predicted_metrics"] == report.predicted.to_dict()
    assert row["actual_metrics"] == report.actual.to_dict()
    assert row["calibration_deltas"] == report.deltas.to_dict()
    assert row["calibration_report_path"] == "plans/I-1-cal/P-2_calibration.md"

    assert _cal_rows(_ref_ledger_text(repo, "HEAD")) == rows
    committed = sorted(git("show", "--name-only", "--pretty=format:", "HEAD").split())
    assert committed == [_FRAGMENT_REL, "plans/I-1-cal/P-2_calibration.md"]
    assert "untracked_scratch.txt" in git("status", "--porcelain")
    all_rows = read_merged_rows_at_ref(str(repo), "HEAD", "executions.jsonl")
    assert [r for r in all_rows if r.get("entry_type") == "summary"] == [
        json.loads((repo / ledger_rel).read_text(encoding="utf-8").splitlines()[0])
    ]


def test_run_calibrate_persists_measured_telemetry_in_act_cal_row(calibration_repo, monkeypatch):
    repo, git = calibration_repo
    ledger = repo / "holon-knowledge" / "ledger" / "executions.jsonl"
    summary = json.loads(ledger.read_text(encoding="utf-8").splitlines()[0])
    summary.pop("duration")
    summary.update(
        elapsed_seconds=314.2,
        usage={"input_tokens": 900, "output_tokens": 100},
        tool_call_count=12,
        tool_call_failure_count=2,
    )
    ledger.write_text(json.dumps(summary) + "\n", encoding="utf-8")
    git("commit", "-qam", "record stage 3 telemetry")

    _noop_report_format(monkeypatch)
    report = run_calibrate(_EXEC_BRANCH, target_worktree=str(repo), skip_commit=False)

    (row,) = _cal_rows(_merged_ledger_text(repo))
    keys = ("duration_seconds", "tokens", "tool_call_count", "tool_call_failures")
    telemetry = {key: row["actual_metrics"][key] for key in keys}
    assert telemetry == {"duration_seconds": 314.2, "tokens": 1000, "tool_call_count": 12, "tool_call_failures": 2}
    assert row["actual_metrics"] == report.actual.to_dict()


def test_run_calibrate_metrics_unaffected_by_act_cal_rows(calibrated_skip_commit, calibrated_committed, monkeypatch):
    first = calibrated_skip_commit.report
    repo, _, second = calibrated_committed
    _noop_report_format(monkeypatch)
    third = run_calibrate(_EXEC_BRANCH, target_worktree=str(repo), skip_commit=True)
    assert first.actual.to_dict() == second.actual.to_dict() == third.actual.to_dict()
    assert first.predicted.to_dict() == third.predicted.to_dict()


def test_run_calibrate_skip_commit_appends_nothing(calibrated_skip_commit):
    repo = calibrated_skip_commit.repo
    ledger = repo / "holon-knowledge" / "ledger" / "executions.jsonl"
    assert ledger.read_bytes() == calibrated_skip_commit.before
    assert _merged_ledger_text(repo) == calibrated_skip_commit.merged_before


def test_run_calibrate_ledger_failure_warns_and_still_commits_report(calibration_repo, caplog, monkeypatch):
    repo, git = calibration_repo
    caplog.set_level("WARNING")
    _noop_report_format(monkeypatch)
    monkeypatch.setattr("sandbox_executor.ledger.LedgerLock.__enter__", _raise_ledger_denied)
    run_calibrate(_EXEC_BRANCH, target_worktree=str(repo), skip_commit=False)

    ledger_path = os.path.join(str(repo), "holon-knowledge", "ledger", "executions.jsonl")
    warnings = [rec.getMessage() for rec in caplog.records if rec.levelname == "WARNING"]
    assert any("ACT-CAL" in msg and ledger_path in msg and "ledger denied" in msg for msg in warnings)
    committed = git("show", "--name-only", "--pretty=format:", "HEAD").split()
    assert committed == ["plans/I-1-cal/P-2_calibration.md"]


def test_run_calibrate_ledger_failure_reaches_operator_log_fn(calibration_repo, monkeypatch):
    repo, git = calibration_repo
    logs: list[str] = []
    _noop_report_format(monkeypatch)
    monkeypatch.setattr("sandbox_executor.ledger.LedgerLock.__enter__", _raise_ledger_denied)
    run_calibrate(_EXEC_BRANCH, target_worktree=str(repo), skip_commit=False, log_fn=logs.append)

    ledger_path = os.path.join(str(repo), "holon-knowledge", "ledger", "executions.jsonl")
    assert any("ACT-CAL" in msg and ledger_path in msg and "ledger denied" in msg for msg in logs)
    committed = git("show", "--name-only", "--pretty=format:", "HEAD").split()
    assert committed == ["plans/I-1-cal/P-2_calibration.md"]


def test_record_calibration_action_accepts_failure_dict(tmp_path, guard_real_ledger):
    logs: list[str] = []
    row = record_calibration_action(
        {"plan_id": "P-9", "calibrated_branch": "I-1/P-9/E-1/calibrated", "execution_branch": "I-1/P-9/E-1/_"},
        str(tmp_path),
        "plans/P-9_calibration.md",
        outcome="failure",
        error_context="Calibration run failed: boom",
        log_fn=logs.append,
    )
    assert row is not None
    assert row["action_id"].startswith("ACT-CAL-")
    assert row["outcome"] == "failure"
    assert row["action"] == "Calibration failed for plan P-9; nothing committed, row left uncommitted"
    assert row["predicted_metrics"] is None
    written = _merged_ledger_text(tmp_path)
    assert json.loads(written) == row
    assert logs == []


def test_record_calibration_action_redacts_error_context(tmp_path, guard_real_ledger):
    sample_value = "ghp_" + "R" * 36
    row = record_calibration_action(
        {"plan_id": "P-9", "calibrated_branch": "I-1/P-9/E-1/calibrated", "execution_branch": "I-1/P-9/E-1/_"},
        str(tmp_path),
        "plans/P-9_calibration.md",
        outcome="failure",
        error_context=f"Calibration run failed: remote rejected {sample_value}",
    )
    assert row is not None
    assert row["error_context"] == "Calibration run failed: remote rejected [REDACTED_SECRET]"
    written = _merged_ledger_text(tmp_path)
    assert sample_value not in written
    assert json.loads(written) == row


def _stage5_context(repo: Path, *, dry_run: bool):
    from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus

    ctx = FlowContext(
        target_worktree=str(repo),
        execution_branch=_EXEC_BRANCH,
        plan_branch="I-1-cal/P-2/_",
        dry_run=dry_run,
        skip_push=True,
    )
    ctx.stage_results["execute"] = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS)
    return ctx


def test_stage5_dry_run_appends_no_ledger_row_or_reconciliation_event(calibration_repo, monkeypatch):
    from sandbox_executor.flow import StageStatus, run_calibrate_stage

    repo, _ = calibration_repo
    ledger = repo / "holon-knowledge" / "ledger" / "executions.jsonl"
    before, merged_before = ledger.read_bytes(), _merged_ledger_text(repo)
    _noop_report_format(monkeypatch)
    res = run_calibrate_stage(_stage5_context(repo, dry_run=True))
    assert res.status == StageStatus.SUCCESS
    assert ledger.read_bytes() == before
    assert _merged_ledger_text(repo) == merged_before


def test_stage5_rejected_report_commit_fails_closed_without_push_or_reconciliation(calibration_repo, monkeypatch):
    from sandbox_executor.flow import StageStatus, run_calibrate_stage
    from sandbox_executor.git import run_git as real_run_git

    repo, git = calibration_repo
    _install_rejecting_pre_commit_hook(repo, git)
    calibrated = "I-1-cal/P-2/E-3/calibrated"
    exec_head_before = git("rev-parse", _EXEC_BRANCH).strip()
    ctx = _stage5_context(repo, dry_run=False)
    ctx.skip_push = False
    git_calls: list[list[str]] = []

    def recording_run_git(args, *a, **kw):
        git_calls.append(list(args))
        return real_run_git(args, *a, **kw)

    _noop_report_format(monkeypatch)
    monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.sync_before_calibration", _noop)
    monkeypatch.setattr("sandbox_executor.flow.stages.review.run_git", recording_run_git)
    with approved_at_execution_head(ctx, exec_head_before):
        res = run_calibrate_stage(ctx)

    assert res.status == StageStatus.FAILED
    assert "nothing was committed or pushed" in (res.error or "")
    assert not [c for c in git_calls if c[:1] in (["push"], ["merge"]) or c[:1] == ["commit"]]
    assert git("rev-parse", _EXEC_BRANCH).strip() == exec_head_before
    assert git("branch", "--list", calibrated).strip() == ""
    assert git("rev-parse", "--abbrev-ref", "HEAD").strip() == _EXEC_BRANCH
    assert _cal_rows(_ref_ledger_text(repo, _EXEC_BRANCH)) == []
    working = _merged_ledger_text(repo)
    assert [r["outcome"] for r in _cal_rows(working)] == ["success", "failure"]
    failure = _cal_rows(working)[-1]
    assert "Git commit of calibration report plans/I-1-cal/P-2_calibration.md failed" in failure["error_context"]
    assert failure["action"] == "Calibration failed for plan P-2; nothing committed, row left uncommitted"
    assert _HOOK_SECRET not in working
    recon = [json.loads(line) for line in working.splitlines() if line.strip()]
    assert not [r for r in recon if r.get("event_type") == "reconciliation"]
    assert "holon-knowledge/ledger/pending/" in git("status", "--porcelain")
    joined = "\n".join(ctx.logs)
    assert _HOOK_SECRET not in joined
    assert _HOOK_SECRET not in (res.error or "")
    assert "Calibration attempt 1/3 failed (permanent)" in joined


def test_stage5_commits_reconciliation_row_on_calibrated_branch_and_reaches_execution_branch(
    calibration_repo, monkeypatch
):
    from sandbox_executor.flow import StageStatus, run_calibrate_stage

    repo, git = calibration_repo
    ledger_rel = "holon-knowledge/ledger/executions.jsonl"
    ctx = _stage5_context(repo, dry_run=False)
    _noop_report_format(monkeypatch)
    monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.sync_before_calibration", _noop)
    res = run_calibrate_stage(ctx)
    assert res.status == StageStatus.SUCCESS

    calibrated = "I-1-cal/P-2/E-3/calibrated"
    assert ctx.calibrated_branch == calibrated
    status = git("status", "--porcelain")
    assert ledger_rel not in status and "holon-knowledge/ledger/pending/" not in status
    for ref in (calibrated, _EXEC_BRANCH):
        rows = read_merged_rows_at_ref(str(repo), ref, "executions.jsonl")
        recon = [r for r in rows if r.get("event_type") == "reconciliation"]
        assert len(recon) == 1
        assert recon[0]["parent_action_id"] == _EXEC_BRANCH
        assert recon[0]["verdict"] == "success"
        assert len(_cal_rows(_ref_ledger_text(repo, ref))) == 1
    subjects = git("log", "--format=%s", "-2", calibrated).splitlines()
    assert subjects == [
        "chore(calibration): record stage 5 reconciliation",
        "chore(calibration): add calibration report for P-2",
    ]
    assert git("show", "--name-only", "--pretty=format:", calibrated).split() == [_FRAGMENT_REL]


# why: the old pinned prettier@3.8.4 `--check` accepts _PINNED_WRAP; repository `npx prettier --check` rejects it.
# why: both paragraphs are verbatim Prettier output, the second in the repository style at width 120.
_REPORT_REL = "plans/I-1-cal/P-2_calibration.md"
_PINNED_WRAP = (
    "# Calibration Report\n\n"
    "Plan `P-1793275710-claude-agent-claude-opus-5-5` executed with minimal error ($p\\_success\\_error = 0.20$,\n"
    "$cost\\_error =\n"
    "1.88$). The calibration step successfully completed the execution lifecycle and delivered verified\n"
    "post-execution analysis.\n"
)
_REPOSITORY_STYLE = (
    "# Calibration Report\n\n"
    "Plan `P-1793275710-claude-agent-claude-opus-5-5` executed with minimal error ($p\\_success\\_error = 0.20$, "
    "$cost\\_error =\n"
    "1.88$). The calibration step successfully completed the execution lifecycle and delivered verified "
    "post-execution\n"
    "analysis.\n"
)


class _FakePrettier:
    def __init__(
        self,
        check_returncode: int = 0,
        raises: Exception | None = None,
        expect_input: str | None = None,
        write_returncode: int = 0,
        failing_checks: int = 0,
    ):
        self.check_returncode = check_returncode
        self.raises = raises
        self.expect_input = expect_input
        self.write_returncode = write_returncode
        self.failing_checks = failing_checks
        self.calls: list[tuple[list[str], str]] = []

    def __call__(self, mode: str, report_rel: str, repo_dir: str) -> subprocess.CompletedProcess[str]:
        argv = [*CI_MATCHING_PRETTIER, mode, report_rel]
        self.calls.append((argv, repo_dir))
        if self.raises is not None:
            raise self.raises
        if mode == "--write":
            return self._write(argv, Path(repo_dir, report_rel))
        returncode = self.check_returncode
        if self.failing_checks > 0:
            self.failing_checks -= 1
            returncode = 1
        stderr = "" if returncode == 0 else f"[warn] {report_rel}\n[warn] Code style issues found.\n"
        stdout = "Checking formatting...\n"
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=stderr)

    def _write(self, argv: list[str], report: Path) -> subprocess.CompletedProcess[str]:
        if self.write_returncode != 0:
            return subprocess.CompletedProcess(argv, self.write_returncode, stdout="", stderr="[error] SyntaxError\n")
        if self.expect_input is not None:
            assert report.read_text(encoding="utf-8") == self.expect_input
            self.expect_input = None
        report.write_text(_REPOSITORY_STYLE, encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, stdout=f"{report.name} 5ms\n", stderr="")


def _fence_format_without_a_process(report_rel: str, _repo_dir: str) -> FenceFormatOutcome:
    return FenceFormatOutcome(report_rel, FenceFormatStatus.UNCHANGED)


@pytest.fixture
def no_real_npx(monkeypatch):
    real_run = subprocess.run

    def guarded_run(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and cmd and os.path.basename(str(cmd[0])) == "npx":
            raise AssertionError(f"real npx invoked: {cmd}")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", guarded_run)
    monkeypatch.setattr("sandbox_executor.calibration_format.shutil.which", lambda name: f"/usr/bin/{name}")
    # why: shutil.which is stubbed process-wide here, so the real fence formatter would spawn the stubbed path
    monkeypatch.setattr("sandbox_executor.calibration_format.format_plan_artifact", _fence_format_without_a_process)


@pytest.mark.usefixtures("no_real_npx")
class TestFormatCalibrationReport:
    def _write_report(self, repo: Path) -> None:
        (repo / _REPORT_REL).parent.mkdir(parents=True, exist_ok=True)
        (repo / _REPORT_REL).write_text(_PINNED_WRAP, encoding="utf-8")

    def test_report_needing_rewrap_is_formatted_to_repository_style(self, tmp_path, monkeypatch):
        self._write_report(tmp_path)
        fake = _FakePrettier(expect_input=_PINNED_WRAP)
        monkeypatch.setattr("sandbox_executor.calibration_format._run_prettier", fake)
        format_calibration_report(_REPORT_REL, str(tmp_path))

        assert fake.expect_input is None
        assert (tmp_path / _REPORT_REL).read_text(encoding="utf-8") == _REPOSITORY_STYLE
        assert [argv[-2] for argv, _ in fake.calls] == ["--write", "--check"]
        for argv, cwd in fake.calls:
            assert argv[:3] == list(CI_MATCHING_PRETTIER)
            assert argv[-1] == _REPORT_REL
            assert cwd == str(tmp_path)

    def test_run_prettier_uses_ci_matching_argv_and_repository_cwd(self, tmp_path, monkeypatch):
        from sandbox_executor.calibration_format import _run_prettier

        calls: list[tuple[tuple, dict]] = []
        monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
        monkeypatch.setattr(
            "sandbox_executor.calibration_format.shutil.which",
            lambda name: "/usr/bin/npx" if name == "npx" else None,
        )
        monkeypatch.setattr("sandbox_executor.calibration_format.subprocess.run", lambda *a, **k: calls.append((a, k)))
        _run_prettier("--check", _REPORT_REL, str(tmp_path))

        assert calls[0][0][0] == [*CI_MATCHING_PRETTIER, "--check", _REPORT_REL]
        assert calls[0][1]["cwd"] == str(tmp_path)
        assert calls[0][1]["timeout"] > 0

    def test_invocation_matches_lint_docs_task_and_ci_lint_md(self):
        repo_root = Path(__file__).resolve().parents[3]
        pyproject = repo_root / "pyproject.toml"
        lint_docs = tomllib.loads(pyproject.read_text(encoding="utf-8"))["tool"]["taskipy"]["tasks"]["lint-docs"]
        lint_docs_spec = lint_docs.split()[:2]
        calibration_spec = [arg for arg in LINT_DOCS_PRETTIER if arg != "--yes"]
        assert calibration_spec == lint_docs_spec == ["npx", "prettier"]
        makefile = (repo_root / "Makefile").read_text(encoding="utf-8")
        lint_md_specs = set(re.findall(r'(npx \S+) --check "\*\*/\*\.md"', makefile))
        assert lint_md_specs == {" ".join(calibration_spec)}

    @pytest.mark.parametrize(
        ("fake", "which", "reason"),
        [
            (lambda: _FakePrettier(check_returncode=1), "/usr/bin/npx", "check exited 1"),
            (lambda: _FakePrettier(write_returncode=2), "/usr/bin/npx", "write exited 2: [error] SyntaxError"),
            (lambda: _FakePrettier(raises=subprocess.TimeoutExpired(["npx"], 120)), "/usr/bin/npx", "could not run"),
            (lambda: _FakePrettier(raises=FileNotFoundError("npx")), "/usr/bin/npx", "could not run"),
            (_FakePrettier, None, "npx is not on PATH"),
        ],
        ids=["check-fails", "write-fails", "timeout", "npx-not-found", "npx-missing"],
    )
    def test_guard_fails_closed(self, tmp_path, monkeypatch, fake, which, reason):
        self._write_report(tmp_path)
        monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
        monkeypatch.setattr(
            "sandbox_executor.calibration_format.shutil.which",
            lambda name: which if name == "npx" else None,
        )
        monkeypatch.setattr("sandbox_executor.calibration_format._run_prettier", fake())
        with pytest.raises(CalibrationFormatError) as excinfo:
            format_calibration_report(_REPORT_REL, str(tmp_path))

        message = str(excinfo.value)
        assert reason in message
        assert f"Calibration report {_REPORT_REL} failed the repository Prettier check" in message
        assert f"npx prettier --check {_REPORT_REL}" in message
        assert isinstance(excinfo.value, CalibrationCommitError)

    def test_failed_write_skips_the_check(self, tmp_path, monkeypatch):
        self._write_report(tmp_path)
        fake = _FakePrettier(write_returncode=2)
        monkeypatch.setattr("sandbox_executor.calibration_format._run_prettier", fake)
        with pytest.raises(CalibrationFormatError):
            format_calibration_report(_REPORT_REL, str(tmp_path))
        assert [argv[-2] for argv, _ in fake.calls] == ["--write"]

    def test_check_converges_within_bounded_passes(self, tmp_path, monkeypatch):
        self._write_report(tmp_path)
        fake = _FakePrettier(failing_checks=PRETTIER_PASSES - 1)
        monkeypatch.setattr("sandbox_executor.calibration_format._run_prettier", fake)
        format_calibration_report(_REPORT_REL, str(tmp_path))
        assert [argv[-2] for argv, _ in fake.calls] == ["--write", "--check"] * PRETTIER_PASSES

    def test_check_still_failing_after_bounded_passes_fails_closed(self, tmp_path, monkeypatch):
        self._write_report(tmp_path)
        fake = _FakePrettier(check_returncode=1)
        monkeypatch.setattr("sandbox_executor.calibration_format._run_prettier", fake)
        with pytest.raises(CalibrationFormatError, match="check exited 1"):
            format_calibration_report(_REPORT_REL, str(tmp_path))
        assert len(fake.calls) == 2 * PRETTIER_PASSES

    def test_guard_message_redacts_credentials(self, tmp_path, monkeypatch):
        sample_value = "ghp_" + "F" * 36
        fake = _FakePrettier(raises=OSError(f"npx auth {sample_value}"))
        monkeypatch.setattr("sandbox_executor.calibration_format._run_prettier", fake)
        with pytest.raises(CalibrationFormatError) as excinfo:
            format_calibration_report(_REPORT_REL, str(tmp_path))
        assert sample_value not in str(excinfo.value)
        assert "*******" in str(excinfo.value)

    def test_run_calibrate_fails_closed_before_ledger_and_git(self, calibration_repo, monkeypatch):
        repo, git = calibration_repo
        ledger_rel = "holon-knowledge/ledger/executions.jsonl"
        ledger_before = (repo / ledger_rel).read_bytes()
        head_before = git("rev-parse", "HEAD").strip()
        git_calls: list[list[str]] = []
        record_calls: list[tuple] = []
        from sandbox_executor.git import run_git as real_run_git

        def recording_run_git(args, *a, **kw):
            git_calls.append(list(args))
            return real_run_git(args, *a, **kw)

        monkeypatch.setattr("sandbox_executor.calibration_format._run_prettier", _FakePrettier(check_returncode=1))
        monkeypatch.setattr("sandbox_executor.calibration.refs.run_git", recording_run_git)
        monkeypatch.setattr("sandbox_executor.calibration.run.run_git", recording_run_git)
        monkeypatch.setattr("sandbox_executor.calibration.checkout.run_git", recording_run_git)
        monkeypatch.setattr(
            "sandbox_executor.calibration.run.record_calibration_action", lambda *a, **k: record_calls.append((a, k))
        )
        with pytest.raises(CalibrationFormatError):
            run_calibrate(_EXEC_BRANCH, target_worktree=str(repo), skip_commit=False)

        assert record_calls == []
        assert not [c for c in git_calls if c[:1] in (["add"], ["commit"], ["push"])]
        assert (repo / ledger_rel).read_bytes() == ledger_before
        assert not (repo / "holon-knowledge" / "ledger" / "pending").exists()
        assert git("rev-parse", "HEAD").strip() == head_before

    def test_run_calibrate_skip_commit_only_warns(self, calibration_repo, caplog, monkeypatch):
        repo, _ = calibration_repo
        caplog.set_level("WARNING", logger="sandbox_executor.calibration")
        monkeypatch.setattr("sandbox_executor.calibration_format._run_prettier", _FakePrettier(check_returncode=1))
        report = run_calibrate(_EXEC_BRANCH, target_worktree=str(repo), skip_commit=True)

        assert report.committed is False
        assert (repo / _REPORT_REL).exists()
        assert any("failed the repository Prettier check" in rec.getMessage() for rec in caplog.records)

    def test_run_calibrate_skip_commit_warning_reaches_log_fn(self, calibration_repo, monkeypatch):
        repo, _ = calibration_repo
        messages: list[str] = []
        monkeypatch.setattr("sandbox_executor.calibration_format._run_prettier", _FakePrettier(check_returncode=1))
        run_calibrate(_EXEC_BRANCH, target_worktree=str(repo), skip_commit=True, log_fn=messages.append)

        assert any("failed the repository Prettier check" in m for m in messages)

    def test_run_calibrate_commits_report_that_passes_check(self, calibration_repo, monkeypatch):
        repo, git = calibration_repo
        monkeypatch.setattr("sandbox_executor.calibration_format._run_prettier", _FakePrettier())
        run_calibrate(_EXEC_BRANCH, target_worktree=str(repo), skip_commit=False)

        assert git("show", f"HEAD:{_REPORT_REL}") == _REPOSITORY_STYLE


_REPORT_WITH_OVERLONG_FENCE = "# Calibration Report\n\nThe measured call was:\n\n" + python_fence(OVERLONG_STATEMENT)


class _PassingPrettierRecordingCheckedBytes:
    def __init__(self) -> None:
        self.bytes_seen_at_check: list[bytes] = []

    def __call__(self, mode: str, report_rel: str, repo_dir: str) -> subprocess.CompletedProcess[str]:
        if mode == "--check":
            self.bytes_seen_at_check.append(Path(repo_dir, report_rel).read_bytes())
        return subprocess.CompletedProcess([*CI_MATCHING_PRETTIER, mode, report_rel], 0, stdout="", stderr="")


def _write_report_with_overlong_fence(repo: Path) -> Path:
    (repo / "pyproject.toml").write_text(RUFF_PYPROJECT, encoding="utf-8")
    report = repo / _REPORT_REL
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(_REPORT_WITH_OVERLONG_FENCE, encoding="utf-8")
    return report


def test_report_with_an_overlong_python_fence_passes_ruff_format_check(tmp_path, monkeypatch):
    report = _write_report_with_overlong_fence(tmp_path)
    assert not passes_ruff_format_check(_REPORT_REL, tmp_path)
    real_which = shutil.which
    monkeypatch.setattr(
        "sandbox_executor.calibration_format.shutil.which",
        lambda name: "/usr/bin/npx" if name == "npx" else real_which(name),
    )
    prettier = _PassingPrettierRecordingCheckedBytes()

    monkeypatch.setattr("sandbox_executor.calibration_format._run_prettier", prettier)
    format_calibration_report(_REPORT_REL, str(tmp_path))

    assert passes_ruff_format_check(_REPORT_REL, tmp_path)
    assert OVERLONG_STATEMENT not in report.read_text(encoding="utf-8")
    assert prettier.bytes_seen_at_check == [report.read_bytes()]


def test_missing_ruff_does_not_fail_the_calibration_format(tmp_path, monkeypatch, caplog):
    report = _write_report_with_overlong_fence(tmp_path)
    monkeypatch.setattr(
        "sandbox_executor.calibration_format.shutil.which", lambda name: "/usr/bin/npx" if name == "npx" else None
    )
    prettier = _PassingPrettierRecordingCheckedBytes()
    monkeypatch.setattr("sandbox_executor.calibration_format._run_prettier", prettier)

    with caplog.at_level("WARNING", logger="sandbox_executor.plan_artifact_format"):
        format_calibration_report(_REPORT_REL, str(tmp_path))

    assert report.read_text(encoding="utf-8") == _REPORT_WITH_OVERLONG_FENCE
    assert prettier.bytes_seen_at_check == [_REPORT_WITH_OVERLONG_FENCE.encode()]
    assert ["ruff executable not found" in record.getMessage() for record in caplog.records] == [True]
