from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext, FlowStage, StageResult, at_stage_boundary
from sandbox_executor.flow.host_remote import HostRemoteError
from sandbox_executor.flow.review_resume_salvage import _SALVAGE_MESSAGE, _salvage_resolver_leftovers
from sandbox_executor.flow.stages.touch_set_guard import _resolver_commit_touch_set_refusal
from sandbox_executor.flow.target_sync_hooks import consume_target_merge_notice
from sandbox_executor.flow.target_sync_result import SyncBoundary
from sandbox_executor.ledger import read_merged_rows_at_ref

from tests.flow.helpers import _git
from tests.flow.sync_boundary_repos import (
    APP,
    BASE,
    CLEAN_TARGET_MOVE,
    LEDGER,
    assert_commit_changes,
    assert_flow_branch_pushed,
    sync_work,
)
from tests.ledger_conflict_repos import FLOW_BRANCH

NEW = "src/new.py"
OTHER = "src/other.py"
RENAMED = "src/renamed.py"
SCRATCH = "notes/scratch.txt"
ODD_NAMED = "src/odd => src/new.py"
PLANS = "holon-knowledge/ledger/plans.jsonl"
PLAN_BRANCH = "I-1-x/P-2-y/_"
INTENT_BRANCH = "I-1-x/_"
PLAN_ROW = json.dumps({"plan_id": "P-2-y", "intent_branch": INTENT_BRANCH, "touch_set": [APP, NEW]}) + "\n"
SCOPED_BASE = {**BASE, OTHER: "z = 0\n"}
PLANNED_BASE = {**SCOPED_BASE, PLANS: PLAN_ROW}
DIRTY_TREE_REFUSAL = "the worktree has uncommitted tracked changes; commit them before the target sync"
PUSH_REJECTION = HostRemoteError("push", FLOW_BRANCH, "origin", "rejected")

Edit = Callable[[Path], None]


def _review_context(work: Path, scope: tuple[str, ...] = (APP, NEW), **flags: bool) -> FlowContext:
    intent_data: dict[str, object] = {"intent_id": "I-1", "slug": "x", "target_branch": "main"}
    if scope:
        intent_data["scope"] = list(scope)
    return FlowContext(
        target_worktree=str(work),
        intent_data=intent_data,
        intent_branch=INTENT_BRANCH,
        plan_branch=PLAN_BRANCH,
        execution_branch=FLOW_BRANCH,
        agent="claude-agent",
        model="claude-opus-5-5",
        token_reduce=False,
        **flags,
    )


def _write(work: Path, rel: str, text: str) -> None:
    path = work / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _edit_app_and_add_new_file(work: Path) -> None:
    _write(work, APP, "x = 1\n")
    _write(work, NEW, "n = 1\n")


def _edit_app_and_other(work: Path) -> None:
    _write(work, APP, "x = 1\n")
    _write(work, OTHER, "z = 1\n")


def _edit_app_and_ledger(work: Path) -> None:
    _write(work, APP, "x = 1\n")
    _write(work, LEDGER, BASE[LEDGER] + json.dumps({"execution_id": "E-halted"}) + "\n")


def _edit_app_and_add_odd_named_file(work: Path) -> None:
    _write(work, APP, "x = 1\n")
    _write(work, ODD_NAMED, "n = 1\n")


def _status(work: Path) -> list[str]:
    # why: the git helper strips its output, which would eat the blank index column of the first entry
    branch_line_then_entries = _git(work, "status", "--porcelain", "--branch", "--untracked-files=all").splitlines()
    return branch_line_then_entries[1:]


def _local_and_origin_tips(work: Path, tmp_path: Path) -> tuple[str, str]:
    origin_tip = _git(tmp_path / "origin.git", "rev-parse", f"refs/heads/{FLOW_BRANCH}")
    return _git(work, "rev-parse", "HEAD"), origin_tip


def _only_salvage_commit(work: Path, since: str) -> str:
    (salvage_sha,) = _git(work, "rev-list", "--first-parent", "--no-merges", f"{since}..HEAD").splitlines()
    return salvage_sha


def _resume_logs(context: FlowContext) -> list[str]:
    return [line.split("] ", 1)[1] for line in context.logs if "] Resume: " in line]


def _target_sync_rows(work: Path) -> list[dict]:
    rows = read_merged_rows_at_ref(str(work), f"origin/{FLOW_BRANCH}", "executions.jsonl")
    return [row for row in rows if row.get("action") == "target_sync"]


