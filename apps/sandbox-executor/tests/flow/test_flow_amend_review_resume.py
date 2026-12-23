from __future__ import annotations

import contextlib
import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import review_accounting
from sandbox_executor.cli import main
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.end_of_flow_sync import EndOfFlowSyncResult
from sandbox_executor.flow.pipeline import PipelineEngine
from sandbox_executor.flow.review.ci_inspection import CiInspection
from sandbox_executor.flow.review.ci_inspection import inspect_ci as real_inspect_ci
from sandbox_executor.intent_refresh import SELF_EXPLAINING_MARKER
from sandbox_executor.review_ensemble_types import (
    ConsensusVerdict,
    ReviewCounts,
    ReviewerResult,
    ReviewerStatus,
    ReviewerVerdict,
)

from tests.flow.github.fake_github import FakeGitHub, ci_checks_payload, merge_view

_SLUG = "hac-amended-resume-existing-pr"
_INTENT_BRANCH = f"I-1797719516-{_SLUG}/_"
_PLAN_BRANCH = f"I-1797719516-{_SLUG}/P-1797719726-ANA-G4N/_"
_EXEC_BRANCH = f"I-1797719516-{_SLUG}/P-1797719726-ANA-G4N/E-1797720000-ANA-G4N/_"
_EXISTING_PR = 1630
_SPENT_ITERATIONS = 25
_BUDGET_RESET_LOG = f"reset the Stage 4 review iteration budget to {_SPENT_ITERATIONS} iteration(s)"


