from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.child_progress import MERGED, PROGRESS_KEY, REVIEW_DONE
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.merge import MergeResult
from sandbox_executor.flow.stages import children, decomposition
from sandbox_executor.flow.stages.child_parent_sync import _ParentSyncGate
from sandbox_executor.flow.stages.part_merge_record import (
    _mark_part_merges_recorded,
    _part_merge_record,
    _record_part_merge,
)

from tests.flow.test_stage5_target_content import _commit, _git

PLAN_BRANCH = "I-1-demo/P-2-ANA-G4N/_"
PART_BRANCH = "I-1-demo/P-2-ANA-G4N/P-4-ANA-G4N/_"
PART_EXEC = "I-1-demo/P-2-ANA-G4N/P-4-ANA-G4N/E-5-ANA-G4N/_"


@pytest.fixture
def split_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    origin, work, home = tmp_path / "origin.git", tmp_path / "work", tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    _git(work, "remote", "add", "origin", str(origin))
    _commit(work, "src/base.py", "base\n")
    _git(work, "branch", PLAN_BRANCH)
    _git(work, "checkout", "-q", "-b", PART_EXEC, PLAN_BRANCH)
    _commit(work, "src/part_one.py", "part one\n")
    _git(work, "push", "-q", "origin", "main", PLAN_BRANCH, PART_EXEC)
    _git(work, "checkout", "-q", "main")
    return work, origin


def _part_entry(status: str = REVIEW_DONE, merge_commit: str | None = None) -> dict[str, Any]:
    return {
        "index": 1,
        "slug": "part-one",
        "intent_branch": PART_BRANCH,
        "original_slug": None,
        "execution_branch": PART_EXEC,
        "pr_number": 42,
        "pr_url": "https://example.test/org/repo/pull/42",
        "status": status,
        "merge_commit": merge_commit,
    }


def _record_file(work: Path, plan_branch: str = PLAN_BRANCH) -> Path:
    home = Path(os.environ["HOME"])
    return home / ".holon" / "flow-trust" / "flow-part-merges" / _part_merge_record(str(work), plan_branch).file_name


def _run_git_merge_for_pr(work: Path, origin: Path, mode: str) -> str:
    scratch = work.parent / f"merge-{mode}"
    subprocess.run(["git", "clone", "-q", str(origin), str(scratch)], check=True)
    _git(scratch, "checkout", "-q", PLAN_BRANCH)
    if mode == "merge":
        _git(scratch, "merge", "-q", "--no-ff", "-m", "merge part one (#42)", f"origin/{PART_EXEC}")
    else:
        _git(scratch, "merge", "-q", "--squash", f"origin/{PART_EXEC}")
        _git(scratch, "commit", "-q", "-m", "squash part one (#42)")
    _git(scratch, "push", "-q", "origin", PLAN_BRANCH)
    return _git(scratch, "rev-parse", "HEAD")


def _pr_view_payload(origin: Path, merge_sha: str | None) -> dict[str, Any]:
    merged = merge_sha is not None
    return {
        "number": 42,
        "state": "MERGED" if merged else "OPEN",
        "baseRefName": PLAN_BRANCH,
        "headRefName": PART_EXEC,
        "headRefOid": _git(origin, "rev-parse", PART_EXEC),
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "url": "https://example.test/org/repo/pull/42",
        "mergeCommit": {"oid": merge_sha} if merged else None,
    }


def _real_git_gh_merge(work: Path, origin: Path, mode: str) -> Any:
    state: dict[str, str | None] = {"merge_sha": None}

    def runner(args: list[str], _cwd: str) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["repo", "view"]:
            payload: Any = {"defaultBranchRef": {"name": "main"}}
        elif args == ["api", "repos/{owner}/{repo}"]:
            payload = {
                "default_branch": "main",
                "allow_merge_commit": mode == "merge",
                "allow_squash_merge": mode == "squash",
                "allow_rebase_merge": False,
            }
        elif args[:1] == ["api"] and len(args) > 1 and args[1].startswith("repos/{owner}/{repo}/commits/"):
            payload = {"commit": {"message": "merge part one (#42)"}}
        elif args[:2] == ["pr", "view"]:
            payload = _pr_view_payload(origin, state["merge_sha"])
        elif args[:2] == ["pr", "list"]:
            payload = [_pr_view_payload(origin, state["merge_sha"])]
        elif args[:2] == ["pr", "checks"]:
            payload = [{"bucket": "pass", "name": "ci", "state": "SUCCESS"}]
        elif args[:2] == ["pr", "merge"]:
            state["merge_sha"] = _run_git_merge_for_pr(work, origin, mode)
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        else:
            return subprocess.CompletedProcess(args, 1, stdout="", stderr=f"unexpected gh call: {args}")
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload), stderr="")

    return runner, state


