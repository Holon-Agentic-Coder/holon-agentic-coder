from __future__ import annotations

import os

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.review import ledger_commit, refused_head_rollback
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.review_paths import REJECTED_DIR
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _git
from tests.review_flow_repo import append_row, flow_worktree_copy
from tests.review_loop_stubs import EXEC_TARGET

OUT_OF_SCOPE = "docs/out_of_scope.md"
ADDED_LINE = "refused resolver line"
GUARD_ERROR = f"Resolver push failed: touch_set_violation: {OUT_OF_SCOPE}"


@pytest.fixture
def flow_repo(tmp_path, tmp_path_factory):
    origin, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    reviewed = _git(work, "rev-parse", "HEAD")
    (work / "docs").mkdir()
    (work / OUT_OF_SCOPE).write_text(f"{ADDED_LINE}\n", encoding="utf-8")
    _git(work, "add", OUT_OF_SCOPE)
    _git(work, "commit", "-q", "-m", "resolver: out of scope")
    return origin, work, reviewed, _git(work, "rev-parse", "HEAD")


def _refuse_scope(monkeypatch, refusal: str | None) -> None:
    monkeypatch.setattr(refused_head_rollback, "_resolver_touch_set_refusal", lambda *_: refusal)
    monkeypatch.setattr(refused_head_rollback, "_resolver_historical_plan_refusal", lambda *_: None)


def _context(work) -> FlowContext:
    return FlowContext(repo_dir=str(work), execution_branch=EXEC_TARGET)


def _target(reviewed: str) -> ReviewTarget:
    return ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=reviewed)


def _refused_outcome(refused: str, error: str = GUARD_ERROR) -> ResolverOutcome:
    return ResolverOutcome(head_sha=refused, pushed=False, error=error)


def _rejected_patches(work) -> list[str]:
    rejected = work / REJECTED_DIR
    return sorted(os.listdir(rejected)) if rejected.is_dir() else []


def test_a_scope_refused_head_is_saved_as_a_patch_and_reset_to_the_reviewed_head(flow_repo, monkeypatch):
    _, work, reviewed, refused = flow_repo
    _refuse_scope(monkeypatch, f"touch_set_violation: {OUT_OF_SCOPE}")

    outcome = refused_head_rollback._roll_back_refused_resolver_head(
        _context(work), _target(reviewed), 2, _refused_outcome(refused)
    )

    patch = os.path.join(REJECTED_DIR, f"iter-2-{refused[:12]}-out-of-scope.patch")
    assert f"+{ADDED_LINE}" in (work / patch).read_text(encoding="utf-8")
    assert _git(work, "rev-parse", "HEAD") == reviewed == _git(work, "rev-parse", f"refs/heads/{EXEC_TARGET}")
    assert not (work / OUT_OF_SCOPE).exists()
    assert outcome.error is not None and outcome.error.startswith(GUARD_ERROR)
    assert f"patch saved at {patch}" in outcome.error and OUT_OF_SCOPE in outcome.error


def test_the_ledger_commit_pushes_on_the_reviewed_head_after_the_rollback(flow_repo, monkeypatch):
    origin, work, reviewed, refused = flow_repo
    _refuse_scope(monkeypatch, f"touch_set_violation: {OUT_OF_SCOPE}")
    context = _context(work)
    refused_head_rollback._roll_back_refused_resolver_head(context, _target(reviewed), 1, _refused_outcome(refused))
    append_row(work, {"execution_id": "E-review"})

    commit = ledger_commit._commit_pending_ledger_rows(context, 1, "resolver failed")

    assert commit is not None and commit.pushed
    assert _git(origin, "rev-parse", f"refs/heads/{EXEC_TARGET}") == commit.sha
    assert _git(work, "rev-parse", f"{commit.sha}^") == reviewed


def test_a_head_no_scope_guard_refuses_stays_in_place(flow_repo, monkeypatch):
    _, work, reviewed, refused = flow_repo
    _refuse_scope(monkeypatch, None)
    original = _refused_outcome(refused, "Resolver push failed: remote rejected")

    outcome = refused_head_rollback._roll_back_refused_resolver_head(_context(work), _target(reviewed), 1, original)

    assert outcome is original
    assert _git(work, "rev-parse", "HEAD") == refused
    assert _rejected_patches(work) == []


def test_a_worktree_with_a_local_edit_stays_in_place(flow_repo, monkeypatch):
    _, work, reviewed, refused = flow_repo
    _refuse_scope(monkeypatch, f"touch_set_violation: {OUT_OF_SCOPE}")
    (work / "src" / "app.py").write_text("x = 99\n", encoding="utf-8")
    original = _refused_outcome(refused)

    outcome = refused_head_rollback._roll_back_refused_resolver_head(_context(work), _target(reviewed), 1, original)

    assert outcome is original
    assert _git(work, "rev-parse", "HEAD") == refused
    assert (work / "src" / "app.py").read_text(encoding="utf-8") == "x = 99\n"
    assert _rejected_patches(work) == []


def test_a_branch_that_moved_past_the_refused_head_stays_in_place(flow_repo, monkeypatch):
    _, work, reviewed, refused = flow_repo
    _refuse_scope(monkeypatch, f"touch_set_violation: {OUT_OF_SCOPE}")
    _git(work, "commit", "-q", "--allow-empty", "-m", "later")
    moved = _git(work, "rev-parse", "HEAD")
    original = _refused_outcome(refused)

    outcome = refused_head_rollback._roll_back_refused_resolver_head(_context(work), _target(reviewed), 1, original)

    assert outcome is original
    assert _git(work, "rev-parse", "HEAD") == moved
    assert _rejected_patches(work) == []


def test_an_unchanged_head_stays_in_place(flow_repo, monkeypatch):
    _, work, _, refused = flow_repo
    _refuse_scope(monkeypatch, f"touch_set_violation: {OUT_OF_SCOPE}")
    original = _refused_outcome(refused)

    outcome = refused_head_rollback._roll_back_refused_resolver_head(_context(work), _target(refused), 1, original)

    assert outcome is original
    assert _git(work, "rev-parse", "HEAD") == refused
    assert _rejected_patches(work) == []