@dataclass
class ReviewResumeHarness:
    worktree: Path
    checkpoint_path: str
    amended_intent_file: str
    github: FakeGitHub
    amendment_rows: list[dict[str, Any]] = field(default_factory=list)
    skipped_stage_calls: list[str] = field(default_factory=list)
    captured_runs: list[dict[str, Any]] = field(default_factory=list)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _write_json(path: Path, payload: dict[str, Any]) -> str:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def _init_review_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "worktree"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Holon Test")
    _git(repo, "config", "user.email", "holon-test@example.invalid")
    src = repo / "src"
    src.mkdir()
    (src / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (src / "extra.py").write_text("EXTRA = 1\n", encoding="utf-8")
    (src / "frozen.py").write_text("FROZEN = 1\n", encoding="utf-8")
    _git(repo, "add", "src/app.py", "src/extra.py", "src/frozen.py")
    _git(repo, "commit", "-q", "-m", "initial")
    _git(repo, "branch", _INTENT_BRANCH)
    _git(repo, "branch", _PLAN_BRANCH)
    _git(repo, "checkout", "-q", "-b", _EXEC_BRANCH)
    (src / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    (src / "extra.py").write_text("EXTRA = 2\n", encoding="utf-8")
    _git(repo, "add", "src/app.py", "src/extra.py")
    _git(repo, "commit", "-q", "-m", "update app and extra")
    return repo, _git(repo, "rev-parse", "HEAD")


def _base_intent_fields() -> dict[str, Any]:
    return {
        "slug": _SLUG,
        "title": "Amended review resume",
        "goal": f"Resume Stage 4 on the existing PR; {SELF_EXPLAINING_MARKER}.",
        "target_branch": "main",
    }


def _write_review_checkpoint(tmp_path: Path, repo: Path) -> str:
    intent = {
        **_base_intent_fields(),
        "scope": ["src/app.py"],
        "out_of_scope": ["src/frozen.py"],
        "status": "created",
        "created_at": "2026-12-19T22:34:59Z",
        "intent_id": f"I-1797719516-{_SLUG}",
        "branch": f"I-1797719516-{_SLUG}",
        "id": 1,
        "work_item_context": {},
        "consulted_knowledge_ids": [],
    }
    context = FlowContext(target_worktree=str(repo), intent_data=intent)
    context.intent_branch = _INTENT_BRANCH
    context.plan_branch = _PLAN_BRANCH
    context.execution_branch = _EXEC_BRANCH
    context.review_iterations_done = _SPENT_ITERATIONS
    context.max_review_iterations = _SPENT_ITERATIONS
    context.review_state = {"accounting": {"generation": 2}}
    return _write_json(tmp_path / "checkpoint.json", {"context": context.to_dict(), "current_stage": "review"})


def _write_amended_intent(tmp_path: Path) -> str:
    payload = {
        **_base_intent_fields(),
        "scope": ["src/app.py", "src/extra.py"],
        "out_of_scope": [],
    }
    return _write_json(tmp_path / "amended_intent.json", payload)


def _approved_reviewers(ensemble_size: int) -> list[ReviewerResult]:
    return [
        ReviewerResult(
            index=index,
            agent="antigravity-agent",
            model="gemini-3.8-flash-medium",
            status=ReviewerStatus.COMPLETED,
            verdict=ReviewerVerdict.APPROVED,
            counts=ReviewCounts(),
            findings=(),
            report_path=f"review-{index}.md",
            report_text="APPROVED",
        )
        for index in range(1, ensemble_size + 1)
    ]


def _stub_cli_boundaries(monkeypatch: pytest.MonkeyPatch, harness: ReviewResumeHarness) -> None:
    monkeypatch.setenv("HOLON_AGENT", "antigravity-agent")
    monkeypatch.setenv("HOLON_MODEL", "gemini-3.8-flash-medium")
    monkeypatch.setattr(
        "sandbox_executor.cli.commands._flow_amend.record_amendment_row",
        lambda context, row: harness.amendment_rows.append(dict(row)),
    )
    monkeypatch.setattr("sandbox_executor.cli.preflight_gate", lambda *args, **kwargs: None)
    monkeypatch.setattr("sandbox_executor.cli.commands.flow.refresh_stale_runner_image", lambda *args, **kwargs: None)
    monkeypatch.setattr("sandbox_executor.cli.commands.flow.refuse_overlapping_launch", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        "sandbox_executor.cli.commands.flow.redirect_default_branch_target", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "sandbox_executor.cli.commands.flow.apply_terminal_gate",
        lambda context, pipeline_exit, result_dict: pipeline_exit,
    )
    monkeypatch.setattr(
        "sandbox_executor.cli.commands.flow.flow_lease_scope",
        lambda *args, **kwargs: contextlib.nullcontext(),
    )


def _stub_pipeline_boundaries(monkeypatch: pytest.MonkeyPatch, harness: ReviewResumeHarness) -> None:
    original_init = PipelineEngine.__init__

    def spy_init(
        self: PipelineEngine,
        context: FlowContext,
        from_stage: FlowStage | str | None = None,
        checkpoint_path: str | None = None,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        harness.captured_runs.append({"context": context, "from_stage": from_stage, "checkpoint_path": checkpoint_path})
        original_init(self, context, from_stage, checkpoint_path, *args, **kwargs)

    def unexpected_stage(name: str) -> StageResult:
        harness.skipped_stage_calls.append(name)
        raise AssertionError(f"Unexpected call to {name} stage during Stage 4 review resume")

    monkeypatch.setattr(PipelineEngine, "__init__", spy_init)
    monkeypatch.setattr("sandbox_executor.flow.pipeline.at_stage_boundary", lambda *args, **kwargs: None)
    monkeypatch.setattr("sandbox_executor.flow.pipeline.hold_halted_pr", lambda *args, **kwargs: {"ok": True})
    monkeypatch.setattr(
        "sandbox_executor.flow.pipeline.finish_flow",
        lambda *args, **kwargs: EndOfFlowSyncResult(clean=True),
    )
    monkeypatch.setattr(
        "sandbox_executor.flow.pipeline.calibrate_with_review_restart",
        lambda *args, **kwargs: StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS),
    )
    monkeypatch.setattr(
        "sandbox_executor.flow.pipeline.run_plan_stage", lambda *args, **kwargs: unexpected_stage("plan")
    )
    monkeypatch.setattr(
        "sandbox_executor.flow.pipeline.run_execute_stage", lambda *args, **kwargs: unexpected_stage("execute")
    )


def _stub_review_boundaries(monkeypatch: pytest.MonkeyPatch, harness: ReviewResumeHarness) -> None:
    monkeypatch.setattr("sandbox_executor.flow.stages.review.at_stage_boundary", lambda *args, **kwargs: None)
    monkeypatch.setattr("sandbox_executor.flow.stages.review.repair_flow_markdown", lambda *args, **kwargs: None)
    monkeypatch.setattr("sandbox_executor.flow.stages.review.push_commit", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        "sandbox_executor.flow.stages.review.GitHubAdapter",
        lambda *args, **kwargs: harness.github,
    )
    monkeypatch.setattr(
        "sandbox_executor.flow.review.sync_points._apply_turn_sync",
        lambda context, resolved_target, *args, **kwargs: (resolved_target, None),
    )
    monkeypatch.setattr(
        "sandbox_executor.flow.review.ledger_commit._push_deferred_ledger_commits",
        lambda *args, **kwargs: False,
    )
    monkeypatch.setattr(
        "sandbox_executor.flow.review.loop_iteration._dispatch_review_ensemble",
        lambda context, target, iteration, size: (_approved_reviewers(size), str(ConsensusVerdict.APPROVED), None),
    )
    monkeypatch.setattr(
        "sandbox_executor.flow.review.loop_iteration.run_ensemble",
        lambda request, *, size=3, **kwargs: _approved_reviewers(size),
    )

    def fake_inspect_ci(inputs: Any, context: FlowContext) -> CiInspection:
        if inputs.effective_dry_run:
            return real_inspect_ci(inputs, context)
        return CiInspection(
            ci_status={
                "source": "github_cli",
                "all_passed": True,
                "measured": True,
                "total": 1,
                "passed": 1,
                "failed": 0,
                "pending": 0,
            },
            ci_wait=None,
            tests_failed=False,
            tests_not_measured=False,
            ci_green=True,
            ci_finding=False,
            decides=True,
        )

    monkeypatch.setattr("sandbox_executor.flow.review.loop_iteration.inspect_ci", fake_inspect_ci)


def _run_flow_cli(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> int:
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exc_info:
        main()
    return int(exc_info.value.code)


@pytest.fixture
def review_resume_harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ReviewResumeHarness:
    repo, head_sha = _init_review_repo(tmp_path)
    checkpoint_path = _write_review_checkpoint(tmp_path, repo)
    amended_intent_file = _write_amended_intent(tmp_path)
    github = FakeGitHub(
        prs={_EXEC_BRANCH: _EXISTING_PR},
        standing_view=merge_view(number=_EXISTING_PR),
        checks=ci_checks_payload(passed=1),
        head_sha=head_sha,
        repo_dir=str(repo),
    )
    harness = ReviewResumeHarness(
        worktree=repo,
        checkpoint_path=checkpoint_path,
        amended_intent_file=amended_intent_file,
        github=github,
    )
    _stub_cli_boundaries(monkeypatch, harness)
    _stub_pipeline_boundaries(monkeypatch, harness)
    _stub_review_boundaries(monkeypatch, harness)
    return harness


def test_scope_only_amendment_at_review_resumes_existing_branch_and_updates_pr(
    monkeypatch: pytest.MonkeyPatch, review_resume_harness: ReviewResumeHarness
) -> None:
    exit_code = _run_flow_cli(
        monkeypatch,
        [
            "holon",
            "flow",
            review_resume_harness.amended_intent_file,
            "--checkpoint",
            review_resume_harness.checkpoint_path,
            "--amend-intent",
        ],
    )

    assert exit_code == 0
    assert len(review_resume_harness.captured_runs) == 1
    run = review_resume_harness.captured_runs[0]
    context: FlowContext = run["context"]
    assert run["from_stage"] == "review"
    assert review_resume_harness.skipped_stage_calls == []
    assert context.execution_branch == _EXEC_BRANCH

    review_result = context.stage_results["review"]
    assert review_result.status == StageStatus.APPROVED
    pr_payload = review_result.payload["pr"]
    assert pr_payload["pr_number"] == _EXISTING_PR
    assert pr_payload["action"] == "edit"
    assert pr_payload["success"] is True

    open_calls = [args for name, args in review_resume_harness.github.calls if name == "open_or_update"]
    assert len(open_calls) == 1
    assert open_calls[0][0] == _EXEC_BRANCH

    saved = load_checkpoint(review_resume_harness.checkpoint_path).context
    assert saved.execution_branch == _EXEC_BRANCH
    assert review_accounting.review_generation(saved) == 3
    assert any(_BUDGET_RESET_LOG in line for line in saved.logs)
    assert 0 < saved.review_iterations_done < _SPENT_ITERATIONS

    assert len(review_resume_harness.amendment_rows) == 1
    row = review_resume_harness.amendment_rows[0]
    assert row["status"] == "amended"
    widened_paths = {entry["path"] for entry in row["scope_widening"]}
    assert widened_paths == {"src/extra.py", "src/frozen.py"}


def test_dry_run_scope_only_review_resume_keeps_execution_branch(
    monkeypatch: pytest.MonkeyPatch, review_resume_harness: ReviewResumeHarness
) -> None:
    checkpoint_file = Path(review_resume_harness.checkpoint_path)
    before_bytes = checkpoint_file.read_bytes()

    exit_code = _run_flow_cli(
        monkeypatch,
        [
            "holon",
            "flow",
            review_resume_harness.amended_intent_file,
            "--checkpoint",
            review_resume_harness.checkpoint_path,
            "--amend-intent",
            "--dry-run",
        ],
    )

    assert exit_code == 0
    assert len(review_resume_harness.captured_runs) == 1
    run = review_resume_harness.captured_runs[0]
    context: FlowContext = run["context"]
    assert run["from_stage"] == "review"
    assert review_resume_harness.skipped_stage_calls == []
    assert context.execution_branch == _EXEC_BRANCH
    assert review_accounting.review_generation(context) == 3
    assert any(_BUDGET_RESET_LOG in line for line in context.logs)
    assert context.review_iterations_done < _SPENT_ITERATIONS
    assert review_resume_harness.amendment_rows == []
    assert checkpoint_file.read_bytes() == before_bytes
