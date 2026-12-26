import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.cli import main as cli_main
from sandbox_executor.flow import (
    FlowContext,
    FlowStage,
    PipelineEngine,
    StageResult,
    StageStatus,
    run_calibrate_stage,
    run_execute_stage,
    run_intent_stage,
    run_plan_stage,
    run_review_stage,
)
from sandbox_executor.intent_assumption_rules import default_assumptions_fields
from sandbox_executor.ledger import read_merged_text

from tests.calibrate_scenarios import approved_at_execution_head
from tests.flow.helpers import _dispatch_context, _prefixed_rows, _review_loop_gh_stubs, seed_empty_ledger
from tests.process_helpers import checked_git


def _patch_sites(monkeypatch: pytest.MonkeyPatch, targets: tuple[str, ...], fake: Any) -> None:
    for target in targets:
        monkeypatch.setattr(target, fake)


def _fake_calibration_report(calibrated_branch: str, **extra: Any) -> SimpleNamespace:
    payload = {"calibrated_branch": calibrated_branch, **extra}
    return SimpleNamespace(calibrated_branch=calibrated_branch, to_dict=lambda: dict(payload))


def _raise(exc: Exception):
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise exc

    return _boom


class TestFlowStages:
    def test_stage1_intent_validation_failure(self, tmp_path):
        ctx = FlowContext(repo_dir=str(tmp_path), intent_data={}, dry_run=True)
        res = run_intent_stage(ctx)
        assert res.status == StageStatus.FAILED
        assert "Validation failed" in (res.error or "")

    def test_intent_stage_fails_fast_on_unresolved_open_questions(self, tmp_path):
        ctx = FlowContext(
            repo_dir=str(tmp_path),
            intent_data={
                **default_assumptions_fields(),
                "slug": "unresolved-q",
                "goal": "Build stage 1",
                "open_questions": ["What authentication protocol should we use?"],
            },
            dry_run=True,
        )
        res = run_intent_stage(ctx)
        assert res.status == StageStatus.FAILED
        assert "Unresolved questions or intent rule violations detected" in (res.error or "")
        assert "What authentication protocol should we use?" in (res.error or "")

    def test_downstream_stages_run_unattended(self, tmp_path):
        ctx = FlowContext(
            repo_dir=str(tmp_path),
            intent_branch="I-12345-slug/_",
            plan_branch="I-12345-slug/P-12345-agent-model/_",
            execution_branch="I-12345-slug/P-12345-agent-model/E-12345-action/_",
            agent="claude-agent",
            model="claude-opus-5-5",
            dry_run=True,
        )
        plan_res = run_plan_stage(ctx)
        assert plan_res.status in (StageStatus.SUCCESS, StageStatus.PENDING)

        exec_res = run_execute_stage(ctx)
        assert exec_res.status in (StageStatus.SUCCESS, StageStatus.PENDING)

        review_res = run_review_stage(ctx)
        assert review_res.status in (StageStatus.SUCCESS, StageStatus.HALTED_FOR_HUMAN)

        # why: no git repository under tmp_path, so calibration fails closed instead of halting for a human
        cal_res = run_calibrate_stage(ctx)
        assert cal_res.status == StageStatus.FAILED

    def test_stage2_plan_missing_intent_branch(self):
        ctx = FlowContext(intent_branch=None)
        res = run_plan_stage(ctx)
        assert res.status == StageStatus.FAILED
        assert "without an active intent_branch" in (res.error or "")

    def test_stage3_execute_missing_plan_branch(self):
        ctx = FlowContext(plan_branch=None)
        res = run_execute_stage(ctx)
        assert res.status == StageStatus.FAILED
        assert "without an active plan_branch" in (res.error or "")

    def test_stage4_review_missing_execution_branch(self):
        ctx = FlowContext(execution_branch=None)
        res = run_review_stage(ctx)
        assert res.status == StageStatus.FAILED
        assert "without an active execution_branch" in (res.error or "")

    def test_stage4_review_human_only_merge_halt(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        # why: human-only merge rule: the autonomous review loop must never merge to main
        ctx = FlowContext(
            repo_dir=str(tmp_path),
            intent_branch="I-100-intent/_",
            plan_branch="I-100-intent/P-200-plan/_",
            execution_branch="I-100-intent/P-200-plan/E-300-exec/_",
            dry_run=False,
        )
        ctx.stage_results["execute"] = StageResult(
            stage=FlowStage.EXECUTE,
            status=StageStatus.SUCCESS,
            payload={"head_sha": "stage3-head", "test_pass_rate": 1.0, "exit_code": 0},
        )
        git_calls: list[list[str]] = []

        def fake_git(args: list[str], **_kwargs: Any) -> SimpleNamespace:
            git_calls.append(list(args))
            return SimpleNamespace(returncode=0, stdout=" 1 file changed, 5 insertions(+)\n", stderr="")

        # why: only an allowed diff can reach consensus, so the empty-diff guard must let the PR through
        _patch_sites(
            monkeypatch,
            ("sandbox_executor.flow.stage_conflicts.run_git", "sandbox_executor.flow.stages.review.run_git"),
            fake_git,
        )
        monkeypatch.setattr(
            "sandbox_executor.git_ref_helpers._execution_effective_diff", lambda *_a, **_kw: (True, "1 file changed")
        )
        with _review_loop_gh_stubs():
            res = run_review_stage(ctx)

        for args in git_calls:
            assert "merge" not in args, f"HUMAN-ONLY MERGE RULE VIOLATED: merge invoked with args {args}"

        assert res.status == StageStatus.APPROVED
        assert (res.payload["halted_for_human"], res.payload["approved"]) == (False, True)
        assert res.payload["human_merge_gate_enforced"] is True
        assert res.payload["consensus"]["approved"] is True
        assert "holon review approve" in res.payload["human_approval_command"]

    def test_stage4_review_diff_summary_excludes_execution_notes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        # why: notes in executions/E-*.md are metadata, never changed code
        ctx = FlowContext(
            repo_dir=str(tmp_path),
            plan_branch="I-100-intent/P-200-plan/_",
            execution_branch="I-100-intent/P-200-plan/E-300-exec/_",
            dry_run=False,
        )
        numstat = (
            "40\t0\texecutions/E-300-exec.md\n"
            "3\t0\tholon-knowledge/ledger/executions.jsonl\n"
            "12\t4\tplans/P-200-plan.md\n"
            "7\t2\tsrc/app.py\n"
        )

        def fake_git(args: list[str], **_kwargs: Any) -> SimpleNamespace:
            if args[:2] == ["diff", "--numstat"]:
                return SimpleNamespace(returncode=0, stdout=numstat, stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        loop_res = {"consensus": {"approved": True}, "mergeability": {}}
        _patch_sites(
            monkeypatch,
            (
                "sandbox_executor.flow.github.pr.run_git",
                "sandbox_executor.flow.stage_conflicts.run_git",
                "sandbox_executor.flow.stages.review.run_git",
            ),
            fake_git,
        )
        monkeypatch.setattr("sandbox_executor.flow.review.loop.run_review_loop", lambda *_a, **_kw: loop_res)
        res = run_review_stage(ctx)
        assert res.payload["review_package"]["diff_summary"] == {"files_changed": 1, "insertions": 7, "deletions": 2}

    def test_stage4_review_rejection_on_test_failure(self, tmp_path):
        ctx = FlowContext(
            repo_dir=str(tmp_path),
            execution_branch="I-100-intent/P-200-plan/E-300-exec/_",
            dry_run=True,
        )
        ctx.stage_results["execute"] = StageResult(
            stage=FlowStage.EXECUTE,
            status=StageStatus.FAILED,
            payload={"head_sha": "stage3-head", "test_pass_rate": 0.0, "exit_code": 1},
        )
        res = run_review_stage(ctx)
        assert res.status == StageStatus.FAILED
        assert res.payload["consensus"]["approved"] is False

    def test_stage5_calibrate_without_repository_fails_closed(self, tmp_path):
        ctx = FlowContext(
            repo_dir=str(tmp_path),
            execution_branch="I-100-intent/P-200-plan/E-300-exec/_",
            dry_run=True,
        )

        res = run_calibrate_stage(ctx)
        assert res.status == StageStatus.FAILED
        assert res.summary_line().startswith("calibrate: failed")
        assert ctx.calibrated_branch is None
        assert "nothing was committed or pushed" in (res.error or "")
        assert not list(tmp_path.rglob("*_calibration.md"))

    def test_stage5_calibrate_mocked(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        ctx = FlowContext(
            repo_dir=str(tmp_path),
            execution_branch="I-100-intent/P-200-plan/E-300-exec/_",
            dry_run=False,
        )
        report = _fake_calibration_report("I-100-intent/P-200-plan/E-300-exec/calibrated", accuracy_score=0.95)
        run_kwargs: list[dict[str, Any]] = []

        def fake_run_calibrate(**kwargs: Any) -> SimpleNamespace:
            run_kwargs.append(kwargs)
            return report

        monkeypatch.setattr(
            "sandbox_executor.flow.stages.calibrate._checkout_execution_branch", lambda *_a, **_kw: None
        )
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.run_calibrate", fake_run_calibrate)
        with approved_at_execution_head(ctx):
            res = run_calibrate_stage(ctx)

        assert res.status == StageStatus.SUCCESS
        assert res.payload["calibration_report"]["accuracy_score"] == 0.95
        assert run_kwargs[-1]["log_fn"] == ctx.log
        assert ctx.calibrated_branch == "I-100-intent/P-200-plan/E-300-exec/calibrated"

    def test_stage5_calibrate_failure_writes_no_report(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        ctx = FlowContext(
            repo_dir=str(tmp_path),
            execution_branch="I-100-intent/P-200-plan/E-300-exec/_",
            dry_run=False,
        )

        monkeypatch.setattr(
            "sandbox_executor.flow.stages.calibrate._checkout_execution_branch", lambda *_a, **_kw: None
        )
        monkeypatch.setattr(
            "sandbox_executor.flow.stages.calibrate.run_calibrate", _raise(RuntimeError("calibration failed"))
        )
        with approved_at_execution_head(ctx):
            res = run_calibrate_stage(ctx)

        assert res.status == StageStatus.FAILED
        assert res.payload["calibration_attempts"] == ["calibration failed"]
        assert not (tmp_path / "plans" / "I-100-intent" / "P-200-plan_calibration.md").exists()

    def test_stage5_calibrate_failure_appends_uncommitted_failure_act_cal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        checked_git(tmp_path, "init", "-q", "-b", "main")
        checked_git(tmp_path, "config", "user.email", "test@example.com")
        checked_git(tmp_path, "config", "user.name", "Test")
        ledger = tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl"
        ledger.parent.mkdir(parents=True)
        ledger.write_text("", encoding="utf-8")
        checked_git(tmp_path, "add", "-A")
        checked_git(tmp_path, "commit", "-q", "-m", "initial")
        head_before = checked_git(tmp_path, "rev-parse", "HEAD")
        # why: Stage 5 checks the execution branch out itself before calibrating
        checked_git(tmp_path, "branch", "I-100-intent/P-200-plan/E-300-exec/_")

        ctx = FlowContext(
            repo_dir=str(tmp_path),
            execution_branch="I-100-intent/P-200-plan/E-300-exec/_",
            plan_branch="I-100-intent/P-200-plan/_",
            dry_run=False,
            skip_push=True,
        )
        monkeypatch.setattr(
            "sandbox_executor.flow.stages.calibrate.run_calibrate", _raise(RuntimeError("calibration failed"))
        )
        res = run_calibrate_stage(ctx)

        assert res.status == StageStatus.FAILED
        cal_rows = [row for prefix, row in _prefixed_rows(ledger) if prefix == "ACT-CAL"]
        assert len(cal_rows) == 1
        assert cal_rows[0]["outcome"] == "failure"
        assert "calibration failed" in cal_rows[0]["error_context"]
        assert (
            cal_rows[0]["action"] == "Calibration failed for plan P-200-plan; nothing committed, row left uncommitted"
        )
        assert cal_rows[0]["calibration_report_path"] == "plans/I-100-intent/P-200-plan_calibration.md"

        # why: a failed calibration commits nothing; the worktree returns to its start branch with only the row
        assert checked_git(tmp_path, "rev-parse", "--abbrev-ref", "HEAD") == "main"
        assert checked_git(tmp_path, "rev-parse", "HEAD") == head_before
        assert checked_git(tmp_path, "rev-parse", "main") == head_before
        assert checked_git(tmp_path, "branch", "--list", "*calibrated") == ""
        status = checked_git(tmp_path, "status", "--porcelain", "--untracked-files=all", strip=False)
        assert "holon-knowledge/ledger/pending/executions/" in status
        assert "plans/I-100-intent/P-200-plan_calibration.md" not in status

    @pytest.mark.parametrize("scenario", ["raises_after_checkout", "rerun_on_calibrated"])
    def test_stage5_calibrate_failure_on_calibrated_branch_commits_nothing(
        self, tmp_path: Path, scenario: str, monkeypatch: pytest.MonkeyPatch
    ):
        execution_branch = "I-100-intent/P-200-plan/E-300-exec/_"
        calibrated_branch = "I-100-intent/P-200-plan/E-300-exec/calibrated"
        checked_git(tmp_path, "init", "-q", "-b", "main")
        checked_git(tmp_path, "config", "user.email", "test@example.com")
        checked_git(tmp_path, "config", "user.name", "Test")
        ledger = tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl"
        ledger.parent.mkdir(parents=True)
        ledger.write_text("", encoding="utf-8")
        checked_git(tmp_path, "add", "-A")
        checked_git(tmp_path, "commit", "-q", "-m", "initial")
        checked_git(tmp_path, "checkout", "-q", "-b", execution_branch)
        if scenario == "rerun_on_calibrated":
            checked_git(tmp_path, "checkout", "-q", "-b", calibrated_branch)
        execution_tip = checked_git(tmp_path, "rev-parse", execution_branch)

        def failing_run_calibrate(**_kwargs: Any) -> Any:
            if scenario == "raises_after_checkout":
                checked_git(tmp_path, "checkout", "-q", "-B", calibrated_branch)
                raise OSError("report write failed")
            raise RuntimeError("generate_calibration failed")

        ctx = FlowContext(
            repo_dir=str(tmp_path),
            execution_branch=execution_branch,
            plan_branch="I-100-intent/P-200-plan/_",
            dry_run=False,
            skip_push=True,
        )
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.run_calibrate", failing_run_calibrate)
        res = run_calibrate_stage(ctx)

        assert res.status == StageStatus.FAILED
        assert "nothing was committed or pushed" in (res.error or "")
        cal_rows = [row for prefix, row in _prefixed_rows(ledger) if prefix == "ACT-CAL"]
        assert len(cal_rows) == 1
        assert cal_rows[0]["outcome"] == "failure"

        # why: without a new commit no ff/push can carry the failure row into the PR
        assert checked_git(tmp_path, "rev-parse", execution_branch) == execution_tip
        if scenario == "raises_after_checkout":
            assert checked_git(tmp_path, "branch", "--list", calibrated_branch) == ""
            assert cal_rows[0]["target"] == execution_branch
        else:
            assert checked_git(tmp_path, "rev-parse", calibrated_branch) == execution_tip
            assert (
                checked_git(
                    tmp_path, "show", f"{calibrated_branch}:holon-knowledge/ledger/executions.jsonl", strip=False
                )
                == ""
            )
        status = checked_git(tmp_path, "status", "--porcelain", "--untracked-files=all", strip=False)
        assert "holon-knowledge/ledger/pending/executions/" in status
        assert "plans/I-100-intent/P-200-plan_calibration.md" not in status

    def test_stage5_calibrate_failure_redacts_credentials_in_act_cal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        ledger = tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl"
        ledger.parent.mkdir(parents=True)
        ledger.write_text("", encoding="utf-8")
        sample_value = "ghp_" + "M" * 36

        ctx = FlowContext(
            repo_dir=str(tmp_path),
            execution_branch="I-100-intent/P-200-plan/E-300-exec/_",
            plan_branch="I-100-intent/P-200-plan/_",
            dry_run=False,
            skip_push=True,
        )
        monkeypatch.setattr(
            "sandbox_executor.flow.stages.calibrate._checkout_execution_branch", lambda *_a, **_kw: None
        )
        monkeypatch.setattr(
            "sandbox_executor.flow.stages.calibrate.run_calibrate", _raise(RuntimeError(f"fetch failed {sample_value}"))
        )
        res = run_calibrate_stage(ctx)

        cal_rows = [row for prefix, row in _prefixed_rows(ledger) if prefix == "ACT-CAL"]
        assert len(cal_rows) == 1
        assert cal_rows[0]["error_context"] == "Calibration run failed: fetch failed *******"
        assert sample_value not in (read_merged_text(str(ledger)) or "")
        assert sample_value not in (res.error or "")
        assert all(sample_value not in line for line in ctx.logs)

    def test_stage5_calibrate_failure_bounds_act_cal_error_context(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # why: truncating first could leave a credential fragment the redactor no longer recognises
        from sandbox_executor.flow import POSTING_ERROR_CONTEXT_MAX_CHARS

        ledger = tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl"
        ledger.parent.mkdir(parents=True)
        ledger.write_text("", encoding="utf-8")
        sample_value = "ghp_" + "Q" * 36
        prefix_len = len("Calibration run failed: ")
        # why: the sample value starts 20 characters before the cap, so it straddles the boundary
        padding = "x" * (POSTING_ERROR_CONTEXT_MAX_CHARS - prefix_len - 21)
        hook_output = f"{padding} {sample_value} trailing hook output"

        ctx = FlowContext(
            repo_dir=str(tmp_path),
            execution_branch="I-100-intent/P-200-plan/E-300-exec/_",
            plan_branch="I-100-intent/P-200-plan/_",
            dry_run=False,
            skip_push=True,
        )
        monkeypatch.setattr(
            "sandbox_executor.flow.stages.calibrate._checkout_execution_branch", lambda *_a, **_kw: None
        )
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.run_calibrate", _raise(RuntimeError(hook_output)))
        run_calibrate_stage(ctx)

        cal_rows = [row for prefix, row in _prefixed_rows(ledger) if prefix == "ACT-CAL"]
        assert len(cal_rows) == 1
        error_context = cal_rows[0]["error_context"]
        assert len(error_context) <= POSTING_ERROR_CONTEXT_MAX_CHARS
        assert error_context.startswith("Calibration run failed: xxx")
        assert "ghp_" not in error_context
        assert "ghp_" not in (read_merged_text(str(ledger)) or "")

    @staticmethod
    def _stage5_push_context(tmp_path):
        return FlowContext(
            repo_dir=str(tmp_path),
            execution_branch="I-100-intent/P-200-plan/E-300-exec/_",
            plan_branch="I-100-intent/P-200-plan/_",
            dry_run=False,
            skip_push=False,
        )

    def test_stage5_prettier_check_failure_fails_stage_and_never_pushes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from sandbox_executor.calibration import CalibrationFormatError

        ctx = self._stage5_push_context(tmp_path)
        error = CalibrationFormatError(
            "Calibration report plans/I-100-intent/P-200-plan_calibration.md failed the repository Prettier check "
            "(check exited 1); reproduce with: npx prettier --check plans/I-100-intent/P-200-plan_calibration.md"
        )
        record_calls: list[Any] = []
        git_calls: list[list[str]] = []

        def fake_git(args: list[str], **_kwargs: Any) -> SimpleNamespace:
            git_calls.append(list(args))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(
            "sandbox_executor.flow.stages.calibrate._checkout_execution_branch", lambda *_a, **_kw: None
        )
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.sync_before_calibration", lambda *_a, **_kw: None)
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.run_calibrate", _raise(error))
        monkeypatch.setattr(
            "sandbox_executor.flow.stages.calibrate.record_calibration_action", lambda *a, **kw: record_calls.append(a)
        )
        _patch_sites(
            monkeypatch,
            (
                "sandbox_executor.flow.git_refs.run_git",
                "sandbox_executor.git_ref_helpers.run_git",
                "sandbox_executor.flow.github.pr.run_git",
                "sandbox_executor.flow.stage_conflicts.run_git",
                "sandbox_executor.flow.stages.calibrate.run_git",
                "sandbox_executor.flow.calibrate_sync.run_git",
                "sandbox_executor.flow.stages.review.run_git",
            ),
            fake_git,
        )
        with approved_at_execution_head(ctx):
            res = run_calibrate_stage(ctx)

        assert res.status == StageStatus.FAILED
        assert "Prettier check" in res.error
        assert "nothing was committed or pushed" in res.error
        assert "plans/I-100-intent/P-200-plan_calibration.md" in res.error
        assert ctx.stage_results["calibrate"] is res
        git_verbs = [args[0] for args in git_calls]
        assert not {"push", "merge", "commit", "add"} & set(git_verbs)
        assert record_calls == []
        assert not (tmp_path / "plans").exists()

    def test_stage5_calibration_success_still_pushes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        ctx = self._stage5_push_context(tmp_path)
        report = _fake_calibration_report("I-100-intent/P-200-plan/E-300-exec/calibrated")
        git_calls: list[list[str]] = []

        def fake_git(args: list[str], **_kwargs: Any) -> SimpleNamespace:
            git_calls.append(list(args))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(
            "sandbox_executor.flow.stages.calibrate._checkout_execution_branch", lambda *_a, **_kw: None
        )
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.sync_before_calibration", lambda *_a, **_kw: None)
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.run_calibrate", lambda **_kw: report)
        monkeypatch.setattr(
            "sandbox_executor.flow.stages.calibrate.check_final_head_ci", lambda *_a, **_kw: {"state": "success"}
        )
        monkeypatch.setattr("sandbox_executor.flow.calibrate_sync.run_git", fake_git)
        with approved_at_execution_head(ctx):
            res = run_calibrate_stage(ctx)

        assert res.status == StageStatus.SUCCESS
        assert ["push", "-u", "origin", report.calibrated_branch] in git_calls
        assert ["merge", "--ff-only", f"refs/heads/{report.calibrated_branch}"] in git_calls

    def test_warn_ledger_failure_redacts_credentials(self, tmp_path, caplog):
        from sandbox_executor.flow import _warn_ledger_failure

        caplog.set_level("WARNING", logger="sandbox_executor.flow")
        sample_value = "ghp_" + "W" * 36
        ctx = FlowContext(repo_dir=str(tmp_path))
        _warn_ledger_failure(ctx, "Stage 4 review action event", "ledger.jsonl", OSError(f"denied {sample_value}"))

        assert len(ctx.logs) == 1
        assert ctx.logs[0].endswith(
            "Warning: Ledger append failed (Stage 4 review action event) for ledger.jsonl: OSError: denied *******"
        )
        assert any("*******" in rec.getMessage() for rec in caplog.records)
        assert all(sample_value not in rec.getMessage() for rec in caplog.records)

    @pytest.mark.parametrize("failure_mode", ["stderr", "raises"])
    def test_stage5_reconciliation_commit_warning_redacts_credentials(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, failure_mode: str, monkeypatch: pytest.MonkeyPatch
    ):
        from sandbox_executor.flow import _commit_stage5_reconciliation

        caplog.set_level("WARNING", logger="sandbox_executor.flow")
        sample_value = "ghp_" + "R" * 36
        branch = "I-1/P-2/E-3/calibrated"
        ctx = FlowContext(repo_dir=str(tmp_path))
        ctx.calibrated_branch = branch

        def fake_run_git(args: list[str], **_kwargs: Any) -> SimpleNamespace:
            if args[0] == "rev-parse":
                return SimpleNamespace(returncode=0, stdout=f"{branch}\n", stderr="")
            if args[0] == "commit":
                if failure_mode == "raises":
                    raise RuntimeError(f"hook failed {sample_value}")
                return SimpleNamespace(returncode=1, stdout="", stderr=f"remote rejected {sample_value}")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        seed_empty_ledger(tmp_path)
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.run_git", fake_run_git)
        _commit_stage5_reconciliation(ctx, str(tmp_path))

        assert any("*******" in line for line in ctx.logs)
        assert all(sample_value not in line for line in ctx.logs)
        assert all(sample_value not in rec.getMessage() for rec in caplog.records)

    @pytest.mark.parametrize("stage", ["intent", "plan", "execute"])
    def test_stage_fails_fast_when_role_agent_ledger_append_fails(self, flow_repos, stage):
        # why: role containers append ledger rows under LedgerLock, so a failed append surfaces as their exit code
        host, _origin = flow_repos
        overrides: dict[str, Any] = {"intent_branch": "I-1-x/_", "plan_branch": "I-1-x/P-1-claude-agent-m/_"}
        ctx = _dispatch_context(host, lambda *_args, **_kwargs: 1, **overrides)
        run_stage = {"intent": run_intent_stage, "plan": run_plan_stage, "execute": run_execute_stage}[stage]

        res = run_stage(ctx)

        assert res.status == StageStatus.FAILED
        assert "exited with code 1" in (res.error or "")

    def test_engine_halts_when_stage1_role_agent_fails(self, flow_repos):
        host, _origin = flow_repos
        dispatched: list[str] = []

        def dispatcher(role: str, *_args: Any, **_kwargs: Any) -> int:
            dispatched.append(role)
            return 1

        ctx = _dispatch_context(host, dispatcher)

        results = PipelineEngine(ctx).run()

        assert results["intent"].status == StageStatus.FAILED
        assert "plan" not in results
        assert dispatched == ["intent-creator"]


class TestFlowCLI:
    def test_cli_flow_help(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(sys, "argv", ["holon", "flow", "--help"])
        with pytest.raises(SystemExit) as exc_info:
            cli_main()
        assert exc_info.value.code == 0

    def test_cli_flow_dry_run_dispatch(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        intent_file = tmp_path / "intent.json"
        intent_file.write_text(json.dumps({"slug": "cli-test", "goal": "CLI flow test"}))
        monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
        monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")
        pipeline_calls: list[dict[str, Any]] = []
        exit_codes: list[Any] = []

        def fake_pipeline(*_args: Any, **kwargs: Any) -> dict[str, str]:
            pipeline_calls.append(kwargs)
            return {"status": "ok"}

        monkeypatch.setattr("sandbox_executor.cli.run_flow_pipeline", fake_pipeline)
        monkeypatch.setattr(sys, "exit", exit_codes.append)
        monkeypatch.setattr(sys, "argv", ["holon", "flow", str(intent_file), "--dry-run", "--json"])
        cli_main()

        assert len(pipeline_calls) == 1
        called_ctx = pipeline_calls[0]["context"]
        assert called_ctx.dry_run is True
        assert called_ctx.intent_data["slug"] == "cli-test"
        assert called_ctx.agent == "antigravity-agent"
        assert called_ctx.model == "gemini-3.8-flash-medium"
        assert exit_codes == [0]

    def test_cli_flow_missing_intent_file(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(sys, "argv", ["holon", "flow", "/non/existent/intent.json"])
        with pytest.raises(SystemExit) as exc_info:
            cli_main()
        assert exc_info.value.code == 1

    def test_cli_flow_missing_checkpoint_file(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(sys, "argv", ["holon", "flow", "--checkpoint", "/non/existent/checkpoint.json"])
        with pytest.raises(SystemExit) as exc_info:
            cli_main()
        assert exc_info.value.code == 1