def _run_boundary(context: FlowContext, stage: FlowStage, boundary: SyncBoundary) -> StageResult | None:
    if boundary is SyncBoundary.FLOW_START:
        return at_stage_boundary(context, stage, SyncBoundary.FLOW_START)
    return at_stage_boundary(context, stage, boundary)


def _reject_every_commit(work: Path, tmp_path: Path) -> None:
    hooks = tmp_path / "rejecting-hooks"
    hooks.mkdir()
    pre_commit = hooks / "pre-commit"
    pre_commit.write_text("#!/bin/sh\necho 'commit rejected by the test hook' >&2\nexit 1\n", encoding="utf-8")
    pre_commit.chmod(0o755)
    _git(work, "config", "core.hooksPath", str(hooks))


def test_review_flow_start_salvages_in_scope_edits_and_merges_the_moved_target(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), PLANNED_BASE)
    context = _review_context(work, scope=())
    head_before_salvage = _git(work, "rev-parse", "HEAD")
    _edit_app_and_add_new_file(work)

    failure = at_stage_boundary(context, FlowStage.REVIEW, SyncBoundary.FLOW_START)

    assert failure is None
    salvage_sha = _only_salvage_commit(work, head_before_salvage)
    assert _git(work, "log", "-1", "--format=%s", salvage_sha) == _SALVAGE_MESSAGE
    assert_commit_changes(work, salvage_sha, [APP, NEW])
    _git(tmp_path / "origin.git", "merge-base", "--is-ancestor", salvage_sha, f"refs/heads/{FLOW_BRANCH}")
    assert_flow_branch_pushed(work, tmp_path / "origin.git")
    assert _git(work, "show", f"HEAD:{next(iter(CLEAN_TARGET_MOVE.files))}") == "clean"
    assert _status(work) == []
    assert _resume_logs(context) == [
        f"Resume: committed 2 uncommitted in-scope file(s) left by the halted resolver as {salvage_sha[:12]}: "
        f"{APP}, {NEW}"
    ]
    (sync_row,) = _target_sync_rows(work)
    assert sync_row["head_before"] == salvage_sha
    assert f"`{APP}`" not in consume_target_merge_notice(context)
    configured_identity = f"{_git(work, 'config', 'user.name')} <{_git(work, 'config', 'user.email')}>"
    assert _git(work, "log", "-1", "--format=%an <%ae>|%cn <%ce>", salvage_sha) == (
        f"{configured_identity}|{configured_identity}"
    )
    assert _resolver_commit_touch_set_refusal(context, head_before_salvage, salvage_sha) is None


@pytest.mark.parametrize(
    ("leave_edits", "uncommitted"),
    [
        pytest.param(
            partial(_write, rel=OTHER, text="z = 1\n"), [f" M {OTHER}"], id="tracked-edit-outside-the-touch-set"
        ),
        pytest.param(_edit_app_and_other, [f" M {APP}", f" M {OTHER}"], id="tracked-edits-inside-and-outside"),
    ],
)
def test_tracked_edit_outside_the_touch_set_commits_nothing_and_keeps_the_refusal(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, leave_edits: Edit, uncommitted: list[str]
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), SCOPED_BASE)
    context = _review_context(work)
    head_before, origin_before = _local_and_origin_tips(work, tmp_path)
    leave_edits(work)

    failure = at_stage_boundary(context, FlowStage.REVIEW, SyncBoundary.FLOW_START)

    assert failure is not None
    assert DIRTY_TREE_REFUSAL in (failure.error or "")
    assert _local_and_origin_tips(work, tmp_path) == (head_before, origin_before)
    assert _status(work) == uncommitted
    assert _resume_logs(context) == []


def test_untracked_file_outside_the_touch_set_is_left_alone_and_does_not_stop_the_salvage(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), SCOPED_BASE)
    context = _review_context(work)
    head_before_salvage = _git(work, "rev-parse", "HEAD")
    _write(work, APP, "x = 1\n")
    _write(work, SCRATCH, "scratch\n")

    failure = at_stage_boundary(context, FlowStage.REVIEW, SyncBoundary.FLOW_START)

    assert failure is None
    salvage_sha = _only_salvage_commit(work, head_before_salvage)
    assert_commit_changes(work, salvage_sha, [APP])
    assert _status(work) == [f"?? {SCRATCH}"]
    assert _git(work, "log", "--format=%H", "--all", "--", SCRATCH) == ""


