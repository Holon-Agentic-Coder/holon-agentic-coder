from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor.flow import (
    conflict_classes_resolve,
    git_refs,
    host_remote,
    parent_branch_refresh,
    target_probe,
    target_sync_branch,
    target_sync_merge,
)
from sandbox_executor.flow.context import FlowContext, FlowStage
from sandbox_executor.flow.parent_branch_refresh import take_in_remote_plan_branch
from sandbox_executor.flow.stages.children import _sync_sub_intent_plan_branch
from sandbox_executor.flow.target_sync_hooks import at_stage_boundary
from sandbox_executor.flow.target_sync_result import CodeResolution, SyncBoundary
from sandbox_executor.git import run_git
from sandbox_executor.ledger import read_merged_rows

from tests.flow.helpers import _git
from tests.flow.sync_boundary_repos import APP, BASE, BASE_ROW, CLEAN_TARGET_MOVE, LEDGER, ledger_conflict
from tests.flow_repo_templates import FlowCommit, flow_history_copy
from tests.ledger_conflict_repos import FLOW_BRANCH

PLAN = FLOW_BRANCH
CHILD_FILE = "src/child.py"
TEST_FILE = "tests/test_x.py"
FORCE_OPTIONS = ("--force", "-f", "--force-with-lease")
SPIED_MODULES = (
    parent_branch_refresh,
    host_remote,
    git_refs,
    target_sync_branch,
    target_sync_merge,
    target_probe,
    conflict_classes_resolve,
)


def _repos(tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, *commits: FlowCommit) -> tuple[Path, Path]:
    repos = flow_history_copy(tmp_path_factory, tmp_path, BASE, commits)
    return repos.origin, repos.work


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _push_child_merge(tmp_path: Path, origin: Path, files: dict[str, str]) -> str:
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", "-b", PLAN, str(origin), str(other))
    _git(other, "checkout", "-q", "-b", "child")
    for rel, text in files.items():
        _write(other, rel, text)
    _git(other, "add", "-A")
    _git(other, "commit", "-q", "-m", "child change")
    _git(other, "checkout", "-q", PLAN)
    _git(other, "merge", "-q", "--no-ff", "-m", "Merge child pull request", "child")
    _git(other, "push", "-q", "origin", f"HEAD:refs/heads/{PLAN}")
    return _git(other, "rev-parse", "HEAD")


def _context(work: Path) -> FlowContext:
    return FlowContext(
        target_worktree=str(work),
        intent_data={"intent_id": "I-1", "slug": "x", "target_branch": "main"},
        intent_branch="I-1-x/_",
        plan_branch=PLAN,
        execution_branch=None,
        token_reduce=False,
    )


def _contains(repo: Path, ancestor: str, descendant: str) -> bool:
    return _git(repo, "merge-base", "--is-ancestor", ancestor, descendant) == ""


def _row(execution_id: str) -> str:
    return json.dumps({"execution_id": execution_id, "created_at": "2026-11-09T00:00:00Z"}) + "\n"


def _commit_locally(work: Path, files: dict[str, str], message: str) -> str:
    for rel, text in files.items():
        _write(work, rel, text)
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", message)
    return _git(work, "rev-parse", "HEAD")


