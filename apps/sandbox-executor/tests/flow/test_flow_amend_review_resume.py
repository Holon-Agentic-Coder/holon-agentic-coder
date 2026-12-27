from __future__ import annotations

import contextlib
import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.cli import main
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.checkpoint import load_checkpoint
from sandbox_executor.flow.end_of_flow_sync import EndOfFlowSyncResult
from sandbox_executor.flow.pipeline import PipelineEngine
from sandbox_executor.flow.review.ci_inspection import CiInspection
from sandbox_executor.flow.review.ci_inspection import inspect_ci as real_inspect_ci
from sandbox_executor.flow.stages.execute_amend import CONTINUE_EXECUTION_TOKEN
from sandbox_executor.flow.stages.plan_amend import AMENDMENT_IN_PLACE_KEY, REVISE_IN_PLACE, REVISE_PLAN_TOKEN
from sandbox_executor.intent_refresh import SELF_EXPLAINING_MARKER
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.review_ensemble_types import (
    ConsensusVerdict,
    ReviewCounts,
    ReviewerResult,
    ReviewerStatus,
    ReviewerVerdict,
)

from tests.flow.github.fake_github import FakeGitHub, StoredPullRequestGitHub, ci_checks_payload, merge_view
from tests.flow.stage_templates import AgentsSpec, StageStart
from tests.flow.stages.test_plan_amend import AmendedFlow, amended_flow_from

_SLUG = "hac-amended-resume-existing-pr"
_INTENT_BRANCH = f"I-1797719516-{_SLUG}/_"
_PLAN_BRANCH = f"I-1797719516-{_SLUG}/P-1797719726-ANA-G4N/_"
_EXEC_BRANCH = f"I-1797719516-{_SLUG}/P-1797719726-ANA-G4N/E-1797720000-ANA-G4N/_"
_EXISTING_PR = 1630
_SPENT_ITERATIONS = 25
_SELF_EXPLAINING_GOAL = AgentsSpec(intent_extra=(("goal", f"Change the application; {SELF_EXPLAINING_MARKER}."),))
_AMENDED_GOAL = f"Change the application and print its version; {SELF_EXPLAINING_MARKER}."
_AMENDED_ACCEPTANCE = {"acceptance_criteria": ["The application prints its version"]}
_ADAPTER_READS = frozenset({"mergeability", "ci_checks"})
_ALL_REFS = ("for-each-ref", "--format=%(refname) %(objectname)")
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
    _stub_launch_gates(monkeypatch)


def _stub_launch_gates(monkeypatch: pytest.MonkeyPatch) -> None:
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