def test_clean_worktree_makes_no_commit_and_the_flow_start_merges_as_before(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), SCOPED_BASE)
    context = _review_context(work)
    head_before = _git(work, "rev-parse", "HEAD")

    assert _salvage_resolver_leftovers(context, str(work), FLOW_BRANCH) is None
    assert _git(work, "rev-parse", "HEAD") == head_before

    assert at_stage_boundary(context, FlowStage.REVIEW, SyncBoundary.FLOW_START) is None
    assert _git(work, "rev-list", "--first-parent", "--no-merges", f"{head_before}..HEAD") == ""
    assert len(_target_sync_rows(work)) == 1
    assert _resume_logs(context) == []


@dataclass(frozen=True)
class DeclinedResume:
    leave_edits: Edit = _edit_app_and_add_new_file
    scope: tuple[str, ...] = (APP, NEW)
    dry_run: bool = False
    branch: str = FLOW_BRANCH


@pytest.mark.parametrize(
    "resume",
    [
        pytest.param(DeclinedResume(dry_run=True), id="dry-run"),
        pytest.param(DeclinedResume(branch=INTENT_BRANCH), id="not-the-execution-branch"),
        pytest.param(DeclinedResume(scope=()), id="no-resolvable-touch-set"),
        pytest.param(DeclinedResume(leave_edits=_edit_app_and_add_odd_named_file), id="odd-path-name"),
        pytest.param(DeclinedResume(leave_edits=_edit_app_and_ledger), id="engine-owned-ledger-file"),
    ],
)
def test_salvage_declines_without_touching_the_index(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, resume: DeclinedResume
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), SCOPED_BASE)
    context = _review_context(work, resume.scope, dry_run=resume.dry_run)
    head_before, origin_before = _local_and_origin_tips(work, tmp_path)
    resume.leave_edits(work)
    status_before = _status(work)

    assert _salvage_resolver_leftovers(context, str(work), resume.branch) is None

    assert _local_and_origin_tips(work, tmp_path) == (head_before, origin_before)
    assert _status(work) == status_before
    assert _git(work, "diff", "--cached", "--name-only") == ""
    assert _resume_logs(context) == []


def test_salvage_declines_when_another_branch_is_checked_out(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), SCOPED_BASE)
    context = _review_context(work)
    _git(work, "checkout", "-q", "main")
    head_before = _git(work, "rev-parse", "HEAD")
    _write(work, APP, "x = 1\n")

    assert _salvage_resolver_leftovers(context, str(work), FLOW_BRANCH) is None

    assert _git(work, "rev-parse", "HEAD") == head_before
    assert _status(work) == [f" M {APP}"]


@pytest.mark.parametrize(
    ("stage", "boundary"),
    [
        (FlowStage.CALIBRATE, SyncBoundary.FLOW_START),
        (FlowStage.REVIEW, SyncBoundary.STAGE_START),
    ],
)
def test_other_stages_and_boundaries_never_salvage(
    tmp_path_factory: pytest.TempPathFactory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: FlowStage,
    boundary: SyncBoundary,
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), SCOPED_BASE)
    context = _review_context(work)
    head_before = _git(work, "rev-parse", "HEAD")
    _edit_app_and_add_new_file(work)
    salvage_calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        "sandbox_executor.flow.review_resume_salvage._salvage_resolver_leftovers",
        lambda *args: salvage_calls.append(args),
    )

    failure = _run_boundary(context, stage, boundary)

    assert salvage_calls == []
    assert failure is not None
    assert DIRTY_TREE_REFUSAL in (failure.error or "")
    assert _git(work, "rev-parse", "HEAD") == head_before
    assert _status(work) == [f" M {APP}", f"?? {NEW}"]


def test_skip_push_commits_without_pushing(tmp_path_factory: pytest.TempPathFactory, tmp_path: Path) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), PLANNED_BASE)
    context = _review_context(work, scope=(), skip_push=True)
    head_before, origin_before = _local_and_origin_tips(work, tmp_path)
    _edit_app_and_add_new_file(work)

    salvage_sha = _salvage_resolver_leftovers(context, str(work), FLOW_BRANCH)

    assert _only_salvage_commit(work, head_before) == salvage_sha
    assert_commit_changes(work, salvage_sha, [APP, NEW])
    assert _local_and_origin_tips(work, tmp_path) == (salvage_sha, origin_before)
    assert _status(work) == []


