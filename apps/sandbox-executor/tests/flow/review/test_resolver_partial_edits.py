from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.cli.commands import _flow_amend_in_place
from sandbox_executor.flow import FlowContext, FlowStage, worktree_edit_backup
from sandbox_executor.flow.review import carried_findings, loop_resolver_step, resolver_partial_edits
from sandbox_executor.flow.review.carried_findings import CarriedPass
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _git
from tests.flow.review.test_loop_state import _finding_row
from tests.review_flow_repo import LEDGER, append_row, flow_worktree_copy
from tests.review_loop_stubs import EXEC_TARGET

FAILURE = "resolver container exited 125: unexpected EOF"
FAILED_OUTCOME = ResolverOutcome(head_sha="", pushed=False, error=FAILURE)
KILLED_TURN = "Resolver container exited with code -6 and produced no resolver result"
BINARY = "assets/blob.bin"
DELETED = "docs/gone.md"
PENDING_ROW = "holon-knowledge/ledger/pending/executions/E-review.jsonl"
LEFTOVER_ONE = "holon-knowledge/kb/failure_modes/KB-failure-001.json"
LEFTOVER_TWO = "holon-knowledge/kb/failure_modes/KB-failure-abc_2.json"
LEFTOVER_OTHER_NAME = "holon-knowledge/kb/failure_modes/notes.json"
TRACKED_LEFTOVER_MODIFIED = "holon-knowledge/kb/failure_modes/KB-failure-tracked-mod.json"
TRACKED_LEFTOVER_DELETED = "holon-knowledge/kb/failure_modes/KB-failure-tracked-del.json"
STAGED_LEFTOVER_NEW = "holon-knowledge/kb/failure_modes/KB-failure-staged-new.json"
LEFTOVERS = (LEFTOVER_ONE, LEFTOVER_TWO)
RESOLVER_PATHS = (
    "src/app.py",
    DELETED,
    BINARY,
    "src/staged_new.py",
    "src/with space.txt",
    "pkg/nested/deep/new.txt",
)


