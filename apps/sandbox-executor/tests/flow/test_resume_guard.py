import json
import subprocess
from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext, FlowStage
from sandbox_executor.flow.checkpoint import save_checkpoint
from sandbox_executor.flow.resume_guard import REQUIRED_BRANCH, _resume_context_error, _resume_sync_request
from sandbox_executor.flow.target_sync_merge import SYNC_MERGE_PREFIX, merge_in_progress

from tests.flow.helpers import logged_messages
from tests.flow.test_stale_worktree_recovery import BRANCH as STALE_BRANCH
from tests.flow.test_stale_worktree_recovery import build_stale_flow_worktree, worktree_snapshot
from tests.ledger_conflict_repos import FLOW_BRANCH, build_flow_repos, commit_on

ALL_BRANCHES = {
    "intent_branch": "I-1-x/_",
    "plan_branch": "I-1-x/P-2-y/_",
    "execution_branch": "I-1-x/P-2-y/E-3-z/_",
}


def _resume_error(worktree: Path, stage: FlowStage | None, checkpoint: str | None = None, **fields) -> str | None:
    context = FlowContext(target_worktree=str(worktree), intent_data={"slug": "x"}, **fields)
    return _resume_context_error(context, stage, checkpoint)


@pytest.mark.parametrize(
    ("stage", "field"),
    [
        (FlowStage.PLAN, "intent_branch"),
        (FlowStage.EXECUTE, "plan_branch"),
        (FlowStage.REVIEW, "execution_branch"),
        (FlowStage.CALIBRATE, "execution_branch"),
    ],
)
def test_each_resumed_stage_needs_its_branch(tmp_path, stage, field):
    existing_checkpoint = save_checkpoint(FlowContext(target_worktree=str(tmp_path), intent_data={"slug": "x"}))
    assert REQUIRED_BRANCH[stage] == field
    missing = {name: value for name, value in ALL_BRANCHES.items() if name != field}

    error = _resume_error(tmp_path, stage, **missing)

    assert error is not None
    assert f"Cannot resume at stage '{stage.value}'" in error
    assert f"no {field}" in error
    assert existing_checkpoint in error
    assert _resume_error(tmp_path, stage, **ALL_BRANCHES) is None


def test_a_run_from_intent_or_without_from_stage_needs_nothing(tmp_path):
    save_checkpoint(FlowContext(target_worktree=str(tmp_path), intent_data={"slug": "x"}))
    assert _resume_error(tmp_path, FlowStage.INTENT) is None
    assert _resume_error(tmp_path, None) is None


def test_no_existing_checkpoint_means_nothing_to_protect(tmp_path):
    assert _resume_error(tmp_path, FlowStage.REVIEW) is None
    assert _resume_error(tmp_path, FlowStage.REVIEW, str(tmp_path / "absent.json")) is None


def test_an_explicit_checkpoint_path_is_the_one_protected(tmp_path):
    explicit = tmp_path / "elsewhere.json"
    explicit.write_text("{}", encoding="utf-8")

    error = _resume_error(tmp_path, FlowStage.REVIEW, str(explicit))

    assert error is not None
    assert str(explicit) in error


def test_a_review_resume_checks_stage_4_even_when_calibration_is_skipped(tmp_path):
    save_checkpoint(FlowContext(target_worktree=str(tmp_path), intent_data={"slug": "x"}))
    error = _resume_error(tmp_path, FlowStage.REVIEW, skip_calibrate=True)
    assert error is not None
    assert "stage 'review'" in error


def test_a_skipped_calibration_resume_has_no_stage_to_check(tmp_path):
    save_checkpoint(FlowContext(target_worktree=str(tmp_path), intent_data={"slug": "x"}))
    assert _resume_error(tmp_path, FlowStage.CALIBRATE, skip_calibrate=True) is None


def _flow_worktree_midway_through_ledger_only_merge(tmp_path: Path) -> Path:
    ledger = "holon-knowledge/ledger/executions.jsonl"
    base = json.dumps({"execution_id": "E-base"}) + "\n"
    _, work = build_flow_repos(tmp_path, {ledger: base})
    commit_on(work, "main", {ledger: base + json.dumps({"execution_id": "E-main"}) + "\n"}, "target")
    commit_on(work, FLOW_BRANCH, {ledger: base + json.dumps({"execution_id": "E-flow"}) + "\n"}, "flow")
    message = f"{SYNC_MERGE_PREFIX}origin/main"
    subprocess.run(
        ["git", "merge", "--no-ff", "--no-commit", "-m", message, "origin/main"], cwd=work, capture_output=True
    )
    return work