def _merge_in_progress(work: Path) -> bool:
    return run_git(["rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=str(work), check=False).returncode == 0


def _row_ids(repo: Path) -> set[str]:
    return {str(row.get("execution_id")) for row in read_merged_rows(str(repo / LEDGER))}


def test_the_sub_intent_boundary_takes_in_a_parent_moved_by_a_child_merge(tmp_path_factory, tmp_path):
    origin, work = _repos(tmp_path_factory, tmp_path, *ledger_conflict(1))
    remote_tip = _push_child_merge(tmp_path, origin, {CHILD_FILE: "child = 1\n"})

    failure = _sync_sub_intent_plan_branch(_context(work), {"plan_branch": PLAN}, 2)

    assert failure is None, failure.error
    local_tip = _git(work, "rev-parse", f"refs/heads/{PLAN}")
    assert _contains(work, remote_tip, local_tip)
    assert _git(origin, "rev-parse", f"refs/heads/{PLAN}") == local_tip
    assert _contains(work, _git(work, "rev-parse", "origin/main"), local_tip)
    assert {"E-base", "E-main-1", "E-flow-1"} <= _row_ids(work)
    assert json.loads((work / LEDGER).read_text(encoding="utf-8").splitlines()[0])["execution_id"] == "E-base"


@pytest.mark.parametrize("checked_out", [True, False], ids=["checked-out", "not-checked-out"])
def test_a_parent_moved_while_the_target_did_not_is_fast_forwarded(tmp_path_factory, tmp_path, checked_out):
    origin, work = _repos(tmp_path_factory, tmp_path)
    if not checked_out:
        _git(work, "checkout", "-q", "-b", "elsewhere")
    head_branch = _git(work, "symbolic-ref", "--short", "HEAD")
    remote_tip = _push_child_merge(tmp_path, origin, {CHILD_FILE: "child = 1\n"})

    failure = _sync_sub_intent_plan_branch(_context(work), {"plan_branch": PLAN}, 2)

    assert failure is None, failure.error
    assert _git(work, "rev-parse", f"refs/heads/{PLAN}") == remote_tip
    assert _git(origin, "rev-parse", f"refs/heads/{PLAN}") == remote_tip
    assert _git(work, "symbolic-ref", "--short", "HEAD") == head_branch
    assert (work / CHILD_FILE).exists() is checked_out
    assert _git(work, "status", "--porcelain", "--untracked-files=no") == ""


def test_a_resumed_stage_start_takes_in_a_moved_parent_before_the_sync(tmp_path_factory, tmp_path):
    origin, work = _repos(tmp_path_factory, tmp_path, CLEAN_TARGET_MOVE)
    remote_tip = _push_child_merge(tmp_path, origin, {CHILD_FILE: "child = 1\n"})

    failure = at_stage_boundary(_context(work), FlowStage.EXECUTE, SyncBoundary.STAGE_START)

    assert failure is None, failure.error
    local_tip = _git(work, "rev-parse", f"refs/heads/{PLAN}")
    assert local_tip != remote_tip and _contains(work, remote_tip, local_tip)
    assert _contains(work, _git(work, "rev-parse", "origin/main"), local_tip)
    assert _git(origin, "rev-parse", f"refs/heads/{PLAN}") == local_tip


def test_a_diverged_parent_is_merged_and_keeps_every_ledger_row_of_both_sides(tmp_path_factory, tmp_path):
    origin, work = _repos(tmp_path_factory, tmp_path, *ledger_conflict(1))
    flow_rows = (work / LEDGER).read_text(encoding="utf-8")
    local_tip = _commit_locally(work, {LEDGER: flow_rows + _row("E-local")}, "unpushed ledger row")
    remote_tip = _push_child_merge(tmp_path, origin, {LEDGER: flow_rows + _row("E-remote"), CHILD_FILE: "c = 1\n"})

    failure = _sync_sub_intent_plan_branch(_context(work), {"plan_branch": PLAN}, 2)

    assert failure is None, failure.error
    new_tip = _git(work, "rev-parse", f"refs/heads/{PLAN}")
    assert _contains(work, local_tip, new_tip) and _contains(work, remote_tip, new_tip)
    refresh_merge = _git(work, "log", "--format=%H", "--grep=^sync: take in origin/", new_tip).split()
    assert len(refresh_merge) == 1
    assert len(_git(work, "rev-list", "--parents", "-n1", refresh_merge[0]).split()) == 3
    assert {"E-base", "E-main-1", "E-flow-1", "E-local", "E-remote"} <= _row_ids(work)
    assert _git(origin, "rev-parse", f"refs/heads/{PLAN}") == new_tip


def test_a_true_conflict_stops_the_flow_and_leaves_both_branches_unchanged(tmp_path_factory, tmp_path):
    origin, work = _repos(tmp_path_factory, tmp_path, CLEAN_TARGET_MOVE)
    local_tip = _commit_locally(work, {APP: "x = 5\n"}, "local app change")
    _git(work, "checkout", "-q", "-b", "elsewhere")
    remote_tip = _push_child_merge(tmp_path, origin, {APP: "x = 9\n"})

    message = take_in_remote_plan_branch(_context(work), PLAN)
    failure = at_stage_boundary(_context(work), FlowStage.EXECUTE, SyncBoundary.STAGE_START)

    assert message is not None and f"plan branch '{PLAN}' conflicts with origin/{PLAN} in {APP}" in message
    assert failure is not None and message in failure.error
    assert not _merge_in_progress(work)
    assert _git(work, "rev-parse", f"refs/heads/{PLAN}") == local_tip
    assert _git(origin, "rev-parse", f"refs/heads/{PLAN}") == remote_tip
    assert _git(work, "symbolic-ref", "--short", "HEAD") == "elsewhere"
    assert _git(work, "status", "--porcelain", "--untracked-files=no") == ""


def test_the_refresh_and_the_sync_push_carry_no_force_option(tmp_path_factory, tmp_path, monkeypatch):
    origin, work = _repos(tmp_path_factory, tmp_path, *ledger_conflict(1))
    _push_child_merge(tmp_path, origin, {CHILD_FILE: "child = 1\n"})
    calls: list[list[str]] = []

    def spy(args, *rest, **kwargs):
        calls.append(list(args))
        return run_git(args, *rest, **kwargs)

    for module in SPIED_MODULES:
        monkeypatch.setattr(module, "run_git", spy)

    assert _sync_sub_intent_plan_branch(_context(work), {"plan_branch": PLAN}, 2) is None

    assert [call for call in calls if call[0] == "fetch" and f"+refs/heads/{PLAN}:refs/remotes/origin/{PLAN}" in call]
    pushes = [call for call in calls if call[0] == "push"]
    assert len(pushes) == 1
    assert not [arg for arg in pushes[0] if arg in FORCE_OPTIONS or arg.startswith("+")]
    assert not [call for call in calls if call[0] in ("rebase", "reset")]


def test_a_failed_fetch_stops_with_its_own_message(tmp_path_factory, tmp_path):
    _, work = _repos(tmp_path_factory, tmp_path, CLEAN_TARGET_MOVE)
    _git(work, "remote", "set-url", "origin", str(tmp_path / "missing.git"))

    message = take_in_remote_plan_branch(_context(work), PLAN)
    failure = at_stage_boundary(_context(work), FlowStage.EXECUTE, SyncBoundary.STAGE_START)

    assert message is not None and message.startswith(f"could not fetch plan branch '{PLAN}' from origin")
    assert "conflicts with" not in message
    assert failure is not None and f"could not fetch plan branch '{PLAN}'" in failure.error


def test_a_plan_branch_absent_from_origin_is_left_as_it_is(tmp_path_factory, tmp_path):
    _, work = _repos(tmp_path_factory, tmp_path)
    local_tip = _commit_locally(work, {CHILD_FILE: "local = 1\n"}, "local only")
    _git(work, "push", "-q", "origin", "--delete", PLAN)

    assert take_in_remote_plan_branch(_context(work), PLAN) is None
    assert _git(work, "rev-parse", f"refs/heads/{PLAN}") == local_tip


def _resolving_code_resolver(*_args, **_kwargs):
    def resolve(worktree: str, code_paths: list[str], _probe) -> CodeResolution:
        for path in code_paths:
            _git(Path(worktree), "checkout", "--theirs", "--", path)
            _git(Path(worktree), "add", "--", path)
        return CodeResolution(resolved=True, tier="fake", attempts=1)

    return resolve


def test_a_rejected_push_after_a_resolved_conflict_names_no_conflicted_file(tmp_path_factory, tmp_path, monkeypatch):
    commits = (FlowCommit("main", {TEST_FILE: "a = 1\n"}, "target"), FlowCommit(PLAN, {TEST_FILE: "a = 2\n"}, "flow"))
    work = flow_history_copy(tmp_path_factory, tmp_path, {**BASE, TEST_FILE: "a = 0\n"}, commits).work
    rejection = f"! [rejected] {PLAN} -> {PLAN} (non-fast-forward)"

    def reject(*_args, **_kwargs):
        raise host_remote.HostRemoteError("push", PLAN, "origin", rejection)

    monkeypatch.setattr("sandbox_executor.flow.target_sync_hooks._ConflictCodeResolver", _resolving_code_resolver)
    monkeypatch.setattr(target_sync_merge, "push_commit", reject)

    failure = at_stage_boundary(_context(work), FlowStage.EXECUTE, SyncBoundary.STAGE_START)

    assert failure is not None
    assert f"push of the target sync merge commit of '{PLAN}' to origin failed" in failure.error
    assert rejection in failure.error
    assert TEST_FILE not in failure.error
    assert failure.payload["conflicted_paths"] == []
    sync_rows = [row for row in read_merged_rows(str(work / LEDGER)) if row.get("action") == "target_sync"]
    assert [row["conflicted_paths"] for row in sync_rows] == [[TEST_FILE]]
    assert BASE_ROW.strip() in (work / LEDGER).read_text(encoding="utf-8")


PLANS_LEDGER = "holon-knowledge/ledger/plans.jsonl"
PROMOTED = "holon-knowledge/ledger/pending/plans/I-1.jsonl"
PLAN_SEED = json.dumps({"plan_id": "P-seed", "created_at": "2026-10-01T00:00:00Z"}) + "\n"
PLAN_BASE = json.dumps({"plan_id": "P-base", "created_at": "2026-11-01T00:00:00Z"}) + "\n"
PLAN_LOCAL = json.dumps({"plan_id": "P-local", "created_at": "2026-11-03T00:00:00Z"}) + "\n"


def _push_promotion(tmp_path: Path, origin: Path) -> str:
    other = tmp_path / "promoting"
    _git(tmp_path, "clone", "-q", "-b", PLAN, str(origin), str(other))
    _write(other, PLANS_LEDGER, PLAN_SEED + PLAN_BASE)
    _git(other, "rm", "-q", PROMOTED)
    _git(other, "add", "-A")
    _git(other, "commit", "-q", "-m", "promote pending fragments")
    _git(other, "push", "-q", "origin", f"HEAD:refs/heads/{PLAN}")
    return _git(other, "rev-parse", "HEAD")


def _promoted_refresh_repos(tmp_path_factory, tmp_path, local_fragment: str) -> tuple[Path, Path, str, str]:
    base = {**BASE, PLANS_LEDGER: PLAN_SEED, PROMOTED: PLAN_BASE}
    repos = flow_history_copy(tmp_path_factory, tmp_path, base, ())
    local_tip = _commit_locally(repos.work, {PROMOTED: local_fragment}, "local plan row")
    return repos.origin, repos.work, local_tip, _push_promotion(tmp_path, repos.origin)


def test_a_refresh_over_a_promoted_fragment_keeps_only_the_local_rows_not_yet_canonical(tmp_path_factory, tmp_path):
    _, work, local_tip, remote_tip = _promoted_refresh_repos(tmp_path_factory, tmp_path, PLAN_BASE + PLAN_LOCAL)

    assert take_in_remote_plan_branch(_context(work), PLAN) is None

    new_tip = _git(work, "rev-parse", f"refs/heads/{PLAN}")
    assert _contains(work, local_tip, new_tip) and _contains(work, remote_tip, new_tip)
    assert _git(work, "show", f"{new_tip}:{PROMOTED}") == PLAN_LOCAL.strip()
    assert _git(work, "show", f"{new_tip}:{PLANS_LEDGER}") == (PLAN_SEED + PLAN_BASE).strip()


def test_a_refused_promoted_fragment_aborts_the_refresh_and_leaves_both_branches_unchanged(tmp_path_factory, tmp_path):
    changed = PLAN_BASE.replace("P-base", "P-changed")
    origin, work, local_tip, remote_tip = _promoted_refresh_repos(tmp_path_factory, tmp_path, changed + PLAN_LOCAL)

    message = take_in_remote_plan_branch(_context(work), PLAN)

    aborted = f"merge of origin/{PLAN} into plan branch '{PLAN}' was aborted: {PROMOTED} refused (deleted on"
    assert message is not None and message.startswith(aborted)
    assert "the side merged in" in message and "conflicts with" not in message
    assert not _merge_in_progress(work)
    assert _git(work, "rev-parse", f"refs/heads/{PLAN}") == local_tip
    assert _git(origin, "rev-parse", f"refs/heads/{PLAN}") == remote_tip
    assert _git(work, "status", "--porcelain", "--untracked-files=no") == ""
