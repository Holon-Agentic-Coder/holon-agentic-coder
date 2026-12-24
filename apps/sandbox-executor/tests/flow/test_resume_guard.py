import json
import subprocess
from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext, FlowStage
from sandbox_executor.flow.checkpoint import save_checkpoint
from sandbox_executor.flow.resume_guard import REQUIRED_BRANCH, _resume_context_error, _resume_sync_request
from sandbox_executor.flow.target_sync_merge import SYNC_MERGE_PREFIX, merge_in_progress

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


def _stale_flow_worktree(tmp_path: Path) -> Path:
    _, work = build_flow_repos(tmp_path, {"app.py": "one\n"})
    resolver = tmp_path / "resolver"
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(resolver), FLOW_BRANCH], cwd=work, check=True)
    (resolver / "app.py").write_text("two\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-qam", "resolver fix"], cwd=resolver, check=True)
    resolver_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=resolver, capture_output=True, text=True, check=True
    ).stdout.strip()
    subprocess.run(["git", "update-ref", f"refs/heads/{FLOW_BRANCH}", resolver_commit], cwd=work, check=True)
    return work


def _porcelain(work: Path) -> str:
    return subprocess.run(
        ["git", "status", "--porcelain=v2", "--untracked-files=all"], cwd=work, capture_output=True, text=True
    ).stdout


def test_a_resume_brings_a_stale_flow_worktree_to_its_head(tmp_path):
    work = _stale_flow_worktree(tmp_path)
    assert _porcelain(work) != ""

    assert _resume_error(work, FlowStage.REVIEW, **ALL_BRANCHES) is None
    assert _porcelain(work) == ""
    assert (work / "app.py").read_text(encoding="utf-8") == "two\n"


def test_a_resume_leaves_a_stale_flow_worktree_with_a_further_edit_untouched(tmp_path):
    work = _stale_flow_worktree(tmp_path)
    (work / "app.py").write_text("operator edit\n", encoding="utf-8")
    before = _porcelain(work)

    assert _resume_error(work, FlowStage.REVIEW, **ALL_BRANCHES) is None
    assert _porcelain(work) == before
    assert (work / "app.py").read_text(encoding="utf-8") == "operator edit\n"