def test_a_resume_adopts_a_target_merge_before_the_guard_passes(tmp_path):
    work = _flow_worktree_midway_through_ledger_only_merge(tmp_path)
    assert merge_in_progress(str(work))

    assert _resume_error(work, FlowStage.REVIEW, **ALL_BRANCHES) is None
    assert not merge_in_progress(str(work))


def test_a_dry_run_resume_reports_the_merge_without_adopting_it(tmp_path):
    work = _flow_worktree_midway_through_ledger_only_merge(tmp_path)

    assert _resume_error(work, FlowStage.REVIEW, dry_run=True, **ALL_BRANCHES) is None
    assert merge_in_progress(str(work))


def test_a_run_from_stage_one_never_adopts(tmp_path):
    work = _flow_worktree_midway_through_ledger_only_merge(tmp_path)

    assert _resume_error(work, None) is None
    assert merge_in_progress(str(work))


def test_an_execution_branch_of_only_placeholders_falls_back_to_the_checked_out_branch(tmp_path):
    work = _flow_worktree_midway_through_ledger_only_merge(tmp_path)
    context = FlowContext(
        target_worktree=str(work), intent_data={"slug": "x"}, **{**ALL_BRANCHES, "execution_branch": "_"}
    )

    request = _resume_sync_request(context, FlowStage.REVIEW)

    assert request is not None and request.execution_id == "E-3-z"


def test_a_resume_refused_for_its_branch_never_adopts_the_merge(tmp_path, monkeypatch):
    save_checkpoint(FlowContext(target_worktree=str(tmp_path), intent_data={"slug": "x"}))
    adopted: list[FlowStage] = []
    monkeypatch.setattr(
        "sandbox_executor.flow.resume_guard.resume_merge_error", lambda _ctx, stage: adopted.append(stage)
    )

    assert _resume_error(tmp_path, FlowStage.REVIEW) is not None
    assert adopted == []
    assert _resume_error(tmp_path, FlowStage.REVIEW, **ALL_BRANCHES) is None
    assert adopted == [FlowStage.REVIEW]


def _stale_resume_context(flow: Path, dry_run: bool = False) -> FlowContext:
    return FlowContext(
        target_worktree=str(flow), intent_data={"slug": "x"}, execution_branch=STALE_BRANCH, dry_run=dry_run
    )


def test_a_resume_brings_a_stale_flow_worktree_to_the_head_of_its_branch(tmp_path):
    repos = build_stale_flow_worktree(tmp_path)
    context = _stale_resume_context(repos.flow)

    assert _resume_context_error(context, FlowStage.REVIEW, None) is None

    assert subprocess.run(["git", "status", "--porcelain"], cwd=repos.flow, capture_output=True, text=True).stdout == ""
    assert any("brought 3 path(s) to the head" in line for line in logged_messages(context))


def test_a_dry_run_resume_reports_a_stale_flow_worktree_and_leaves_it_untouched(tmp_path):
    repos = build_stale_flow_worktree(tmp_path)
    before = worktree_snapshot(repos.flow)
    context = _stale_resume_context(repos.flow, dry_run=True)

    assert _resume_context_error(context, FlowStage.REVIEW, None) is None

    assert worktree_snapshot(repos.flow) == before
    assert any(line.startswith("Dry run: the flow worktree index is stale") for line in logged_messages(context))


def test_a_refused_stale_state_is_not_a_resume_error_and_stays_untouched(tmp_path):
    repos = build_stale_flow_worktree(tmp_path)
    (repos.flow / "app.py").write_text("print('operator')\n", encoding="utf-8")
    before = worktree_snapshot(repos.flow)
    context = _stale_resume_context(repos.flow)

    assert _resume_context_error(context, FlowStage.REVIEW, None) is None

    assert worktree_snapshot(repos.flow) == before
    assert any("left untouched" in line and "app.py" in line for line in logged_messages(context))
