import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.cli import main as cli_main
from sandbox_executor.flow import (
    SKIP_PUSH_DISPATCH_ERROR,
    FlowContext,
    FlowStage,
    PipelineEngine,
    StageResult,
    StageStatus,
    run_flow_pipeline,
    run_review_loop,
)
from sandbox_executor.git_flow import is_bare_repository, is_working_tree
from sandbox_executor.git_flow_worktrees import derive_worktree_layout, ensure_worktree, prune_worktrees
from sandbox_executor.intent_assumption_rules import default_assumptions_fields

from tests.flow.helpers import SteppingClock
from tests.flow.hermetic_repos import build_hermetic_repos
from tests.flow.timed_dispatch import dispatch_timed_execute
from tests.leak_assertions import assert_no_fragment, make_gh_probe
from tests.repo_templates import copy_template, shared_template


def _patch_sites(monkeypatch: pytest.MonkeyPatch, targets: tuple[str, ...], fake: Any) -> None:
    for target in targets:
        monkeypatch.setattr(target, fake)


def _raise(exc: Exception):
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise exc

    return _boom


class TestStageBudgets:
    def test_summary_line_format(self):
        res = StageResult(stage=FlowStage.PLAN, status=StageStatus.SUCCESS, elapsed_seconds=246, budget_seconds=2100)
        assert res.summary_line() == "plan: ok (4.1 min / 35 min)"
        assert StageResult(stage=FlowStage.EXECUTE, status=StageStatus.FAILED).summary_line() == "execute: failed"
        restored = StageResult.from_dict(res.to_dict())
        assert (restored.elapsed_seconds, restored.budget_seconds) == (246, 2100)

    def test_every_stage_reports_elapsed_against_budget(self, tmp_path):
        (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True)
        ctx = FlowContext(
            repo_dir=str(tmp_path),
            intent_data={**default_assumptions_fields(), "slug": "budget", "goal": "Budgets"},
            agent="claude-agent",
            model="claude-opus-5-5",
            auto_calibrate=True,
            dry_run=True,
        )
        results = PipelineEngine(ctx).run()
        expected_budgets = {"intent": 600, "plan": 2100, "execute": 2700, "review": 7200, "calibrate": 600}
        for stage, budget in expected_budgets.items():
            assert results[stage].budget_seconds == budget, stage
            assert results[stage].elapsed_seconds is not None, stage
        logs = "\n".join(ctx.logs)
        assert re.search(r"intent: ok \(\d+\.\d min / 10 min\)", logs)
        assert re.search(r"plan: ok \(\d+\.\d min / 35 min\)", logs)
        assert re.search(r"execute: ok \(\d+\.\d min / 45 min\)", logs)
        assert re.search(r"review: halted \(\d+\.\d min / 120 min\)", logs)

    def test_stage_breach_under_fake_clock_fails_the_stage(self, tmp_path):
        (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True)
        ctx = FlowContext(
            repo_dir=str(tmp_path),
            intent_data={**default_assumptions_fields(), "slug": "slow", "goal": "Slow"},
            dry_run=True,
        )
        results = PipelineEngine(ctx, clock=SteppingClock(step=3000)).run()
        assert results["intent"].status == StageStatus.FAILED
        assert "exceeded its stage budget" in results["intent"].error
        assert results["intent"].payload["budget_breach"]["budget_name"] == "stage"
        assert "plan" not in results
        assert not (tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl").exists()

    def test_sub_minute_stage_ceiling_is_not_reported_as_zero_minutes(self, tmp_path):
        # why: the shared minutes formatter must render a 20 s ceiling as 0.3 min, not 0 min
        from sandbox_executor.budgets import Budgets

        (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True)
        ctx = FlowContext(
            repo_dir=str(tmp_path),
            intent_data={**default_assumptions_fields(), "slug": "fast", "goal": "Fast"},
            dry_run=True,
        )
        engine = PipelineEngine(ctx, budgets=Budgets(stage_override_seconds=20), clock=SteppingClock(step=30))
        results = engine.run()
        assert results["intent"].status == StageStatus.FAILED
        assert results["intent"].error.endswith("against 0.3 min.")
        assert "against 0 min" not in results["intent"].error

    def test_review_overrun_after_consensus_keeps_approval_and_runs_calibration(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # why: two in-budget review iterations plus PR overhead exceed 2 x 120 min in total
        (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True)
        ctx = FlowContext(
            repo_dir=str(tmp_path), intent_data={"slug": "rev", "goal": "Rev"}, auto_calibrate=True, dry_run=True
        )
        review = StageResult(
            stage=FlowStage.REVIEW,
            status=StageStatus.HALTED_FOR_HUMAN,
            payload={"consensus": {"approved": True, "iterations": 2}},
        )
        calibrate = StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS)
        calibrate_calls: list[FlowContext] = []

        def fake_review(context: FlowContext) -> StageResult:
            context.stage_results["review"] = review
            return review

        def fake_calibrate(context: FlowContext) -> StageResult:
            calibrate_calls.append(context)
            return calibrate

        monkeypatch.setattr("sandbox_executor.flow.pipeline.run_review_stage", fake_review)
        monkeypatch.setattr("sandbox_executor.flow.pipeline.run_calibrate_stage", fake_calibrate)
        engine = PipelineEngine(ctx, from_stage="review", clock=SteppingClock(step=240.5 * 60))
        engine.run()
        assert review.status == StageStatus.HALTED_FOR_HUMAN
        assert review.budget_seconds == 2 * 7200
        assert review.payload["budget_overrun"]["budget_name"] == "stage"
        assert "budget_breach" not in review.payload
        assert len(calibrate_calls) == 1

    def test_calibration_overrun_keeps_success(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        ctx = FlowContext(repo_dir=str(tmp_path), intent_data={"slug": "cal", "goal": "Cal"}, dry_run=True)
        calibrate = StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS)
        monkeypatch.setattr("sandbox_executor.flow.pipeline.run_calibrate_stage", lambda _ctx: calibrate)
        result = PipelineEngine(ctx, clock=SteppingClock(step=3000)).timed_execute_stage(FlowStage.CALIBRATE)
        assert result.status == StageStatus.SUCCESS
        assert result.payload["budget_overrun"]["budget_seconds"] == 600

    def test_decomposed_execute_overrun_keeps_success(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        # why: a decomposed Stage 3 spans whole child pipelines, so its overrun is recorded, never a failure
        ctx = FlowContext(repo_dir=str(tmp_path), intent_data={"slug": "dec", "goal": "Dec"}, dry_run=True)
        decomposed = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload={"decomposed": True})
        monkeypatch.setattr("sandbox_executor.flow.pipeline.run_execute_stage", lambda _ctx: decomposed)
        result = PipelineEngine(ctx, clock=SteppingClock(step=3000)).timed_execute_stage(FlowStage.EXECUTE)
        assert result.status == StageStatus.SUCCESS
        assert result.payload["budget_overrun"] == {
            "budget_name": "stage",
            "budget_seconds": 2700,
            "elapsed_seconds": 3000.0,
        }
        assert "budget_breach" not in result.payload

    def test_undecomposed_execute_overrun_fails_the_stage(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        ctx = FlowContext(repo_dir=str(tmp_path), intent_data={"slug": "plain", "goal": "Plain"}, dry_run=True)
        plain = StageResult(stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload={})
        monkeypatch.setattr("sandbox_executor.flow.pipeline.run_execute_stage", lambda _ctx: plain)
        result = PipelineEngine(ctx, clock=SteppingClock(step=3000)).timed_execute_stage(FlowStage.EXECUTE)
        assert result.status == StageStatus.FAILED
        assert "exceeded its stage budget" in result.error
        assert result.payload["budget_breach"]["budget_name"] == "stage"

    def test_timed_stage_is_the_active_host_timer_except_review(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        # why: role containers dispatched during a stage read this timer
        from sandbox_executor.budgets import _ACTIVE_STAGE_TIMER, stage_budget_handdown_env

        ctx = FlowContext(repo_dir=str(tmp_path), intent_data={"slug": "h", "goal": "H"}, dry_run=True)
        seen: dict[str, tuple[Any, dict[str, str]]] = {}

        def fake_stage(name: str):
            def run(_context: FlowContext) -> StageResult:
                seen[name] = (_ACTIVE_STAGE_TIMER.get(), stage_budget_handdown_env())
                return StageResult(stage=FlowStage(name), status=StageStatus.SUCCESS)

            return run

        engine = PipelineEngine(ctx, clock=lambda: 0.0)
        monkeypatch.setattr("sandbox_executor.flow.pipeline.run_plan_stage", fake_stage("plan"))
        monkeypatch.setattr("sandbox_executor.flow.pipeline.run_review_stage", fake_stage("review"))
        engine.timed_execute_stage(FlowStage.PLAN)
        engine.timed_execute_stage(FlowStage.REVIEW)
        plan_timer, plan_env = seen["plan"]
        assert plan_timer is not None and plan_timer.budget_seconds == 2100
        assert plan_env == {"HOLON_STAGE_BUDGET_SECONDS": "2040"}
        assert seen["review"] == (None, {})
        assert _ACTIVE_STAGE_TIMER.get() is None

    def test_a_github_rate_limit_wait_is_bounded_by_the_running_stage(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from sandbox_executor import github_rate_limit_wait
        from sandbox_executor.budgets import _ACTIVE_STAGE_TIMER

        ctx = FlowContext(repo_dir=str(tmp_path), intent_data={"slug": "w", "goal": "W"}, dry_run=True)
        seen: dict[str, tuple[Any, float]] = {}
        clock = SteppingClock(step=0.0)

        def fake_stage(name: str):
            def run(_context: FlowContext) -> StageResult:
                clock.now += 100.0
                seen[name] = (_ACTIVE_STAGE_TIMER.get(), github_rate_limit_wait._wait_bound_seconds())
                return StageResult(stage=FlowStage(name), status=StageStatus.SUCCESS)

            return run

        engine = PipelineEngine(ctx, clock=clock)
        monkeypatch.setattr("sandbox_executor.flow.pipeline.run_plan_stage", fake_stage("plan"))
        monkeypatch.setattr("sandbox_executor.flow.pipeline.run_review_stage", fake_stage("review"))
        engine.timed_execute_stage(FlowStage.PLAN)
        engine.timed_execute_stage(FlowStage.REVIEW)
        plan_timer, plan_bound = seen["plan"]
        assert plan_bound == plan_timer.budget_seconds - 100.0
        review_timer, review_bound = seen["review"]
        assert review_timer is None
        assert review_bound == engine.stage_budget_seconds(FlowStage.REVIEW)
        assert github_rate_limit_wait._wait_bound_seconds() == github_rate_limit_wait.PRIMARY_QUOTA_WINDOW_SECONDS

    @pytest.mark.parametrize("stage", [FlowStage.PLAN, FlowStage.REVIEW])
    def test_a_github_rate_limit_wait_is_credited_to_the_running_stage(
        self, stage: FlowStage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from sandbox_executor.github_rate_limit_scope import stopped_while_waiting

        ctx = FlowContext(repo_dir=str(tmp_path), intent_data={"slug": "c", "goal": "C"}, dry_run=True)
        clock = SteppingClock(step=0.0)

        def advance(seconds: float) -> None:
            clock.now += seconds

        def run(_context: FlowContext) -> StageResult:
            advance(40.0)
            stopped_while_waiting(500.0, advance)
            return StageResult(stage=stage, status=StageStatus.SUCCESS)

        monkeypatch.setattr(f"sandbox_executor.flow.pipeline.run_{stage.value}_stage", run)
        result = PipelineEngine(ctx, clock=clock).timed_execute_stage(stage)
        assert result.elapsed_seconds == 40.0

    def test_review_stage_budget_honours_the_exact_stage_override(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        ctx = FlowContext(repo_dir=str(tmp_path), intent_data={"slug": "o", "goal": "O"}, dry_run=True)
        monkeypatch.setenv("HOLON_STAGE_BUDGET_SECONDS", "120")
        engine = PipelineEngine(ctx)
        review = StageResult(
            stage=FlowStage.REVIEW, status=StageStatus.SUCCESS, payload={"consensus": {"iterations": 3}}
        )
        assert engine.stage_budget_seconds(FlowStage.REVIEW, review) == 360

    def test_execute_budget_reaches_the_dispatched_executor_container(self, tmp_path):
        # why: since #95 the executor container measures its own tests, so the execute budget must reach it
        result, seen = dispatch_timed_execute(tmp_path, {"HOLON_STAGE_BUDGET_EXECUTE_MINUTES": "20"})
        assert [(role, image) for role, image, _, _ in seen] == [("executor", "holon/agent-claude")]
        assert seen[0][2] == ["I-1-x/P-2-y/_", "claude-agent", "claude-opus-5-5"]
        # why: 1200 s budget minus the container overhead margin, at most a tenth of the budget
        assert seen[0][3] == {"HOLON_STAGE_BUDGET_SECONDS": "1140"}
        assert result.status == StageStatus.FAILED
        assert result.error == "Execute stage failed: executor agent exited with code 7."
        assert result.budget_seconds == 1200

    def test_execute_stage_runs_no_host_side_verification(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        recorded_cmds: list[str] = []

        def fake_run(*args: Any, **_kwargs: Any) -> SimpleNamespace:
            if args:
                recorded_cmds.append(" ".join(map(str, args[0])))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)
        result, seen = dispatch_timed_execute(tmp_path, {}, exit_code=0)
        assert [role for role, _, _, _ in seen] == ["executor"]
        assert result.status == StageStatus.SUCCESS, result.error
        assert result.payload["changed_files"] == 1
        assert not [cmd for cmd in recorded_cmds if "pytest" in cmd or "task test" in cmd]

    def test_review_iteration_ceiling_stops_the_loop(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        ctx = FlowContext(repo_dir=str(tmp_path), execution_branch="I-1-x/P-2-y/E-3-z/_", dry_run=True)
        ctx.stage_results["execute"] = StageResult(
            stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, payload={"head_sha": "stage3-head", "exit_code": 1}
        )
        _patch_sites(
            monkeypatch,
            ("sandbox_executor.flow.git_refs.run_git", "sandbox_executor.flow.github.pr.run_git"),
            lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout=""),
        )
        res = run_review_loop(ctx, target="I-1-x/P-2-y/E-3-z/_", max_iterations=5, clock=SteppingClock(8000))
        assert res["total_iterations"] == 1
        assert res["budget_breach"]["budget_name"] == "review_iteration"
        assert res["iteration_summaries"] == ["iteration 1 review: failed (133.3 min / 120 min)"]


class TestSkipPushRejectedOnEveryNonDryRun:
    @pytest.mark.parametrize("from_stage", [None, "plan", "execute", "review", "calibrate"])
    def test_engine_rejects_skip_push_before_any_stage_or_checkpoint(
        self, tmp_path: Path, from_stage: str | None, monkeypatch: pytest.MonkeyPatch
    ):
        checkpoint = tmp_path / "checkpoint.json"
        ctx = FlowContext(
            repo_dir=str(tmp_path),
            execution_branch="I-1-x/P-2-a-b/E-3-a-b/_",
            dry_run=False,
            skip_push=True,
        )
        review_calls: list[Any] = []
        calibrate_calls: list[Any] = []
        git_calls: list[Any] = []

        monkeypatch.setattr("sandbox_executor.flow.pipeline.run_review_stage", lambda *a, **kw: review_calls.append(a))
        monkeypatch.setattr(
            "sandbox_executor.flow.pipeline.run_calibrate_stage", lambda *a, **kw: calibrate_calls.append(a)
        )
        _patch_sites(
            monkeypatch,
            (
                "sandbox_executor.flow.git_refs.run_git",
                "sandbox_executor.flow.github.pr.run_git",
                "sandbox_executor.flow.stage_conflicts.run_git",
                "sandbox_executor.flow.stages.calibrate.run_git",
                "sandbox_executor.flow.calibrate_sync.run_git",
                "sandbox_executor.flow.stages.review.run_git",
            ),
            lambda *a, **kw: git_calls.append(a),
        )
        results = PipelineEngine(ctx, from_stage=from_stage, checkpoint_path=str(checkpoint)).run()

        first = from_stage or "intent"
        assert list(results) == [first]
        assert results[first].status == StageStatus.FAILED
        assert results[first].error == SKIP_PUSH_DISPATCH_ERROR
        assert review_calls == []
        assert calibrate_calls == []
        assert git_calls == []
        assert not checkpoint.exists()

    def test_engine_accepts_skip_push_on_dry_run_resume(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        ctx = FlowContext(
            repo_dir=str(tmp_path),
            execution_branch="I-1-x/P-2-a-b/E-3-a-b/_",
            dry_run=True,
            skip_push=True,
        )
        report = SimpleNamespace(calibrated_branch=None, to_dict=lambda: {})
        monkeypatch.setattr("sandbox_executor.flow.stages.calibrate.run_calibrate", lambda **_kwargs: report)
        results = PipelineEngine(ctx, from_stage="calibrate").run()

        assert results["calibrate"].status == StageStatus.SUCCESS


class TestFlowWorktreeHermetic:
    # why: building the repositories with real git once per run and copying them keeps each test fast.
    @pytest.fixture
    def hermetic_repos(self, tmp_path_factory: pytest.TempPathFactory, tmp_path: Path) -> dict[str, Path]:
        template, _ = shared_template(tmp_path_factory, "pipeline-hermetic-repos", build_hermetic_repos)
        root_dir = copy_template(template, tmp_path / "hermetic_env")
        return {"root": root_dir, "src": root_dir / "src_repo", "bare": root_dir / "bare.git"}

    def test_is_bare_and_is_working_tree(self, hermetic_repos: dict[str, Path], tmp_path: Path) -> None:
        assert is_bare_repository(str(hermetic_repos["bare"])) is True
        assert is_working_tree(str(hermetic_repos["bare"])) is False

        assert is_bare_repository(str(hermetic_repos["src"])) is False
        assert is_working_tree(str(hermetic_repos["src"])) is True

        absent_path = str(tmp_path / "does_not_exist")
        assert is_bare_repository(absent_path) is False
        assert is_working_tree(absent_path) is False

    def test_derive_worktree_layout(self, hermetic_repos: dict[str, Path]) -> None:
        wt_path, branch = derive_worktree_layout(str(hermetic_repos["bare"]), "my-task")
        assert branch == "flow-my-task"
        assert os.path.basename(wt_path) == "flow-my-task"
        assert os.path.dirname(wt_path) == str(hermetic_repos["root"].resolve())

    def test_auto_create_worktree_from_bare_repository(self, hermetic_repos: dict[str, Path]) -> None:
        bare_path = str(hermetic_repos["bare"])
        wt_dir = ensure_worktree(bare_path, slug="test-auto-provision", target_branch="main")

        assert os.path.isdir(wt_dir)
        assert Path(wt_dir).name == "flow-test-auto-provision"
        assert is_working_tree(wt_dir) is True
        assert (Path(wt_dir) / "README.md").read_text(encoding="utf-8") == "# Hermetic Repository\n"

        proc = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=wt_dir,
            check=True,
            capture_output=True,
            text=True,
        )
        assert proc.stdout.strip() == "flow-test-auto-provision"

    def test_self_heal_stale_worktree_records_after_directory_deletion(self, hermetic_repos: dict[str, Path]) -> None:
        bare_path = str(hermetic_repos["bare"])
        wt_dir = ensure_worktree(bare_path, slug="test-stale-heal", target_branch="main")
        assert os.path.isdir(wt_dir)

        shutil.rmtree(wt_dir)
        assert not os.path.exists(wt_dir)

        recreated_dir = ensure_worktree(bare_path, slug="test-stale-heal", target_branch="main")
        assert os.path.isdir(recreated_dir)
        assert is_working_tree(recreated_dir) is True
        assert (Path(recreated_dir) / "README.md").read_text(encoding="utf-8") == "# Hermetic Repository\n"

    def test_idempotent_attach_to_existing_branch(self, hermetic_repos: dict[str, Path]) -> None:
        bare_path = str(hermetic_repos["bare"])
        subprocess.run(
            ["git", "branch", "flow-test-reuse", "main"],
            cwd=bare_path,
            check=True,
            capture_output=True,
        )

        wt_dir = ensure_worktree(bare_path, slug="test-reuse", target_branch="main")
        assert os.path.isdir(wt_dir)
        assert is_working_tree(wt_dir) is True

        wt_dir_again = ensure_worktree(bare_path, slug="test-reuse", target_branch="main")
        assert wt_dir_again == wt_dir

    def test_ensure_worktree_validates_empty_slug(self, hermetic_repos: dict[str, Path]) -> None:
        with pytest.raises(ValueError, match="Intent slug must be non-empty"):
            ensure_worktree(str(hermetic_repos["bare"]), slug="   ")

    def test_prune_worktrees_directly(self, hermetic_repos: dict[str, Path]) -> None:
        prune_worktrees(str(hermetic_repos["bare"]))
        prune_worktrees("/non/existent/path")

    def test_flow_cli_auto_creates_worktree_from_bare_repo(
        self, hermetic_repos: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        intent_file = tmp_path / "test_intent.json"
        intent_file.write_text(
            json.dumps({"slug": "auto-bare-cli", "target_branch": "main"}),
            encoding="utf-8",
        )
        pipeline_calls: list[dict[str, Any]] = []
        exit_codes: list[Any] = []

        def fake_pipeline(*_args: Any, **kwargs: Any) -> dict[str, str]:
            pipeline_calls.append(kwargs)
            return {"status": "ok"}

        monkeypatch.setattr("sandbox_executor.cli.run_flow_pipeline", fake_pipeline)
        monkeypatch.setattr(sys, "exit", exit_codes.append)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "holon",
                "flow",
                str(intent_file),
                "--agent",
                "antigravity-agent",
                "--model",
                "gemini-3.8-flash-medium",
                "--dry-run",
                "--json",
                "--target-worktree",
                str(hermetic_repos["bare"]),
            ],
        )
        cli_main()

        assert len(pipeline_calls) == 1
        called_ctx = pipeline_calls[0]["context"]
        assert called_ctx.dry_run is True
        assert called_ctx.intent_data["slug"] == "auto-bare-cli"
        assert is_working_tree(called_ctx.target_worktree) is True
        assert Path(called_ctx.target_worktree).name == "flow-auto-bare-cli"
        assert exit_codes == [0]


class TestRunFlowPipelineTeardown:
    @pytest.mark.parametrize(
        "exc_factory",
        [
            lambda msg: OSError(msg),
            lambda msg: RuntimeError(msg),
            lambda msg: subprocess.SubprocessError(msg),
            lambda msg: ImportError(msg),
        ],
    )
    def test_expected_teardown_error_logs_redacted_warning_and_returns_context(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        exc_factory: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        caplog.set_level("WARNING", logger="sandbox_executor.flow.pipeline")
        gh_probe = make_gh_probe()
        exc = exc_factory(f"proxy stop failed with {gh_probe}")
        ctx = FlowContext(repo_dir=str(tmp_path), dry_run=True, token_reduce=True)

        monkeypatch.setattr("sandbox_executor.flow.pipeline.PipelineEngine.run", lambda _self: {})
        monkeypatch.setattr("sandbox_executor.launcher.sidecar.teardown_token_reduction_proxy", _raise(exc))
        result = run_flow_pipeline(ctx)

        assert result == ctx.to_dict()
        warning_messages = [rec.getMessage() for rec in caplog.records if rec.levelname == "WARNING"]
        assert len(warning_messages) == 1
        assert type(exc).__name__ in warning_messages[0]
        assert "*******" in warning_messages[0]
        assert_no_fragment(warning_messages[0], gh_probe)

    @pytest.mark.parametrize("exc", [TypeError("unexpected bug"), AttributeError("missing attr")])
    def test_unexpected_teardown_bug_propagates(
        self, tmp_path: Path, exc: Exception, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ctx = FlowContext(repo_dir=str(tmp_path), dry_run=True, token_reduce=True)

        monkeypatch.setattr("sandbox_executor.flow.pipeline.PipelineEngine.run", lambda _self: {})
        monkeypatch.setattr("sandbox_executor.launcher.sidecar.teardown_token_reduction_proxy", _raise(exc))
        with pytest.raises(type(exc), match=str(exc)):
            run_flow_pipeline(ctx)