def _stub_engine_boundaries(
    monkeypatch: pytest.MonkeyPatch, harness: ReviewResumeHarness, dispatcher: Any = None
) -> None:
    original_init = PipelineEngine.__init__

    def spy_init(
        self: PipelineEngine,
        context: FlowContext,
        from_stage: FlowStage | str | None = None,
        checkpoint_path: str | None = None,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        if dispatcher is not None:
            context.dispatcher = dispatcher
        harness.captured_runs.append({"context": context, "from_stage": from_stage, "checkpoint_path": checkpoint_path})
        original_init(self, context, from_stage, checkpoint_path, *args, **kwargs)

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


def _stub_pipeline_boundaries(monkeypatch: pytest.MonkeyPatch, harness: ReviewResumeHarness) -> None:
    def unexpected_stage(name: str) -> StageResult:
        harness.skipped_stage_calls.append(name)
        raise AssertionError(f"Unexpected call to {name} stage during Stage 4 review resume")

    _stub_engine_boundaries(monkeypatch, harness)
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
    assert saved.review_state["accounting"]["generation"] == 3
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
    assert context.review_state["accounting"]["generation"] == 3
    assert any(_BUDGET_RESET_LOG in line for line in context.logs)
    assert context.review_iterations_done < _SPENT_ITERATIONS
    assert review_resume_harness.amendment_rows == []
    assert checkpoint_file.read_bytes() == before_bytes


@dataclass
class InPlaceResume:
    flow: AmendedFlow
    harness: ReviewResumeHarness
    user_fields: dict[str, Any]

    def run(self, monkeypatch: pytest.MonkeyPatch, *flags: str, **amended: Any) -> int:
        _write_json(Path(self.harness.amended_intent_file), {**self.user_fields, **amended})
        argv = ["holon", "flow", self.harness.amended_intent_file, "--checkpoint", self.harness.checkpoint_path]
        return _run_flow_cli(monkeypatch, [*argv, *flags])

    def pull_request_updates(self) -> list[tuple[str, int, str]]:
        github = self.harness.github
        updated = [args[0] for name, args in github.calls if name == "open_or_update"]
        results = [run["context"].stage_results for run in self.harness.captured_runs]
        reviewed = [stages["review"].payload["pr"] for stages in results if "review" in stages]
        assert len(updated) == len(reviewed)
        return [(branch, pr["pr_number"], pr["action"]) for branch, pr in zip(updated, reviewed, strict=True)]

    def written_state(self) -> tuple[str, str, str, bytes, list[str]]:
        host, origin = self.flow.host, self.flow.origin
        checkpoint = Path(self.harness.checkpoint_path).read_bytes()
        return (
            _git(origin, *_ALL_REFS),
            _git(host, *_ALL_REFS),
            _git(host, "status", "--porcelain"),
            checkpoint,
            [name for name, _args in self.harness.github.calls if name not in _ADAPTER_READS],
        )


@pytest.fixture
def in_place(stage_start: Callable[..., StageStart], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> InPlaceResume:
    flow = amended_flow_from(stage_start("execute", _SELF_EXPLAINING_GOAL), tmp_path)
    context = flow.context
    execution_branch = str(context.execution_branch)
    context.stage_results["review"] = StageResult(stage=FlowStage.REVIEW, status=StageStatus.APPROVED)
    checkpoint = _write_json(tmp_path / "checkpoint.json", {"context": context.to_dict(), "current_stage": "review"})
    github = FakeGitHub(
        prs={execution_branch: _EXISTING_PR},
        standing_view=merge_view(number=_EXISTING_PR),
        checks=ci_checks_payload(passed=1),
        head_sha=_git(flow.origin, "rev-parse", execution_branch),
        repo_dir=str(flow.host),
    )
    harness = ReviewResumeHarness(flow.host, checkpoint, str(tmp_path / "amended_intent.json"), github)
    monkeypatch.setenv("HOLON_AGENT", str(context.agent))
    monkeypatch.setenv("HOLON_MODEL", str(context.model))
    _stub_launch_gates(monkeypatch)
    _stub_engine_boundaries(monkeypatch, harness, flow.agents)
    _stub_review_boundaries(monkeypatch, harness)
    user_fields = {key: value for key, value in context.intent_data.items() if key != "branch"}
    return InPlaceResume(flow, harness, user_fields)


def test_acceptance_amendment_after_approval_continues_the_branch_and_its_pull_request(
    monkeypatch: pytest.MonkeyPatch, in_place: InPlaceResume
) -> None:
    flow, harness = in_place.flow, in_place.harness
    execution_branch = str(flow.context.execution_branch)
    earlier_tip = _git(flow.origin, "rev-parse", execution_branch)

    exit_code = in_place.run(monkeypatch, "--amend-intent", **_AMENDED_ACCEPTANCE)

    assert exit_code == 0
    assert [run["from_stage"] for run in harness.captured_runs] == ["plan"]
    assert (flow.plan_branches(flow.origin), flow.revisions()) == ({flow.plan_branch}, [1, 2])
    assert flow.execution_branches(flow.origin) == {execution_branch}
    assert (flow.agents.revised_branches, flow.agents.continued_branches) == ([flow.plan_branch], [execution_branch])
    amended_tip = _git(flow.origin, "rev-parse", execution_branch)
    assert amended_tip != earlier_tip
    assert _git(flow.origin, "merge-base", earlier_tip, amended_tip) == earlier_tip
    changed = _git(flow.origin, "diff", "--name-only", earlier_tip, amended_tip).splitlines()
    assert [path for path in changed if not path.startswith(("holon-knowledge/", "plans/"))] == ["src/app.py"]
    assert in_place.pull_request_updates() == [(execution_branch, _EXISTING_PR, "edit")]
    saved = load_checkpoint(harness.checkpoint_path).context
    assert (saved.plan_branch, saved.execution_branch) == (flow.plan_branch, execution_branch)
    assert saved.superseded_pull_requests == []


def test_goal_amendment_hands_both_tokens_over_and_the_amended_intent_is_the_newest_row(
    monkeypatch: pytest.MonkeyPatch, in_place: InPlaceResume
) -> None:
    flow = in_place.flow
    execution_branch = str(flow.context.execution_branch)

    exit_code = in_place.run(monkeypatch, "--amend-intent", goal=_AMENDED_GOAL)

    assert exit_code == 0
    assert [args[-1] for args in flow.planner_dispatches()] == [f"{REVISE_PLAN_TOKEN}{flow.plan_branch}"]
    assert [args[-1] for args in flow.executor_dispatches()] == [f"{CONTINUE_EXECUTION_TOKEN}{execution_branch}"]
    for branch in (flow.plan_branch, execution_branch):
        newest = read_merged_rows_at_ref(str(flow.origin), f"refs/heads/{branch}", "intents.jsonl")[-1]
        assert (newest["status"], newest["goal"]) == ("amended", _AMENDED_GOAL)
        assert newest[AMENDMENT_IN_PLACE_KEY]["amended_fields"] == ["goal"]
    assert (flow.plan_branches(flow.origin), flow.revisions()) == ({flow.plan_branch}, [1, 2])
    assert flow.execution_branches(flow.origin) == {execution_branch}
    assert in_place.pull_request_updates() == [(execution_branch, _EXISTING_PR, "edit")]


def test_resume_after_a_halt_before_the_new_revision_plans_again_and_adopts_no_older_plan(
    monkeypatch: pytest.MonkeyPatch, in_place: InPlaceResume
) -> None:
    flow, harness = in_place.flow, in_place.harness
    flow.agents.planner_writes_plan, flow.agents.planner_exit_code = False, 1
    assert in_place.run(monkeypatch, "--amend-intent", **_AMENDED_ACCEPTANCE) == 1
    assert (flow.revisions(), flow.executor_dispatches(), harness.github.calls) == ([1], [], [])
    halted_dispatches = len(flow.planner_dispatches())
    flow.agents.planner_writes_plan, flow.agents.planner_exit_code = True, 0

    exit_code = in_place.run(monkeypatch, **_AMENDED_ACCEPTANCE)

    assert exit_code == 0
    assert [run["from_stage"] for run in harness.captured_runs] == ["plan", "plan"]
    resumed: FlowContext = harness.captured_runs[-1]["context"]
    assert f"the plan on '{flow.plan_branch}' (revision 1) predates the amendment" in "\n".join(resumed.logs)
    assert len(flow.planner_dispatches()) == halted_dispatches + 1
    assert set(flow.agents.revised_branches) == {flow.plan_branch}
    assert (flow.plan_branches(flow.origin), flow.revisions()) == ({flow.plan_branch}, [1, 2])
    assert flow.agents.continued_branches == [str(flow.context.execution_branch)]
    assert in_place.pull_request_updates() == [(str(flow.context.execution_branch), _EXISTING_PR, "edit")]


def test_later_resume_after_the_amended_run_dispatches_nothing_and_keeps_the_pull_request(
    monkeypatch: pytest.MonkeyPatch, in_place: InPlaceResume
) -> None:
    flow, harness = in_place.flow, in_place.harness
    execution_branch = str(flow.context.execution_branch)
    assert in_place.run(monkeypatch, "--amend-intent", **_AMENDED_ACCEPTANCE) == 0
    tips_after_amended_run = flow.heads(flow.origin)
    dispatches_of_amended_run = len(flow.agents.calls)

    exit_code = in_place.run(monkeypatch, "--from-stage", "plan", **_AMENDED_ACCEPTANCE)

    assert exit_code == 0
    assert len(flow.agents.calls) == dispatches_of_amended_run
    assert flow.heads(flow.origin) == tips_after_amended_run
    later: FlowContext = harness.captured_runs[-1]["context"]
    later_log = "\n".join(later.logs)
    assert f"revision 2 of the plan on '{flow.plan_branch}' was written after the amendment" in later_log
    assert f"the completed amended run on '{execution_branch}'" in later_log
    assert in_place.pull_request_updates() == [(execution_branch, _EXISTING_PR, "edit")] * 2
    assert load_checkpoint(harness.checkpoint_path).context.superseded_pull_requests == []


def test_goal_amendment_that_narrows_the_scope_is_refused_before_anything_is_written(
    monkeypatch: pytest.MonkeyPatch, in_place: InPlaceResume, capsys: pytest.CaptureFixture[str]
) -> None:
    written_before = in_place.written_state()

    exit_code = in_place.run(monkeypatch, "--amend-intent", goal=_AMENDED_GOAL, out_of_scope=["src/app.py"])

    assert exit_code == 1
    refusal = capsys.readouterr().err
    assert "the amendment changes the replanning field(s) goal and also narrows the scope" in refusal
    assert "out_of_scope adds src/app.py" in refusal
    assert "Nothing was written: no ledger row, no branch and no pull request." in refusal
    assert in_place.written_state() == written_before
    assert (in_place.harness.captured_runs, in_place.flow.agents.calls) == ([], [])


def test_dry_run_of_an_amended_resume_reports_the_decisions_of_the_real_run_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, in_place: InPlaceResume
) -> None:
    flow, harness = in_place.flow, in_place.harness
    execution_branch = str(flow.context.execution_branch)
    written_before = in_place.written_state()

    assert in_place.run(monkeypatch, "--amend-intent", "--dry-run", **_AMENDED_ACCEPTANCE) == 0

    dry_run: FlowContext = harness.captured_runs[0]["context"]
    planned, executed = dry_run.stage_results["plan"].payload, dry_run.stage_results["execute"].payload
    assert (planned["plan_branch"], planned["plan_adoption"]) == (flow.plan_branch, REVISE_IN_PLACE)
    assert (executed["execution_branch"], executed["execution_adoption"]) == (execution_branch, "continue")
    dry_run_log = "\n".join(dry_run.logs)
    assert f"the plan on '{flow.plan_branch}' (revision 1) predates the amendment" in dry_run_log
    assert f"execution continues on the existing branch '{execution_branch}'" in dry_run_log
    assert in_place.written_state() == written_before
    assert flow.agents.calls == []

    assert in_place.run(monkeypatch, "--amend-intent", **_AMENDED_ACCEPTANCE) == 0

    assert (flow.agents.revised_branches, flow.agents.continued_branches) == ([flow.plan_branch], [execution_branch])
    assert (flow.plan_branches(flow.origin), flow.revisions()) == ({flow.plan_branch}, [1, 2])
    assert flow.execution_branches(flow.origin) == {execution_branch}


def test_a_resumed_review_keeps_the_dependencies_block_of_the_pull_request(
    monkeypatch: pytest.MonkeyPatch, review_resume_harness: ReviewResumeHarness
) -> None:
    block = "<!-- dependencies:start -->\n## Dependencies\n\n- Blocked by: #1\n<!-- dependencies:end -->"
    replaced = review_resume_harness.github
    github = StoredPullRequestGitHub(
        stored_body=f"Old text.\n\n{block}\n",
        standing_view=replaced.standing_view,
        checks=replaced.checks,
        head_sha=replaced.head_sha,
        repo_dir=replaced.repo_dir,
    )
    review_resume_harness.github = github
    checkpoint = review_resume_harness.checkpoint_path

    exit_code = _run_flow_cli(
        monkeypatch,
        ["holon", "flow", review_resume_harness.amended_intent_file, "--checkpoint", checkpoint, "--amend-intent"],
    )

    assert exit_code == 0
    assert "Old text." not in github.stored_body and "## Summary" in github.stored_body
    assert github.stored_body.endswith(f"\n\n{block}\n")