@pytest.fixture
def work(tmp_path, tmp_path_factory) -> Path:
    _, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    (work / "assets").mkdir()
    (work / BINARY).write_bytes(b"\x00\x01binary\xff\n")
    (work / "docs").mkdir()
    (work / DELETED).write_text("to be deleted\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "seed")
    return work


def _edit_like_a_resolver(work: Path) -> None:
    (work / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
    _git(work, "add", "src/app.py")
    (work / "src" / "app.py").write_text("x = 3\n", encoding="utf-8")
    (work / DELETED).unlink()
    (work / BINARY).write_bytes(b"\x80\x00changed\xfe\xff")
    (work / "src" / "staged_new.py").write_text("y = 1\n", encoding="utf-8")
    _git(work, "add", "src/staged_new.py")
    (work / "src" / "with space.txt").write_text("spaced\n", encoding="utf-8")
    (work / "pkg" / "nested" / "deep").mkdir(parents=True)
    (work / "pkg" / "nested" / "deep" / "new.txt").write_text("new\n", encoding="utf-8")


def _snapshot(work: Path, paths: tuple[str, ...] = RESOLVER_PATHS) -> dict[str, bytes | None]:
    return {path: (work / path).read_bytes() if (work / path).exists() else None for path in paths}


def _partial_dir(work: Path) -> Path:
    return Path(_git(work, "rev-parse", "--absolute-git-dir")) / "holon-resolver-partial"


def _patches(work: Path) -> list[Path]:
    partial = _partial_dir(work)
    return sorted(partial.glob("*.patch")) if partial.is_dir() else []


def _preserve(work: Path, outcome: ResolverOutcome) -> tuple[ResolverOutcome, FlowContext]:
    context = FlowContext(repo_dir=str(work), execution_branch=EXEC_TARGET)
    return resolver_partial_edits._preserve_partial_resolver_edits(context, 3, outcome), context


def test_partial_edits_are_saved_as_one_patch_and_restored_to_head(work):
    _edit_like_a_resolver(work)
    edited = _snapshot(work)

    outcome, context = _preserve(work, FAILED_OUTCOME)

    [patch] = _patches(work)
    assert patch.name.startswith("iter-3-")
    assert patch.parent == _partial_dir(work)
    assert _git(work, "status", "--porcelain", "--untracked-files=all") == ""
    assert not (work / "pkg").exists()
    assert outcome.error == (
        f"partial resolver edits to {len(RESOLVER_PATHS)} file(s) saved at {patch} (git apply restores them); {FAILURE}"
    )
    saved_lines = [line for line in context.logs if "Saved partial resolver edits" in line]
    assert len(saved_lines) == 1
    assert saved_lines[0].endswith(f"to {len(RESOLVER_PATHS)} file(s) at {patch}; restored them to HEAD.")
    _git(work, "apply", str(patch))
    assert _snapshot(work) == edited


def test_a_killed_turn_patch_survives_git_clean_and_hard_reset(work):
    _edit_like_a_resolver(work)
    edited = _snapshot(work)

    outcome, _ = _preserve(work, ResolverOutcome(head_sha="", pushed=False, error=KILLED_TURN))

    _git(work, "clean", "-fdx")
    _git(work, "reset", "--hard", "HEAD")

    [patch] = _patches(work)
    assert patch.parent == _partial_dir(work)
    assert outcome.error is not None and outcome.error.endswith(KILLED_TURN)
    assert _git(work, "status", "--porcelain", "--untracked-files=all") == ""
    _git(work, "apply", str(patch))
    assert _snapshot(work) == edited


def test_the_patch_path_is_logged_and_named_in_the_error_before_the_stage_returns(work):
    _edit_like_a_resolver(work)

    outcome, context = _preserve(work, ResolverOutcome(head_sha="", pushed=False, error=KILLED_TURN))

    [patch] = _patches(work)
    assert outcome.error is not None and str(patch) in outcome.error
    saved_lines = [line for line in context.logs if "Saved partial resolver edits" in line]
    assert len(saved_lines) == 1 and str(patch) in saved_lines[0]


def test_a_linked_worktree_keeps_the_patch_in_its_own_git_dir(work, tmp_path):
    linked = tmp_path / "linked"
    _git(work, "worktree", "add", "-q", "-b", "linked", str(linked))
    (linked / "src" / "app.py").write_text("x = 9\n", encoding="utf-8")

    outcome, _ = _preserve(linked, FAILED_OUTCOME)

    [patch] = _patches(linked)
    assert patch.parent.parent == work / ".git" / "worktrees" / "linked"
    assert outcome.error is not None and str(patch) in outcome.error
    assert _git(linked, "status", "--porcelain", "--untracked-files=all") == ""


def test_the_real_index_is_untouched_while_the_patch_is_built(work, monkeypatch):
    _edit_like_a_resolver(work)
    index = Path(_git(work, "rev-parse", "--absolute-git-dir")) / "index"
    index_before, staged_before = index.read_bytes(), _git(work, "diff", "--cached", "--name-only")
    restored: list[Any] = []
    monkeypatch.setattr(resolver_partial_edits, "_restore_paths_to_head", lambda *args: restored.append(args))

    _preserve(work, FAILED_OUTCOME)

    assert len(restored) == 1
    assert index.read_bytes() == index_before
    assert _git(work, "diff", "--cached", "--name-only") == staged_before
    assert sorted(p.name for p in _partial_dir(work).iterdir() if not p.name.endswith(".patch")) == []


def _write_ledger_rows(work: Path) -> dict[str, bytes | None]:
    append_row(work, {"execution_id": "E-review"})
    append_row(work, {"execution_id": "E-review"}, PENDING_ROW)
    return _snapshot(work, (LEDGER, PENDING_ROW))


def test_ledger_rows_alone_leave_the_outcome_and_the_worktree_as_they_were(work):
    rows = _write_ledger_rows(work)

    outcome, _ = _preserve(work, FAILED_OUTCOME)

    assert outcome is FAILED_OUTCOME
    assert _snapshot(work, (LEDGER, PENDING_ROW)) == rows
    assert _patches(work) == []


def test_ledger_rows_stay_while_resolver_edits_are_saved(work):
    rows = _write_ledger_rows(work)
    _edit_like_a_resolver(work)

    _preserve(work, FAILED_OUTCOME)

    [patch] = _patches(work)
    assert "holon-knowledge/ledger" not in patch.read_text(encoding="utf-8", errors="replace")
    assert _snapshot(work, (LEDGER, PENDING_ROW)) == rows
    assert sorted(_git(work, "ls-files", "--modified", "--others", "--exclude-standard").splitlines()) == [
        LEDGER,
        PENDING_ROW,
    ]


def test_a_successful_pass_and_a_clean_failed_pass_change_nothing(work):
    succeeded = ResolverOutcome(head_sha="", pushed=True)
    (work / "src" / "app.py").write_text("x = 5\n", encoding="utf-8")
    assert _preserve(work, succeeded)[0] is succeeded
    assert (work / "src" / "app.py").read_text(encoding="utf-8") == "x = 5\n"
    _git(work, "checkout", "-q", "--", "src/app.py")

    assert _preserve(work, FAILED_OUTCOME)[0] is FAILED_OUTCOME
    assert _patches(work) == []


def test_an_unwritable_patch_directory_leaves_the_worktree_as_it_was(work):
    _edit_like_a_resolver(work)
    edited, status = _snapshot(work), _git(work, "status", "--porcelain", "--untracked-files=all")
    _partial_dir(work).write_text("not a directory\n", encoding="utf-8")

    outcome, context = _preserve(work, FAILED_OUTCOME)

    assert outcome is FAILED_OUTCOME
    assert _snapshot(work) == edited and _git(work, "status", "--porcelain", "--untracked-files=all") == status
    assert any("Could not save partial resolver edits" in line for line in context.logs)


def test_a_saved_patch_is_recorded_in_the_review_state(work):
    _edit_like_a_resolver(work)

    _, context = _preserve(work, FAILED_OUTCOME)

    [patch] = _patches(work)
    assert context.review_state == {"saved_resolver_fix": str(patch)}
    assert resolver_partial_edits._saved_fix_record(context) == str(patch)


def test_a_second_failure_replaces_the_record_and_keeps_the_older_patch(work):
    context = FlowContext(repo_dir=str(work), execution_branch=EXEC_TARGET)
    (work / "src" / "app.py").write_text("x = 7\n", encoding="utf-8")
    resolver_partial_edits._preserve_partial_resolver_edits(context, 3, FAILED_OUTCOME)
    [older] = _patches(work)
    (work / "src" / "app.py").write_text("x = 8\n", encoding="utf-8")

    resolver_partial_edits._preserve_partial_resolver_edits(context, 4, FAILED_OUTCOME)

    [newer] = [patch for patch in _patches(work) if patch != older]
    assert newer.name.startswith("iter-4-")
    assert resolver_partial_edits._saved_fix_record(context) == str(newer)
    assert older.is_file() and "x = 7" in older.read_text(encoding="utf-8")


def test_a_pass_without_a_saved_patch_records_nothing(work):
    (work / "src" / "app.py").write_text("x = 5\n", encoding="utf-8")
    _, succeeded = _preserve(work, ResolverOutcome(head_sha="", pushed=True))
    _git(work, "checkout", "-q", "--", "src/app.py")
    _, clean_failure = _preserve(work, FAILED_OUTCOME)

    assert succeeded.review_state == {} and clean_failure.review_state == {}
    assert resolver_partial_edits._saved_fix_record(clean_failure) == ""


def test_the_record_survives_the_checkpoint_form_of_the_context(work):
    _edit_like_a_resolver(work)
    _, context = _preserve(work, FAILED_OUTCOME)
    [patch] = _patches(work)

    resumed = FlowContext.from_dict(json.loads(json.dumps(context.to_dict())))

    assert resolver_partial_edits._saved_fix_record(resumed) == str(patch)
    resolver_partial_edits._forget_saved_fix(resumed)
    assert resolver_partial_edits._saved_fix_record(resumed) == ""
    assert "saved_resolver_fix" not in resumed.review_state
    resolver_partial_edits._forget_saved_fix(resumed)
    assert patch.is_file()


def test_a_record_of_another_type_reads_as_no_record(work):
    context = FlowContext(repo_dir=str(work), execution_branch=EXEC_TARGET)
    context.review_state["saved_resolver_fix"] = ["not", "a", "path"]

    assert resolver_partial_edits._saved_fix_record(context) == ""


def test_a_context_without_a_review_state_still_gets_its_patch_saved(work):
    _edit_like_a_resolver(work)
    logs: list[str] = []
    bare: Any = SimpleNamespace(repo_dir=str(work), log=logs.append)

    outcome = resolver_partial_edits._preserve_partial_resolver_edits(bare, 3, FAILED_OUTCOME)

    [patch] = _patches(work)
    assert outcome.error is not None and str(patch) in outcome.error
    assert _git(work, "status", "--porcelain", "--untracked-files=all") == ""
    assert not hasattr(bare, "review_state")


def _fake_resolver_pass(work: Path, head: str, error: str = FAILURE) -> Any:
    def _pass(*_args: Any) -> ResolverOutcome:
        _edit_like_a_resolver(work)
        return ResolverOutcome(head_sha=head, pushed=False, error=error)

    return _pass


def _drive_resolver_step(
    work: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool, error: str = FAILURE
) -> tuple[Any, Any]:
    head = _git(work, "rev-parse", "HEAD")
    context = FlowContext(repo_dir=str(work), execution_branch=EXEC_TARGET)
    monkeypatch.setattr(loop_resolver_step, "_collect_resolver_findings", lambda *_args: [_finding_row()])
    monkeypatch.setattr(loop_resolver_step, "_invoke_resolver_pass", _fake_resolver_pass(work, head, error))
    monkeypatch.setattr(loop_resolver_step, "_record_rejected_attempt", lambda *_args: None)
    rt: Any = SimpleNamespace(
        resolver_enabled=True,
        effective_dry_run=dry_run,
        repo_dir=str(work),
        context=context,
        run_resolver_fn=None,
        ci_seams=None,
        exec_file="",
        review_target=EXEC_TARGET,
    )
    state = _ReviewLoopState.create(1, 5, False)
    state.resolved_target = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=head)
    adjudication: Any = None
    assert loop_resolver_step._run_resolver_step(rt, state, adjudication, False, lambda *_args: "k") is False
    return state, context


def test_a_failed_loop_resolver_pass_names_the_patch_in_the_halt(work, monkeypatch):
    state, context = _drive_resolver_step(work, monkeypatch, dry_run=False)

    [patch] = _patches(work)
    assert state.resolver_error.startswith(f"partial resolver edits to {len(RESOLVER_PATHS)} file(s) saved at {patch}")
    assert any("resolver failed: partial resolver edits" in line and str(patch) in line for line in context.logs)
    assert _git(work, "status", "--porcelain", "--untracked-files=all") == ""


def test_a_pass_killed_in_the_loop_step_keeps_the_edits_after_git_clean(work, monkeypatch):
    state, _ = _drive_resolver_step(work, monkeypatch, dry_run=False, error=KILLED_TURN)

    _git(work, "clean", "-fdx")

    [patch] = _patches(work)
    assert _git(work, "status", "--porcelain", "--untracked-files=all") == ""
    assert patch.is_file() and patch.stat().st_size > 0
    assert state.resolver_error is not None and str(patch) in state.resolver_error
    assert state.resolver_error.endswith(KILLED_TURN)


def _carried_pass(work: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool) -> CarriedPass:
    head = _git(work, "rev-parse", "HEAD")
    monkeypatch.setattr(carried_findings, "_invoke_resolver_pass", _fake_resolver_pass(work, head))
    context = FlowContext(repo_dir=str(work), execution_branch=EXEC_TARGET, dry_run=dry_run)
    target = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=head)
    recorder: Any = SimpleNamespace()
    return CarriedPass(context=context, target=target, iteration=2, run_resolver_fn=None, recorder=recorder)


