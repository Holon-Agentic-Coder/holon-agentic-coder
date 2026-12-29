from __future__ import annotations

from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, StageStatus, pipeline, worktree_edit_backup
from sandbox_executor.flow.pipeline import PipelineEngine
from sandbox_executor.flow.review.resolver_partial_edits import _PartialEditsError
from sandbox_executor.flow.worktree_edit_backup import _back_up_uncommitted_worktree_edits

from tests.flow.helpers import _git
from tests.flow.sync_boundary_repos import APP, CLEAN_TARGET_MOVE, sync_work
from tests.flow.test_engine_ledger_rows_before_sync import (
    ENGINE_BASE,
    FRAGMENT,
    OTHER,
    ROUTING_ROW,
    _append,
    _context,
    _status,
)

UNTRACKED = "src/written by hand.py"
HAND_EDIT = "z = 'edited by hand'\n"
HAND_EDITED_PATHS = (APP, OTHER, UNTRACKED)
FINDING = "Warning: uncommitted changes were found in the worktree before the resumed stage 'review'"
NOT_SAVED = "no copy of them could be saved"
UNREADABLE = "Warning: the uncommitted changes in the worktree could not be read before the resumed stage"
SYNC_STOPPED_THE_RUN = "the flow-start target sync stopped the run"


@pytest.fixture
def work(tmp_path_factory: pytest.TempPathFactory, tmp_path: Path) -> Path:
    repository = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), ENGINE_BASE)
    assert _status(repository) == []
    return repository


def _patches(work: Path) -> list[Path]:
    git_dir = Path(_git(work, "rev-parse", "--absolute-git-dir"))
    return sorted(git_dir.rglob("*.patch"))


def _repository_state(work: Path) -> tuple[list[str], str, str, str]:
    index_entries = _git(work, "ls-files", "--stage")
    return _status(work), index_entries, _git(work, "for-each-ref"), _git(work, "stash", "list")


def test_the_backup_changes_no_file_index_entry_or_ref_and_its_patch_restores_every_edit(work: Path) -> None:
    (work / APP).write_text("x = 'unstaged'\n", encoding="utf-8")
    (work / OTHER).write_text("z = 'staged'\n", encoding="utf-8")
    _git(work, "add", "--", OTHER)
    _append(work, UNTRACKED, HAND_EDIT)
    _append(work, FRAGMENT, ROUTING_ROW)
    edited_bytes = {rel: (work / rel).read_bytes() for rel in HAND_EDITED_PATHS}
    state_before = _repository_state(work)
    context = _context(work)

    _back_up_uncommitted_worktree_edits(context, FlowStage.REVIEW)

    assert _repository_state(work) == state_before
    assert {rel: (work / rel).read_bytes() for rel in HAND_EDITED_PATHS} == edited_bytes
    (patch,) = _patches(work)
    (finding_line,) = context.logs
    assert FINDING in finding_line
    assert all(rel in finding_line for rel in HAND_EDITED_PATHS)
    assert FRAGMENT not in finding_line
    assert f"`git apply {patch}`" in finding_line
    _git(work, "reset", "--hard")
    _git(work, "clean", "-fd")
    assert _status(work) == []
    _git(work, "apply", str(patch))
    assert {rel: (work / rel).read_bytes() for rel in HAND_EDITED_PATHS} == edited_bytes


@pytest.mark.parametrize(
    ("uncommitted", "dry_run", "resumed_from"),
    [
        pytest.param({}, False, FlowStage.REVIEW, id="clean worktree"),
        pytest.param({FRAGMENT: ROUTING_ROW}, False, FlowStage.REVIEW, id="only a pending ledger row"),
        pytest.param({OTHER: HAND_EDIT}, True, FlowStage.REVIEW, id="dry run"),
        pytest.param({OTHER: HAND_EDIT}, False, None, id="fresh run"),
    ],
)
def test_nothing_is_saved_or_logged(
    work: Path, uncommitted: dict[str, str], dry_run: bool, resumed_from: FlowStage | None
) -> None:
    for rel, text in uncommitted.items():
        _append(work, rel, text)
    state_before = _repository_state(work)
    context = _context(work, dry_run=dry_run)

    _back_up_uncommitted_worktree_edits(context, resumed_from)

    assert context.logs == []
    assert _patches(work) == []
    assert _repository_state(work) == state_before