def test_run_decomposed_plan_marks_part_merges_and_fails_cleanly_when_unwritable(
    split_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    work, _origin = split_repo
    context = FlowContext(
        target_worktree=str(work),
        plan_branch=PLAN_BRANCH,
        agent="antigravity-agent",
        model="gemini-4-neon",
        intent_data={"target_branch": "main"},
    )
    summary_row = {"sub_intents": [{"slug": "part-one", "acceptance": "do part one"}], "entropy_budget": 4.0}
    monkeypatch.setattr(
        decomposition,
        "run_children",
        lambda _ctx, start, payload: StageResult(
            stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, start_time=start, payload=payload
        ),
    )

    result = decomposition._run_decomposed_plan(context, "2026-12-31T00:00:00Z", summary_row, {})

    assert result.status == StageStatus.SUCCESS
    assert _part_merge_record(str(work), PLAN_BRANCH).read() == ()

    record_file = _record_file(work)
    record_file.unlink()
    record_file.mkdir()
    try:
        failed = decomposition._run_decomposed_plan(context, "2026-12-31T00:00:00Z", summary_row, {})
    finally:
        record_file.rmdir()

    assert failed.status == StageStatus.FAILED
    assert PLAN_BRANCH.removesuffix("/_") in str(failed.error)
    assert PROGRESS_KEY not in failed.payload


@pytest.mark.parametrize("mode", ["merge", "squash"])
def test_merge_ready_child_records_merge_commit_and_squash_merge_outside_worktree(
    split_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    work, origin = split_repo
    _mark_part_merges_recorded(str(work), PLAN_BRANCH)
    runner, state = _real_git_gh_merge(work, origin, mode)
    monkeypatch.setattr(children, "_sync_and_retest_child", lambda *_a: _ParentSyncGate(None, runner))
    context = FlowContext(target_worktree=str(work), plan_branch=PLAN_BRANCH, intent_data={"target_branch": "main"})
    entry = _part_entry()
    payload: dict[str, Any] = {"plan_branch": PLAN_BRANCH, PROGRESS_KEY: [entry], "children": []}

    error = children._merge_ready_child(context, payload, entry)

    assert error is None
    assert state["merge_sha"] is not None
    assert entry["status"] == MERGED
    assert entry["merge_commit"] == state["merge_sha"]
    assert _part_merge_record(str(work), PLAN_BRANCH).read() == (state["merge_sha"],)
    record_file = _record_file(work)
    assert record_file.is_file()
    assert not str(record_file.resolve()).startswith(str(work.resolve()))


def test_write_failure_stops_stage3_without_marking_merged_and_resume_records_without_rerunning(
    split_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    work, origin = split_repo
    _mark_part_merges_recorded(str(work), PLAN_BRANCH)
    runner, state = _real_git_gh_merge(work, origin, "merge")
    monkeypatch.setattr(children, "_sync_and_retest_child", lambda *_a: _ParentSyncGate(None, runner))
    monkeypatch.setattr("sandbox_executor.flow.child_progress.gh_runner", lambda _r=None: runner)
    monkeypatch.setattr(
        children,
        "integrate_children",
        lambda _ctx, start, payload: StageResult(
            stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, start_time=start, payload=payload
        ),
    )

    context = FlowContext(target_worktree=str(work), plan_branch=PLAN_BRANCH, intent_data={"target_branch": "main"})
    entry = _part_entry()
    payload: dict[str, Any] = {"plan_branch": PLAN_BRANCH, PROGRESS_KEY: [entry], "children": []}
    record_file = _record_file(work)
    record_file.chmod(0o644)
    try:
        failed = children._drive_children(context, "2026-12-31T00:00:00Z", payload)
    finally:
        record_file.chmod(0o600)

    assert failed.status == StageStatus.FAILED
    assert PLAN_BRANCH.removesuffix("/_") in str(failed.error)
    assert "permission bits" in str(failed.error)
    assert entry["status"] == REVIEW_DONE
    assert _part_merge_record(str(work), PLAN_BRANCH).read() == ()

    ran_child = False

    def fail_if_called(*_args: Any, **_kwargs: Any) -> dict[str, StageResult]:
        nonlocal ran_child
        ran_child = True
        raise AssertionError("part must not be run again on resume")

    resumed = children.resume_children(context, failed, run_child=fail_if_called)

    assert resumed.status == StageStatus.SUCCESS, resumed.error
    assert not ran_child
    assert state["merge_sha"] is not None
    assert _part_merge_record(str(work), PLAN_BRANCH).read() == (state["merge_sha"],)
    assert resumed.payload[PROGRESS_KEY][0]["status"] == MERGED


def test_resume_after_interruption_records_github_confirmed_merge(
    split_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    work, origin = split_repo
    _mark_part_merges_recorded(str(work), PLAN_BRANCH)
    runner, state = _real_git_gh_merge(work, origin, "merge")
    runner(["pr", "merge", "42"], str(work))
    assert state["merge_sha"] is not None
    monkeypatch.setattr("sandbox_executor.flow.child_progress.gh_runner", lambda _r=None: runner)
    monkeypatch.setattr(
        children,
        "integrate_children",
        lambda _ctx, start, payload: StageResult(
            stage=FlowStage.EXECUTE, status=StageStatus.SUCCESS, start_time=start, payload=payload
        ),
    )

    context = FlowContext(target_worktree=str(work), plan_branch=PLAN_BRANCH, intent_data={"target_branch": "main"})
    entry = _part_entry(status=REVIEW_DONE, merge_commit=None)
    payload: dict[str, Any] = {"plan_branch": PLAN_BRANCH, PROGRESS_KEY: [entry], "children": []}

    result = children.run_children(
        context,
        "2026-12-31T00:00:00Z",
        payload,
        run_child=lambda *_a: (_ for _ in ()).throw(AssertionError("must not re-run")),
    )

    assert result.status == StageStatus.SUCCESS, result.error
    assert _part_merge_record(str(work), PLAN_BRANCH).read() == (state["merge_sha"],)
    assert entry["status"] == MERGED


def test_checkpoint_only_merge_commit_is_never_recorded_and_does_not_count_as_merged(
    split_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    work, origin = split_repo
    _mark_part_merges_recorded(str(work), PLAN_BRANCH)
    runner, _state = _real_git_gh_merge(work, origin, "merge")
    monkeypatch.setattr("sandbox_executor.flow.child_progress.gh_runner", lambda _r=None: runner)
    monkeypatch.setattr(children, "_sync_and_retest_child", lambda *_a: _ParentSyncGate(None, runner))
    monkeypatch.setattr(
        children,
        "merge_child_pr",
        lambda *_a, **_kw: MergeResult(merged=False, reason="PR #42 is still open"),
    )

    forged_sha = "a" * 40
    context = FlowContext(target_worktree=str(work), plan_branch=PLAN_BRANCH, intent_data={"target_branch": "main"})
    entry = _part_entry(status=MERGED, merge_commit=forged_sha)
    payload: dict[str, Any] = {"plan_branch": PLAN_BRANCH, PROGRESS_KEY: [entry], "children": []}

    result = children.run_children(context, "2026-12-31T00:00:00Z", payload)

    assert result.status == StageStatus.FAILED
    assert entry["status"] != MERGED
    assert entry["merge_commit"] is None
    assert _part_merge_record(str(work), PLAN_BRANCH).read() == ()


def test_unmarked_split_records_nothing_and_invented_merge_id_needs_no_local_object(
    split_repo: tuple[Path, Path],
) -> None:
    work, _origin = split_repo
    invented = "f" * 40

    _record_part_merge(str(work), PLAN_BRANCH, invented)
    assert _part_merge_record(str(work), PLAN_BRANCH).read() is None

    _mark_part_merges_recorded(str(work), PLAN_BRANCH)
    _record_part_merge(str(work), PLAN_BRANCH, invented)
    assert _part_merge_record(str(work), PLAN_BRANCH).read() == (invented,)