def test_a_failed_carried_resolver_pass_saves_the_patch(work, monkeypatch):
    run = _carried_pass(work, monkeypatch, dry_run=False)

    outcome, remaining, pending = carried_findings.resolve_carried_first([_finding_row()], {}, run)

    [patch] = _patches(work)
    assert patch.name.startswith("iter-2-")
    assert outcome.error is not None and outcome.error.endswith(FAILURE) and str(patch) in outcome.error
    assert [row.id for row in remaining] == ["FIND-001"] and pending == ()
    assert _git(work, "status", "--porcelain", "--untracked-files=all") == ""


def test_a_dry_run_loop_pass_keeps_the_edits_in_place(work, monkeypatch):
    state, context = _drive_resolver_step(work, monkeypatch, dry_run=True)

    assert state.resolver_error == FAILURE
    assert (work / BINARY).read_bytes() == b"\x80\x00changed\xfe\xff"
    assert _patches(work) == []
    assert "saved_resolver_fix" not in context.review_state


def test_a_dry_run_carried_pass_keeps_the_edits_in_place(work, monkeypatch):
    run = _carried_pass(work, monkeypatch, dry_run=True)

    outcome, _, _ = carried_findings.resolve_carried_first([_finding_row()], {}, run)

    assert outcome.error == FAILURE
    assert (work / BINARY).read_bytes() == b"\x80\x00changed\xfe\xff"
    assert _patches(work) == []
    assert "saved_resolver_fix" not in run.context.review_state


