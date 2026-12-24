import argparse
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import flow as flow_module
from sandbox_executor.flow import (
    FlowContext,
    FlowStage,
    PipelineEngine,
    ResolverOutcome,
    StageResult,
    StageStatus,
    format_review_git_trailers,
    load_checkpoint,
    probe_ci_checks,
    run_review_loop,
    run_review_loop_cli,
    run_review_stage,
    save_checkpoint,
)
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.ledger.fragments import iter_fragment_files
from sandbox_executor.review_report import FindingDisposition
from sandbox_executor.review_target import ReviewTarget

from tests.flow.github.fake_github import FakeGitHub
from tests.flow.helpers import _git, _review_loop_gh_stubs
from tests.review_fakes import (
    FakeEnsemble,
    clean_reviewer,
    install_fake_reviewers,
    objecting_reviewer,
    with_clean_peers,
)
from tests.review_flow_repo import added_rows, flow_worktree_copy, ledger_commits
from tests.review_loop_stubs import EXEC_TARGET, _ensemble_ctx, _LoopStubs

EXEC_FRAGMENT = "holon-knowledge/ledger/pending/executions/I-100-intent.jsonl"


def _patch_sites(monkeypatch: pytest.MonkeyPatch, targets: tuple[str, ...], fake: Any) -> None:
    for target in targets:
        monkeypatch.setattr(target, fake)


