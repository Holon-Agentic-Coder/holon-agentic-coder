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


def _make_stale_worktree(work: Path, resolver_dir: Path, new_app_content: str) -> None:
    branch = _git(work, "symbolic-ref", "--short", "HEAD")
    old = _git(work, "rev-parse", branch)
    _git(work, "worktree", "add", "-q", "--detach", str(resolver_dir), branch)
    (resolver_dir / APP).write_text(new_app_content, encoding="utf-8")
    _git(resolver_dir, "add", "-A")
    _git(resolver_dir, "commit", "-qm", "advance branch under flow worktree")
    new = _git(resolver_dir, "rev-parse", "HEAD")
    _git(work, "update-ref", f"refs/heads/{branch}", new, old)
    _git(work, "worktree", "remove", "--force", str(resolver_dir))


def _run_resumed_until_sync(context: FlowContext, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = PipelineEngine(context, from_stage="review")

    def stop_at_sync(_flow_context: FlowContext, stage: FlowStage, _boundary: object) -> StageResult:
        return StageResult(stage=stage, status=StageStatus.FAILED, error=SYNC_STOPPED_THE_RUN)

    monkeypatch.setattr(pipeline, "at_stage_boundary", stop_at_sync)
    monkeypatch.setattr(pipeline, "validate_stage_ledger", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(engine, "save_checkpoint", lambda *_args, **_kwargs: None)
    results = engine.run()
    assert results[FlowStage.REVIEW.value].error == SYNC_STOPPED_THE_RUN


def test_resumed_run_skips_stale_recovery_when_uncommitted_paths_cannot_be_read(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_stale_worktree(work, tmp_path / "resolver", "x = 'branch advance'\n")
    state_before = _repository_state(work)
    app_before = (work / APP).read_bytes()
    context = _context(work)

    def fail_reading(*_args: object) -> tuple[str, ...]:
        raise _PartialEditsError("git status failed: unreadable")

    monkeypatch.setattr(worktree_edit_backup, "_uncommitted_resolver_paths", fail_reading)

    _run_resumed_until_sync(context, monkeypatch)

    assert _repository_state(work) == state_before
    assert (work / APP).read_bytes() == app_before
    assert any(UNREADABLE in line for line in context.logs)
    assert any("skipped stale-worktree recovery" in line and "no copy" in line for line in context.logs)
    assert worktree_edit_backup._BACKUP_FAILED_ATTR not in context.to_dict()


@pytest.mark.parametrize(
    "save_failure",
    [
        pytest.param(_PartialEditsError("git update-index failed"), id="partial-edits-error"),
        pytest.param(OSError("No space left on device"), id="os-error"),
    ],
)
def test_resumed_run_skips_stale_recovery_when_copy_cannot_be_saved(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, save_failure: Exception
) -> None:
    _make_stale_worktree(work, tmp_path / "resolver", "x = 'branch advance'\n")
    state_before = _repository_state(work)
    app_before = (work / APP).read_bytes()
    context = _context(work)

    def fail_saving(*_args: object) -> None:
        raise save_failure

    monkeypatch.setattr(worktree_edit_backup, "_save_partial_edits", fail_saving)

    _run_resumed_until_sync(context, monkeypatch)

    assert _repository_state(work) == state_before
    assert (work / APP).read_bytes() == app_before
    assert any(FINDING in line and NOT_SAVED in line for line in context.logs)
    assert any("skipped stale-worktree recovery" in line and "no copy" in line for line in context.logs)
    assert worktree_edit_backup._BACKUP_FAILED_ATTR not in context.to_dict()


def test_resumed_run_still_recovers_stale_worktree_after_copy_is_saved(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_stale_worktree(work, tmp_path / "resolver", "x = 'branch advance'\n")
    context = _context(work)

    _run_resumed_until_sync(context, monkeypatch)

    assert _status(work) == []
    assert (work / APP).read_text(encoding="utf-8") == "x = 'branch advance'\n"
    assert len(_patches(work)) == 1
    assert any("brought 1 path(s) to HEAD" in line for line in context.logs)


def test_resumed_run_recovers_stale_worktree_with_nothing_to_save_even_after_earlier_backup_failure(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_stale_worktree(work, tmp_path / "resolver", "x = 'branch advance'\n")
    context = _context(work)

    def fail_reading(*_args: object) -> tuple[str, ...]:
        raise _PartialEditsError("transient read error")

    monkeypatch.setattr(worktree_edit_backup, "_uncommitted_resolver_paths", fail_reading)
    _run_resumed_until_sync(context, monkeypatch)
    assert _status(work) != []

    monkeypatch.setattr(worktree_edit_backup, "_uncommitted_resolver_paths", lambda _worktree: ())
    _run_resumed_until_sync(context, monkeypatch)

    assert _status(work) == []
    assert (work / APP).read_text(encoding="utf-8") == "x = 'branch advance'\n"