def _write_leftovers(work: Path) -> dict[str, bytes | None]:
    folder = work / "holon-knowledge" / "kb" / "failure_modes"
    folder.mkdir(parents=True, exist_ok=True)
    (work / LEFTOVER_ONE).write_bytes(b'{"id": "KB-failure-001", "kind": "untracked"}\n')
    (work / LEFTOVER_TWO).write_bytes(b'{"id": "KB-failure-abc_2", "bytes": [1, 2, 3]}\n')
    return _snapshot(work, LEFTOVERS)


def test_untracked_leftovers_stay_unchanged_and_out_of_patch_with_resolver_edits(work):
    leftovers = _write_leftovers(work)
    _edit_like_a_resolver(work)
    (work / LEFTOVER_OTHER_NAME).write_text('{"note": "resolver"}\n', encoding="utf-8")
    expected_paths = (*RESOLVER_PATHS, LEFTOVER_OTHER_NAME)
    edited = _snapshot(work, expected_paths)

    outcome, context = _preserve(work, FAILED_OUTCOME)

    [patch] = _patches(work)
    patch_text = patch.read_text(encoding="utf-8", errors="replace")
    assert LEFTOVER_ONE not in patch_text and LEFTOVER_TWO not in patch_text
    assert LEFTOVER_OTHER_NAME in patch_text
    assert _snapshot(work, LEFTOVERS) == leftovers
    assert (work / "holon-knowledge" / "kb" / "failure_modes").is_dir()
    assert not (work / LEFTOVER_OTHER_NAME).exists()
    assert _git(work, "status", "--porcelain", "--untracked-files=all").splitlines() == [
        f"?? {LEFTOVER_ONE}",
        f"?? {LEFTOVER_TWO}",
    ]
    assert outcome.error == (
        f"partial resolver edits to {len(expected_paths)} file(s) saved at {patch} "
        f"(git apply restores them); {FAILURE}"
    )
    saved_lines = [line for line in context.logs if "Saved partial resolver edits" in line]
    assert len(saved_lines) == 1
    assert saved_lines[0].endswith(f"to {len(expected_paths)} file(s) at {patch}; restored them to HEAD.")
    _git(work, "apply", str(patch))
    assert _snapshot(work, expected_paths) == edited
    assert _snapshot(work, LEFTOVERS) == leftovers