class TestReviewLoopStage:
    def test_probe_ci_checks_github_cli_success(self, monkeypatch: pytest.MonkeyPatch):
        checks_json = json.dumps(
            [
                {"bucket": "pass", "name": "unit-tests", "state": "COMPLETED", "event": "pull_request"},
                {"bucket": "pass", "name": "lint", "state": "COMPLETED", "event": "pull_request"},
            ]
        )
        monkeypatch.setattr("shutil.which", lambda *_a, **_kw: "/usr/bin/gh")
        monkeypatch.setattr(
            "subprocess.run", lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout=checks_json, stderr="")
        )
        res = probe_ci_checks("/tmp/repo", "my-exec-branch")
        assert res["source"] == "github_cli"
        assert res["total"] == 2
        assert res["passed"] == 2
        assert res["failed"] == 0
        assert res["pending"] == 0
        assert res["all_passed"] is True

    def test_probe_ci_checks_github_cli_failures(self, monkeypatch: pytest.MonkeyPatch):
        checks_json = json.dumps(
            [
                {"bucket": "pass", "name": "unit-tests", "state": "COMPLETED", "event": "pull_request"},
                {"bucket": "fail", "name": "lint", "state": "FAILURE", "event": "pull_request"},
            ]
        )
        monkeypatch.setattr("shutil.which", lambda *_a, **_kw: "/usr/bin/gh")
        monkeypatch.setattr(
            "subprocess.run", lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout=checks_json, stderr="")
        )
        res = probe_ci_checks("/tmp/repo", "my-exec-branch")
        assert res["source"] == "github_cli"
        assert res["total"] == 2
        assert res["passed"] == 1
        assert res["failed"] == 1
        assert res["all_passed"] is False

    def test_probe_ci_checks_fallback_when_gh_missing(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr("shutil.which", lambda *_a, **_kw: None)
        res = probe_ci_checks("/tmp/repo", "my-exec-branch")
        assert res["source"] == "local_tests"
        assert res["all_passed"] is True
        assert res["passed"] == 1
        assert res["failed"] == 0

    def test_format_review_git_trailers(self):
        trailers = format_review_git_trailers(
            action_origin="pr_review",
            iteration=3,
            finding_ids=["FIND-001", "FIND-002"],
            severity="important",
        )
        assert "Action-Origin: pr_review" in trailers
        assert "Review-Iteration: 3" in trailers
        assert "Review-Finding-Ids: FIND-001, FIND-002" in trailers
        assert "Review-Severity: important" in trailers

        clean_trailers = format_review_git_trailers(iteration=1, finding_ids=None, severity="clean")
        assert "Review-Finding-Ids: none" in clean_trailers
        assert "Review-Severity: clean" in clean_trailers

    def test_review_loop_consensus_approval_halts_without_merge(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        ctx = FlowContext(
            repo_dir=str(tmp_path),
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
            return SimpleNamespace(returncode=0, stdout=" 1 file changed, 10 insertions(+)\n", stderr="")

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
        monkeypatch.setattr(
            "sandbox_executor.git_ref_helpers._execution_effective_diff", lambda *_a, **_kw: (True, "1 file changed")
        )
        with _review_loop_gh_stubs():
            res = run_review_loop(ctx, target="I-100-intent/P-200-plan/E-300-exec/_", max_iterations=5)

        for args in git_calls:
            assert "merge" not in args, f"HUMAN-ONLY MERGE RULE VIOLATED: merge invoked with args {args}"

        assert res["consensus"]["approved"] is True
        assert res["halted_for_human"] is False
        assert res["approved"] is True
        assert res["human_merge_gate_enforced"] is True
        assert "holon review approve" in res["human_approval_command"]

    def test_review_loop_stops_after_the_first_non_approved_iteration(self, tmp_path):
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
        res = run_review_loop(ctx, target="I-100-intent/P-200-plan/E-300-exec/_", max_iterations=3, dry_run=True)
        assert res["consensus"]["approved"] is False
        # why: no resolver runs, so the loop stops after the first iteration instead of re-reviewing the same diff
        assert res["total_iterations"] == 1
        assert res["consensus"]["status"] == "rejected"

    def test_review_loop_appends_executions_ledger(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        ledger_dir = tmp_path / "holon-knowledge" / "ledger"
        ledger_dir.mkdir(parents=True)
        ctx = FlowContext(
            repo_dir=str(tmp_path),
            execution_branch="I-100-intent/P-200-plan/E-300-exec/_",
            dry_run=False,
        )
        ctx.stage_results["execute"] = StageResult(
            stage=FlowStage.EXECUTE,
            status=StageStatus.SUCCESS,
            payload={"head_sha": "stage3-head", "test_pass_rate": 1.0, "exit_code": 0},
        )

        # why: without PR views or checks, mergeability falls back to local git and CI to local tests
        github = FakeGitHub()
        monkeypatch.setattr(
            "sandbox_executor.flow.github.pr.run_git",
            lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout=" 1 file changed, 10 insertions(+)\n", stderr=""),
        )
        monkeypatch.setattr(
            "sandbox_executor.git_ref_helpers._execution_effective_diff", lambda *_a, **_kw: (True, "1 file changed")
        )
        run_review_loop(
            ctx, target="I-100-intent/P-200-plan/E-300-exec/_", max_iterations=2, dry_run=False, github=github
        )
        assert github.methods().count("post_review") == 1

        exec_file = ledger_dir / "executions.jsonl"
        assert iter_fragment_files(str(exec_file))

        records = read_merged_rows(str(exec_file))
        action_records = [r for r in records if r.get("entry_type") == "action"]
        summary_records = [r for r in records if r.get("entry_type") == "summary"]

        assert len(action_records) >= 1
        assert action_records[0]["action_origin"] == "pr_review"
        assert action_records[0]["review_iteration"] == 1

        assert len(summary_records) >= 1
        assert summary_records[0]["status"] == "approved"
        assert summary_records[0]["total_iterations"] == 1
        assert summary_records[0]["trailers"]["action_origin"] == "pr_review"

    def test_run_review_loop_cli_direct(self, tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch):
        args = argparse.Namespace(
            target="I-100-intent/P-200-plan/E-300-exec/_",
            repo_dir=str(tmp_path),
            max_iterations=2,
            ensemble_size=3,
            no_auto_pr=False,
            dry_run=True,
            json=False,
            token_reduce=False,
        )
        approved_payload = {
            "consensus": {"approved": True, "status": "approved", "iterations": 1},
            "ensemble_verdict": "APPROVED",
            "max_iterations": 2,
            "ci_checks": {"total": 1, "passed": 1, "failed": 0, "pending": 0, "source": "local_tests"},
            "human_approval_command": "holon review approve I-100-intent/P-200-plan/E-300-exec/_",
        }
        monkeypatch.setattr("sandbox_executor.flow.review.cli.run_review_loop", lambda *_a, **_kw: approved_payload)
        code = run_review_loop_cli(args)
        assert code == 0
        captured = capsys.readouterr().out
        assert "Holon Review Loop Summary" in captured
        assert "[REVIEW APPROVED]" in captured
        assert "To merge manually" not in captured

        rejected_payload = {
            "consensus": {"approved": False, "status": "rejected", "iterations": 2},
            "max_iterations": 2,
            "ci_checks": {"total": 1, "passed": 0, "failed": 1, "pending": 0, "source": "local_tests"},
        }
        monkeypatch.setattr("sandbox_executor.flow.review.cli.run_review_loop", lambda *_a, **_kw: rejected_payload)
        code = run_review_loop_cli(args)
        assert code == 1

    def test_review_loop_requires_pushed_true_to_log_and_advance_head(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        disp = FindingDisposition(
            id="R1-F1",
            severity="important",
            path="src/app.py",
            line=12,
            summary="important problem in the handler",
            disposition="applied",
        )

        tmp1 = tmp_path / "case_unpushed"
        ensemble1 = FakeEnsemble([objecting_reviewer(1)])
        install_fake_reviewers(monkeypatch, ensemble1)
        ctx1 = _ensemble_ctx(tmp1)
        outcome_unpushed = ResolverOutcome(dispositions=(disp,), head_sha="unpushed_sha_123", pushed=False)
        with _LoopStubs():
            run_review_loop(
                ctx1,
                target=EXEC_TARGET,
                max_iterations=2,
                ensemble_size=1,
                run_ensemble_fn=ensemble1,
                run_resolver_fn=lambda *args, **kwargs: outcome_unpushed,
            )
        assert not any("Resolver pushed new head" in log for log in ctx1.logs)

        tmp2 = tmp_path / "case_pushed"
        ensemble2 = FakeEnsemble([objecting_reviewer(1)])
        install_fake_reviewers(monkeypatch, ensemble2)
        ctx2 = _ensemble_ctx(tmp2)
        outcome_pushed = ResolverOutcome(dispositions=(disp,), head_sha="pushed_sha_456", pushed=True)
        with _LoopStubs():
            run_review_loop(
                ctx2,
                target=EXEC_TARGET,
                max_iterations=2,
                ensemble_size=1,
                run_ensemble_fn=ensemble2,
                run_resolver_fn=lambda *args, **kwargs: outcome_pushed,
            )
        assert any("Resolver pushed new head 'pushed_sha_456'" in log for log in ctx2.logs)


class TestEngineOwnedReviewLoop:
    @pytest.mark.parametrize("iteration", [1, 4, 25])
    def test_dispatch_requests_one_pass_and_labels_it_with_the_engine_iteration(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, iteration: int
    ):
        monkeypatch.setenv("HOME", str(tmp_path))
        captured: list[list[str]] = []

        def fake_dispatch(context, role, args, result_file=None, **_):
            captured.append(list(args))
            Path(result_file).write_text(json.dumps({"reviewers": [], "verdict": "FAILED"}), encoding="utf-8")
            return 0

        ctx = FlowContext(repo_dir=str(tmp_path), token_reduce=False)
        target = ReviewTarget(raw="feature", head_branch="feature", head_sha="a" * 40)
        monkeypatch.setattr("sandbox_executor.flow.review.ensemble._dispatch_role", fake_dispatch)
        flow_module._dispatch_review_ensemble(ctx, target, iteration, 3)

        (args,) = captured
        limits = [a for a in args if a.startswith("--max-iterations")]
        assert limits == ["--max-iterations=1"]
        assert [a for a in args if a.startswith("--iteration")] == [f"--iteration={iteration}"]

    @staticmethod
    def _resumable_context(tmp_path: Path, done: int, budget: int) -> FlowContext:
        ctx = FlowContext(
            repo_dir=str(tmp_path),
            intent_data={"slug": "resume-review"},
            execution_branch="I-1-resume-review/P-2-a-m/E-3-a-m/_",
            dry_run=True,
            token_reduce=False,
            max_review_iterations=budget,
            review_iterations_done=done,
        )
        path = save_checkpoint(ctx, str(tmp_path / "checkpoint.json"))
        return load_checkpoint(path).context

    def test_resume_continues_the_checkpointed_count(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        ctx = self._resumable_context(tmp_path, done=3, budget=5)
        assert ctx.review_iterations_done == 3
        loop_res = {"consensus": {"iterations": 4, "passes": 1, "max_review_iterations": 2}, "total_iterations": 4}
        loop_kwargs: list[dict[str, Any]] = []

        def fake_loop(*_args: Any, **kwargs: Any) -> dict[str, Any]:
            loop_kwargs.append(kwargs)
            return loop_res

        monkeypatch.setattr("sandbox_executor.flow.review.loop.run_review_loop", fake_loop)
        result = run_review_stage(ctx)

        assert loop_kwargs[-1]["first_iteration"] == 4
        assert loop_kwargs[-1]["max_iterations"] == 2
        assert ctx.review_iterations_done == 4
        assert result.payload["consensus"]["max_review_iterations"] == 5
        saved = save_checkpoint(ctx, str(tmp_path / "after.json"))
        assert load_checkpoint(saved).context.review_iterations_done == 4

    def test_an_exhausted_engine_budget_fails_without_dispatching(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        ctx = self._resumable_context(tmp_path, done=5, budget=5)
        loop_calls: list[Any] = []
        monkeypatch.setattr("sandbox_executor.flow.review.loop.run_review_loop", lambda *a, **kw: loop_calls.append(a))

        result = run_review_stage(ctx)

        assert loop_calls == []
        assert result.status == StageStatus.FAILED
        assert "exhausted after 5 iteration(s)" in str(result.error)
        assert ctx.review_iterations_done == 5
        # why: synthetic consensus speaks label units (latest pass label with 0 passes run)
        assert result.payload["consensus"]["iterations"] == 5
        assert result.payload["consensus"]["passes"] == 0

    def test_an_exhausted_budget_clamps_a_malformed_negative_count(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        ctx = self._resumable_context(tmp_path, done=-2, budget=0)
        loop_calls: list[Any] = []
        monkeypatch.setattr("sandbox_executor.flow.review.loop.run_review_loop", lambda *a, **kw: loop_calls.append(a))

        result = run_review_stage(ctx)

        assert loop_calls == []
        assert result.status == StageStatus.FAILED
        # why: synthetic consensus clamps negative raw counts to 0 like _review_window does
        assert result.payload["consensus"]["iterations"] == 0

    def test_old_checkpoint_without_the_count_loads_as_zero(self):
        data = FlowContext(token_reduce=False).to_dict()
        data.pop("review_iterations_done")

        assert FlowContext.from_dict(data).review_iterations_done == 0

    def test_review_ceiling_counts_passes_not_the_label(self):
        engine = PipelineEngine(FlowContext(token_reduce=False))
        per_pass = engine.budgets.stage_seconds("review_iteration")
        labelled = StageResult(stage=FlowStage.REVIEW, status=StageStatus.FAILED, payload={})
        labelled.payload["consensus"] = {"iterations": 4, "passes": 1}

        assert engine.stage_budget_seconds(FlowStage.REVIEW, labelled) == per_pass

    def test_review_ceiling_honours_a_present_zero_passes_over_the_label(self):
        engine = PipelineEngine(FlowContext(token_reduce=False))
        per_pass = engine.budgets.stage_seconds("review_iteration")
        spent = StageResult(stage=FlowStage.REVIEW, status=StageStatus.FAILED, payload={})
        spent.payload["consensus"] = {"iterations": 4, "passes": 0}

        assert engine.stage_budget_seconds(FlowStage.REVIEW, spent) == per_pass


def _applied(findings: Any) -> list[dict[str, Any]]:
    return [
        {
            "id": f.id,
            "severity": f.severity,
            "path": f.path,
            "line": f.line,
            "summary": f.summary,
            "disposition": "applied",
        }
        for f in findings
    ]


class TestReviewLoopCommitsItsLedgerRows:
    @staticmethod
    def _run(
        work: Path, reviewers: Any, resolver: Any, monkeypatch: pytest.MonkeyPatch, max_iterations: int = 2
    ) -> dict[str, Any]:
        passes: list[int] = []

        def ensemble(size: int):
            passes.append(size)
            return with_clean_peers(reviewers(len(passes)))

        def real_head(repo_dir: str, review_target: str):
            return ReviewTarget(review_target, review_target, _git(work, "rev-parse", "HEAD")), None

        monkeypatch.setattr("sandbox_executor.flow.review.loop_iteration._resolve_reviewed_target", real_head)
        with _LoopStubs():
            return run_review_loop(
                _ensemble_ctx(work),
                target=EXEC_TARGET,
                max_iterations=max_iterations,
                ensemble_size=3,
                run_ensemble_fn=FakeEnsemble(ensemble),
                run_resolver_fn=resolver,
            )

    def test_each_iteration_commits_its_rows_and_defers_the_terminal_push(
        self, tmp_path, tmp_path_factory, monkeypatch
    ):
        origin, work = flow_worktree_copy(tmp_path_factory, tmp_path)
        fixes: list[str] = []

        def pushing_resolver(target, iteration, findings, action_ids, rejected_findings):
            (work / "src" / "app.py").write_text(f"x = {iteration + 1}\n", encoding="utf-8")
            _git(work, "add", "src/app.py")
            _git(work, "commit", "-q", "-m", f"fix iteration {iteration}")
            fixes.append(_git(work, "rev-parse", "HEAD"))
            _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{EXEC_TARGET}")
            return {"dispositions": _applied(findings), "head_sha": fixes[-1], "pushed": True}

        res = self._run(
            work, lambda n: [objecting_reviewer(1) if n == 1 else clean_reviewer(1)], pushing_resolver, monkeypatch
        )

        assert res["consensus"]["approved"] is True
        assert _git(work, "status", "--porcelain") == ""
        final, first = ledger_commits(work)
        assert final == _git(work, "rev-parse", "HEAD")
        assert _git(origin, "rev-parse", f"refs/heads/{EXEC_TARGET}") == first
        assert (
            _git(work, "show", "--name-only", "--format=", final).splitlines()
            == _git(work, "show", "--name-only", "--format=", first).splitlines()
            == [EXEC_FRAGMENT]
        )
        assert _git(work, "show", "--name-only", "--format=", fixes[0]).splitlines() == ["src/app.py"]
        assert _git(work, "rev-parse", f"{first}^") == fixes[0]
        assert {row.get("review_iteration") for row in added_rows(work, first)} == {1}
        final_rows = added_rows(work, final)
        assert {row.get("review_iteration") for row in final_rows} >= {2}
        assert any(row.get("entry_type") == "summary" for row in final_rows)
        assert "co-authored-by" not in _git(work, "log", "-1", "--format=%B", final).lower()

    def test_a_failed_iteration_still_commits_its_rows(self, tmp_path, tmp_path_factory, monkeypatch):
        _, work = flow_worktree_copy(tmp_path_factory, tmp_path)

        def failing_resolver(target, iteration, findings, action_ids, rejected_findings):
            return {"error": "pre-push tests failed", "exit_code": 1, "failed_tests": ["tests/test_app.py::test_x"]}

        res = self._run(work, lambda n: [objecting_reviewer(1)], failing_resolver, monkeypatch)

        assert res["resolver_error"]
        assert _git(work, "status", "--porcelain") == ""
        assert _git(work, "show", "--name-only", "--format=", "HEAD").splitlines() == [EXEC_FRAGMENT]
        rows = added_rows(work)
        assert any("resolver change rejected" in str(row.get("action")) for row in rows)
        assert any(row.get("entry_type") == "summary" for row in rows)
        assert any(row.get("review_iteration") == 1 for row in rows)

    def test_ledger_only_heads_still_halt_on_no_convergence(self, tmp_path, tmp_path_factory, monkeypatch):
        _, work = flow_worktree_copy(tmp_path_factory, tmp_path)

        def idle_resolver(target, iteration, findings, action_ids, rejected_findings):
            # why: mimics the resolver container reporting HEAD so the host infers push from a moved head
            return {"dispositions": _applied(findings), "head_sha": _git(work, "rev-parse", "HEAD")}

        res = self._run(work, lambda n: [objecting_reviewer(1)], idle_resolver, monkeypatch, max_iterations=5)

        assert res["no_convergence"] is True
        assert res["consensus"]["iterations"] == 3
        assert _git(work, "status", "--porcelain") == ""
        assert len(ledger_commits(work)) == 3