def test_failing_push_logs_and_keeps_the_local_commit(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), SCOPED_BASE)
    context = _review_context(work)
    head_before, origin_before = _local_and_origin_tips(work, tmp_path)
    _edit_app_and_add_new_file(work)

    def reject_push(*_args: object, **_kwargs: object) -> None:
        raise PUSH_REJECTION

    monkeypatch.setattr("sandbox_executor.flow.review_resume_salvage.push_commit", reject_push)

    assert _salvage_resolver_leftovers(context, str(work), FLOW_BRANCH) is None

    salvage_sha = _only_salvage_commit(work, head_before)
    assert _local_and_origin_tips(work, tmp_path) == (salvage_sha, origin_before)
    assert _resume_logs(context) == [
        f"Resume: could not push salvage commit {salvage_sha[:12]}, which stays local: {PUSH_REJECTION}"
    ]


def test_failing_push_leaves_the_flow_start_to_the_push_block_of_the_sync(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), SCOPED_BASE)
    context = _review_context(work)
    head_before, origin_before = _local_and_origin_tips(work, tmp_path)
    _edit_app_and_add_new_file(work)

    def reject_push(*_args: object, **_kwargs: object) -> None:
        raise PUSH_REJECTION

    monkeypatch.setattr("sandbox_executor.flow.review_resume_salvage.push_commit", reject_push)
    monkeypatch.setattr("sandbox_executor.flow.target_sync_merge.push_commit", reject_push)

    failure = at_stage_boundary(context, FlowStage.REVIEW, SyncBoundary.FLOW_START)

    assert failure is not None
    assert str(PUSH_REJECTION) in (failure.error or "")
    assert DIRTY_TREE_REFUSAL not in (failure.error or "")
    assert _only_salvage_commit(work, head_before)
    assert _local_and_origin_tips(work, tmp_path)[1] == origin_before


def test_failing_commit_logs_unstages_and_keeps_the_refusal(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), SCOPED_BASE)
    context = _review_context(work)
    head_before, origin_before = _local_and_origin_tips(work, tmp_path)
    _edit_app_and_add_new_file(work)
    _reject_every_commit(work, tmp_path)

    failure = at_stage_boundary(context, FlowStage.REVIEW, SyncBoundary.FLOW_START)

    assert failure is not None
    assert DIRTY_TREE_REFUSAL in (failure.error or "")
    assert _local_and_origin_tips(work, tmp_path) == (head_before, origin_before)
    assert _status(work) == [f" M {APP}", f"?? {NEW}"]
    (commit_failure_log,) = _resume_logs(context)
    assert commit_failure_log.startswith("Resume: could not commit the resolver's uncommitted edits: ")
    assert "commit rejected by the test hook" in "\n".join(context.logs)


def test_failing_commit_keeps_content_that_was_already_staged(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), SCOPED_BASE)
    context = _review_context(work)
    _write(work, APP, "x = 1\n")
    _write(work, NEW, "n = 1\n")
    _git(work, "add", "--", NEW)
    _reject_every_commit(work, tmp_path)

    assert _salvage_resolver_leftovers(context, str(work), FLOW_BRANCH) is None

    assert _status(work) == [f" M {APP}", f"A  {NEW}"]


def test_staged_rename_inside_the_touch_set_is_committed_with_the_unstaged_edit(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    work = sync_work(tmp_path_factory, tmp_path, (CLEAN_TARGET_MOVE,), SCOPED_BASE)
    context = _review_context(work, scope=(APP, RENAMED, OTHER))
    head_before = _git(work, "rev-parse", "HEAD")
    _git(work, "mv", APP, RENAMED)
    _write(work, OTHER, "z = 1\n")

    salvage_sha = _salvage_resolver_leftovers(context, str(work), FLOW_BRANCH)

    assert salvage_sha is not None
    assert _only_salvage_commit(work, head_before) == salvage_sha
    name_status = _git(work, "diff-tree", "--no-commit-id", "--name-status", "-r", "-M", salvage_sha)
    assert name_status.splitlines() == [f"M\t{OTHER}", f"R100\t{APP}\t{RENAMED}"]
    assert _git(tmp_path / "origin.git", "rev-parse", f"refs/heads/{FLOW_BRANCH}") == salvage_sha
    assert _status(work) == []
    assert _resume_logs(context) == [
        f"Resume: committed 2 uncommitted in-scope file(s) left by the halted resolver as {salvage_sha[:12]}: "
        f"{OTHER}, {RENAMED}"
    ]