@pytest.mark.parametrize("with_ledger", [False, True])
def test_untracked_leftovers_alone_write_no_patch_and_keep_outcome(work, with_ledger):
    leftovers = _write_leftovers(work)
    ledger_rows = _write_ledger_rows(work) if with_ledger else None

    outcome, context = _preserve(work, FAILED_OUTCOME)

    assert outcome is FAILED_OUTCOME
    assert _patches(work) == []
    assert context.review_state == {}
    assert resolver_partial_edits._saved_fix_record(context) == ""
    assert not any("could not" in line.lower() for line in context.logs)
    assert _snapshot(work, LEFTOVERS) == leftovers
    if ledger_rows is not None:
        assert _snapshot(work, (LEDGER, PENDING_ROW)) == ledger_rows


def test_tracked_staged_and_other_named_failure_mode_files_stay_in_patch(work):
    folder = work / "holon-knowledge" / "kb" / "failure_modes"
    folder.mkdir(parents=True, exist_ok=True)
    (work / TRACKED_LEFTOVER_MODIFIED).write_text('{"v": 1}\n', encoding="utf-8")
    (work / TRACKED_LEFTOVER_DELETED).write_text('{"v": 1}\n', encoding="utf-8")
    _git(work, "add", TRACKED_LEFTOVER_MODIFIED, TRACKED_LEFTOVER_DELETED)
    _git(work, "commit", "-q", "-m", "track failure mode files")

    leftovers = _write_leftovers(work)
    (work / TRACKED_LEFTOVER_MODIFIED).write_text('{"v": 2}\n', encoding="utf-8")
    (work / TRACKED_LEFTOVER_DELETED).unlink()
    (work / STAGED_LEFTOVER_NEW).write_text('{"v": "staged"}\n', encoding="utf-8")
    _git(work, "add", STAGED_LEFTOVER_NEW)
    (work / LEFTOVER_OTHER_NAME).write_text('{"v": "other"}\n', encoding="utf-8")
    saved_paths = (
        TRACKED_LEFTOVER_MODIFIED,
        TRACKED_LEFTOVER_DELETED,
        STAGED_LEFTOVER_NEW,
        LEFTOVER_OTHER_NAME,
    )
    edited = _snapshot(work, saved_paths)

    outcome, context = _preserve(work, FAILED_OUTCOME)

    [patch] = _patches(work)
    patch_text = patch.read_text(encoding="utf-8", errors="replace")
    for included in saved_paths:
        assert included in patch_text
    assert LEFTOVER_ONE not in patch_text and LEFTOVER_TWO not in patch_text
    assert outcome.error == (
        f"partial resolver edits to {len(saved_paths)} file(s) saved at {patch} (git apply restores them); {FAILURE}"
    )
    saved_lines = [line for line in context.logs if "Saved partial resolver edits" in line]
    assert len(saved_lines) == 1
    assert saved_lines[0].endswith(f"to {len(saved_paths)} file(s) at {patch}; restored them to HEAD.")
    assert _snapshot(work, LEFTOVERS) == leftovers
    assert _git(work, "status", "--porcelain", "--untracked-files=all").splitlines() == [
        f"?? {LEFTOVER_ONE}",
        f"?? {LEFTOVER_TWO}",
    ]
    _git(work, "apply", str(patch))
    assert _snapshot(work, saved_paths) == edited
    assert _snapshot(work, LEFTOVERS) == leftovers