def test_a_missing_worktree_is_left_to_the_run_guards(tmp_path: Path) -> None:
    worktree = tmp_path / "no-checkout"
    context = _context(worktree)

    _back_up_uncommitted_worktree_edits(context, FlowStage.REVIEW)

    assert context.logs == []
    assert not worktree.exists()


def test_an_unreadable_worktree_logs_the_reason_and_lets_the_run_continue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # why: a temporary directory placed inside some checkout would otherwise be read as that checkout
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    worktree = tmp_path / "no-checkout"
    worktree.mkdir()
    context = _context(worktree)

    _back_up_uncommitted_worktree_edits(context, FlowStage.REVIEW)

    (unreadable_line,) = context.logs
    assert f"{UNREADABLE} 'review' (git status failed: " in unreadable_line
    assert "no copy of them was saved. The run continues." in unreadable_line
    assert list(worktree.iterdir()) == []


@pytest.mark.parametrize(
    "save_failure",
    [
        pytest.param(_PartialEditsError("git update-index failed: is a nested repository"), id="saver error"),
        pytest.param(OSError("No space left on device"), id="operating system error"),
    ],
)
def test_a_failed_save_names_the_files_and_the_reason_and_lets_the_run_continue(
    work: Path, monkeypatch: pytest.MonkeyPatch, save_failure: Exception
) -> None:
    _append(work, OTHER, HAND_EDIT)
    context = _context(work)

    def refuse_to_save(*_args: object) -> None:
        raise save_failure

    monkeypatch.setattr(worktree_edit_backup, "_save_partial_edits", refuse_to_save)

    _back_up_uncommitted_worktree_edits(context, FlowStage.REVIEW)

    (finding_line,) = context.logs
    assert f"{FINDING} ({OTHER})" in finding_line
    assert f"{NOT_SAVED} ({save_failure}). The run continues." in finding_line
    assert _status(work) == [f" M {OTHER}"]
    assert _patches(work) == []


def test_a_resumed_review_run_saves_the_hand_edit_before_the_flow_start_sync(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _append(work, OTHER, HAND_EDIT)
    hand_edited_bytes = (work / OTHER).read_bytes()
    head_commit = _git(work, "rev-parse", "--short", "HEAD")
    context = _context(work)
    engine = PipelineEngine(context, from_stage="review")
    patches_at_the_sync: list[Path] = []

    def flow_start_sync_that_discards_the_hand_edit(_flow_context: FlowContext, stage: FlowStage, _boundary: object):
        patches_at_the_sync.extend(_patches(work))
        _git(work, "checkout", "--", OTHER)
        return StageResult(stage=stage, status=StageStatus.FAILED, error=SYNC_STOPPED_THE_RUN)

    monkeypatch.setattr(pipeline, "at_stage_boundary", flow_start_sync_that_discards_the_hand_edit)
    monkeypatch.setattr(pipeline, "validate_stage_ledger", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(engine, "save_checkpoint", lambda *_args, **_kwargs: None)

    results = engine.run()

    assert results[FlowStage.REVIEW.value].error == SYNC_STOPPED_THE_RUN
    (patch,) = patches_at_the_sync
    (finding_line,) = [line for line in context.logs if FINDING in line]
    assert f"({OTHER})" in finding_line
    assert f"`git apply {patch}` restores it on commit {head_commit}" in finding_line
    assert _status(work) == []
    _git(work, "apply", str(patch))
    assert (work / OTHER).read_bytes() == hand_edited_bytes