@pytest.mark.parametrize("error", [FAILURE, KILLED_TURN])
def test_failed_loop_resolver_pass_preserves_untracked_leftovers(work, monkeypatch, error):
    leftovers = _write_leftovers(work)

    state, _ = _drive_resolver_step(work, monkeypatch, dry_run=False, error=error)

    [patch] = _patches(work)
    patch_text = patch.read_text(encoding="utf-8", errors="replace")
    assert LEFTOVER_ONE not in patch_text and LEFTOVER_TWO not in patch_text
    assert _snapshot(work, LEFTOVERS) == leftovers
    assert state.resolver_error.startswith(f"partial resolver edits to {len(RESOLVER_PATHS)} file(s) saved at {patch}")
    assert state.resolver_error.endswith(error)


def test_failed_carried_resolver_pass_preserves_untracked_leftovers(work, monkeypatch):
    leftovers = _write_leftovers(work)
    run = _carried_pass(work, monkeypatch, dry_run=False)

    outcome, _, _ = carried_findings.resolve_carried_first([_finding_row()], {}, run)

    [patch] = _patches(work)
    patch_text = patch.read_text(encoding="utf-8", errors="replace")
    assert LEFTOVER_ONE not in patch_text and LEFTOVER_TWO not in patch_text
    assert _snapshot(work, LEFTOVERS) == leftovers
    assert outcome.error is not None
    assert outcome.error.startswith(f"partial resolver edits to {len(RESOLVER_PATHS)} file(s) saved at {patch}")


def test_second_failed_pass_keeps_untracked_leftovers_and_updates_record(work):
    leftovers = _write_leftovers(work)
    context = FlowContext(repo_dir=str(work), execution_branch=EXEC_TARGET)
    (work / "src" / "app.py").write_text("x = 10\n", encoding="utf-8")
    resolver_partial_edits._preserve_partial_resolver_edits(context, 3, FAILED_OUTCOME)
    [first_patch] = _patches(work)

    (work / "src" / "app.py").write_text("x = 11\n", encoding="utf-8")
    resolver_partial_edits._preserve_partial_resolver_edits(context, 4, FAILED_OUTCOME)

    [second_patch] = [patch for patch in _patches(work) if patch != first_patch]
    assert _snapshot(work, LEFTOVERS) == leftovers
    assert resolver_partial_edits._saved_fix_record(context) == str(second_patch)
    for patch in (first_patch, second_patch):
        patch_text = patch.read_text(encoding="utf-8", errors="replace")
        assert LEFTOVER_ONE not in patch_text and LEFTOVER_TWO not in patch_text


def test_external_callers_still_see_untracked_leftovers(work):
    _write_leftovers(work)

    assert LEFTOVER_ONE in resolver_partial_edits._uncommitted_resolver_paths(str(work))
    assert LEFTOVER_ONE in _flow_amend_in_place._uncommitted_source_paths(str(work))

    context = FlowContext(repo_dir=str(work), target_worktree=str(work), execution_branch=EXEC_TARGET)
    worktree_edit_backup._back_up_uncommitted_worktree_edits(context, FlowStage.REVIEW)

    [patch] = _patches(work)
    assert LEFTOVER_ONE in patch.read_text(encoding="utf-8", errors="replace")
    assert any(LEFTOVER_ONE in line for line in context.logs)
