from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from sandbox_executor.flow import stage5, target_sync_hooks
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult
from sandbox_executor.flow.host_flow_records import _split_record
from sandbox_executor.flow.target_probe import TargetProbe
from sandbox_executor.flow.target_sync_hooks import at_stage_boundary
from sandbox_executor.flow.target_sync_result import CodeResolution, SyncBoundary
from sandbox_executor.merge_commit_guard import MERGED_TIP_REF_PREFIX, RECORDED_HEAD_REF_PREFIX

from tests.flow.test_stage5_host_records import _context_of_a_part
from tests.flow.test_stage5_target_content import (
    EXECUTION_BRANCH,
    OWN,
    PART,
    PLAN_BRANCH,
    TAKEN,
    _commit,
    _context,
    _git,
    _tree_of_the_plan_after,
)
from tests.flow.test_stage5_target_content import repo as repo

HIDDEN = "src/hidden.py"
CHILD = "src/child.py"
PLAN_FILE = "plans/I-1-demo/P-2-ANA-G4N.md"
LEDGER_ROW = "holon-knowledge/ledger/pending/plans/I-1-demo.jsonl"


def _move_target(repo: Path, branch: str = "main", path: str = "src/of_main.py") -> None:
    other = repo.parent / "other"
    subprocess.run(["git", "clone", "-q", "--no-hardlinks", str(repo.parent / "origin.git"), str(other)], check=True)
    _git(other, "checkout", "-q", branch)
    _commit(other, path, "main\n")
    _git(other, "push", "-q", "origin", branch)
    _git(repo, "fetch", "-q", "origin")


def _start_stage_3_again(repo: Path, lines: list[str] | None = None) -> StageResult | None:
    _move_target(repo)
    context = _context(repo, scope=[OWN])
    if lines is not None:
        context.log = lines.append
    return at_stage_boundary(context, FlowStage.EXECUTE, SyncBoundary.STAGE_START)


def _published_files(repo: Path) -> set[str]:
    origin = repo.parent / "origin.git"
    return set(_git(origin, "ls-tree", "-r", "--name-only", PLAN_BRANCH).splitlines())


def _publish_child_code(repo: Path) -> None:
    _git(repo, "checkout", "-q", PLAN_BRANCH)
    _commit(repo, CHILD, "child\n")
    _git(repo, "push", "-q", "origin", PLAN_BRANCH)


def test_code_only_the_local_plan_branch_holds_is_not_published(repo: Path) -> None:
    _commit(repo, HIDDEN, "hidden\n")
    moved = _git(repo, "rev-parse", "HEAD")
    _git(repo, "branch", "-f", PLAN_BRANCH, moved)
    lines: list[str] = []

    failure = _start_stage_3_again(repo, lines)

    assert failure is None
    assert "src/of_main.py" in _published_files(repo) and HIDDEN not in _published_files(repo)
    assert any(moved[:12] in line and HIDDEN in line for line in lines)


@pytest.mark.parametrize("split", [False, True], ids=["one flow", "split"])
@pytest.mark.parametrize(
    "parents",
    [(), ("HEAD",), (PLAN_BRANCH, "HEAD")],
    ids=["at the change", "taken back", "joined"],
)
def test_a_history_that_holds_the_code_is_not_published(repo: Path, parents: tuple[str, ...], split: bool) -> None:
    if split:
        _split_record(str(repo), PLAN_BRANCH).write([PART])
    _git(repo, "checkout", "-q", "-B", EXECUTION_BRANCH, PLAN_BRANCH)
    _commit(repo, HIDDEN, "hidden\n")
    hidden = _git(repo, "rev-parse", "HEAD")
    _git(repo, "branch", "-f", PLAN_BRANCH, _tree_of_the_plan_after(repo, *parents) if parents else hidden)
    assert _git(repo, "merge-base", "--is-ancestor", hidden, PLAN_BRANCH) == ""

    assert _start_stage_3_again(repo) is None

    assert hidden not in _git(repo.parent / "origin.git", "rev-list", PLAN_BRANCH).split()
    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))
    assert (readiness.ready, readiness.out_of_scope_files) == (False, (HIDDEN,))


def test_code_inside_a_merge_of_the_target_is_not_published(repo: Path) -> None:
    _git(repo, "checkout", "-q", PLAN_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "--no-commit", "main")
    (repo / HIDDEN).write_text("hidden\n")
    _git(repo, "add", "--", HIDDEN)
    _git(repo, "commit", "-q", "-m", "sync: merge main")

    assert _start_stage_3_again(repo) is None
    assert "src/of_main.py" in _published_files(repo) and HIDDEN not in _published_files(repo)


def test_a_merged_child_change_taken_back_locally_stays_published(repo: Path) -> None:
    _publish_child_code(repo)
    _git(repo, "rm", "-q", "--", CHILD)
    _git(repo, "commit", "-q", "-m", "take the child back")

    assert _start_stage_3_again(repo) is None
    assert {CHILD, "src/of_main.py"} <= _published_files(repo)


def test_code_on_a_plan_branch_origin_does_not_know_stops_with_the_reason(repo: Path) -> None:
    _git(repo, "checkout", "-q", PLAN_BRANCH)
    _commit(repo, HIDDEN, "hidden\n")
    _git(repo, "push", "-q", "origin", f":refs/heads/{PLAN_BRANCH}")

    failure = _start_stage_3_again(repo)

    assert failure is not None and HIDDEN in str(failure.error) and "is not on origin" in str(failure.error)
    assert not _git(repo, "ls-remote", "origin", f"refs/heads/{PLAN_BRANCH}")


@pytest.mark.parametrize("split", [False, True], ids=["one part", "with a merged child"])
def test_unpushed_plan_commits_are_still_published(repo: Path, split: bool) -> None:
    if split:
        _publish_child_code(repo)
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "src/added_by_main.py", "main\n")
    _git(repo, "rm", "-q", "--", TAKEN)
    _git(repo, "commit", "-q", "-m", "delete on main")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", PLAN_BRANCH)
    _commit(repo, PLAN_FILE, "plan\n")
    _commit(repo, LEDGER_ROW, "{}\n")
    _git(repo, "merge", "-q", "--no-ff", "-m", "sync: merge main", "main")
    unpushed = _git(repo, "rev-parse", "HEAD")

    assert _start_stage_3_again(repo) is None
    assert _git(repo.parent / "origin.git", "merge-base", "--is-ancestor", unpushed, PLAN_BRANCH) == ""
    assert {PLAN_FILE, LEDGER_ROW, "src/of_main.py"} <= _published_files(repo)
    assert (CHILD in _published_files(repo)) is split


def _forge_a_leftover_record(repo: Path, branch: str, head: str, tip: str = "main") -> None:
    _git(repo, "update-ref", f"{RECORDED_HEAD_REF_PREFIX}{branch}", head)
    _git(repo, "update-ref", f"{MERGED_TIP_REF_PREFIX}{branch}", tip)


def _is_published(repo: Path, commit: str, branch: str = PLAN_BRANCH) -> bool:
    return commit in _git(repo.parent / "origin.git", "rev-list", branch).split()


@pytest.mark.parametrize("split", [False, True], ids=["one flow", "split"])
@pytest.mark.parametrize("moved", [False, True], ids=["plan branch in place", "plan branch moved too"])
@pytest.mark.parametrize(
    "parents", [(), ("HEAD",), (PLAN_BRANCH, "HEAD")], ids=["at the change", "taken back", "joined"]
)
def test_a_forged_leftover_merge_record_publishes_no_code(
    repo: Path, parents: tuple[str, ...], moved: bool, split: bool
) -> None:
    if split:
        _split_record(str(repo), PLAN_BRANCH).write([PART])
    _git(repo, "checkout", "-q", "-B", EXECUTION_BRANCH, PLAN_BRANCH)
    _commit(repo, HIDDEN, "hidden\n")
    hidden = _git(repo, "rev-parse", "HEAD")
    forged = _tree_of_the_plan_after(repo, *parents) if parents else hidden
    _forge_a_leftover_record(repo, PLAN_BRANCH, forged)
    if moved:
        _git(repo, "branch", "-f", PLAN_BRANCH, hidden)

    assert _start_stage_3_again(repo) is None

    assert not _is_published(repo, hidden) and "src/of_main.py" in _published_files(repo)
    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))
    assert (readiness.ready, readiness.out_of_scope_files) == (False, (HIDDEN,))


def test_a_forged_leftover_merge_record_publishes_no_code_on_the_branch_of_a_part(repo: Path) -> None:
    _split_record(str(repo), PLAN_BRANCH).write([PART])
    context: FlowContext = _context_of_a_part(repo)
    hidden = _git(repo, "rev-parse", "HEAD")
    _forge_a_leftover_record(repo, PART, hidden, PLAN_BRANCH)
    _move_target(repo, PLAN_BRANCH, PLAN_FILE)

    assert at_stage_boundary(context, FlowStage.EXECUTE, SyncBoundary.STAGE_START) is None

    published = _git(repo.parent / "origin.git", "ls-tree", "-r", "--name-only", PART).splitlines()
    assert PLAN_FILE in published and not _is_published(repo, hidden, PART)
    assert stage5._check_stage5_readiness(context).out_of_scope_files == (HIDDEN,)


@pytest.mark.parametrize("flow", ["one flow", "split", "part"])
def test_a_forged_record_behind_a_staged_deletion_publishes_no_code(repo: Path, flow: str) -> None:
    if flow != "one flow":
        _split_record(str(repo), PLAN_BRANCH).write([PART])
    context = _context_of_a_part(repo) if flow == "part" else _context(repo, scope=[OWN])
    branch, target = (PART, PLAN_BRANCH) if flow == "part" else (PLAN_BRANCH, "main")
    _git(repo, "checkout", "-q", branch)
    _commit(repo, HIDDEN, "hidden\n")
    hidden = _git(repo, "rev-parse", "HEAD")
    _forge_a_leftover_record(repo, branch, hidden, target)
    _git(repo, "rm", "-q", "--", HIDDEN)
    _move_target(repo, target, PLAN_FILE)

    failure = at_stage_boundary(context, FlowStage.EXECUTE, SyncBoundary.STAGE_START)

    assert failure is not None and "uncommitted tracked changes" in str(failure.error)
    assert not _is_published(repo, hidden, branch)


@pytest.mark.parametrize("parents", [(), ("HEAD",)], ids=["parentless", "single parent"])
def test_an_honest_leftover_merge_record_puts_the_plan_branch_back_and_keeps_its_commits(
    repo: Path, parents: tuple[str, ...]
) -> None:
    _git(repo, "checkout", "-q", PLAN_BRANCH)
    _commit(repo, PLAN_FILE, "plan\n")
    recorded = _git(repo, "rev-parse", "HEAD")
    stray = _tree_of_the_plan_after(repo, *parents)
    _git(repo, "reset", "-q", "--hard", stray)
    _forge_a_leftover_record(repo, PLAN_BRANCH, recorded)

    assert _start_stage_3_again(repo) is None

    assert _is_published(repo, recorded) and not _is_published(repo, stray)
    assert {PLAN_FILE, "src/of_main.py"} <= _published_files(repo)
    assert _git(repo, "for-each-ref", "refs/holon/merge-record/") == ""


@pytest.mark.parametrize("stage", [FlowStage.PLAN, FlowStage.EXECUTE])
def test_an_honest_record_of_a_branch_that_holds_the_target_already_does_not_stop_the_flow(
    repo: Path, stage: FlowStage
) -> None:
    _split_record(str(repo), PLAN_BRANCH).write([PART])
    _publish_child_code(repo)
    published = _git(repo, "rev-parse", "HEAD")
    _move_target(repo)
    _git(repo, "reset", "-q", "--hard", "HEAD^")
    _git(repo, "merge", "-q", "--no-ff", "-m", "sync: merge main", "origin/main")
    recorded = _git(repo, "rev-parse", "HEAD")
    _git(repo, "merge", "-q", "--no-ff", "-m", "sync: take in the part", published)
    _git(repo, "reset", "-q", "--hard", _git(repo, "commit-tree", "HEAD^{tree}", "-p", published, "-m", "stray"))
    _forge_a_leftover_record(repo, PLAN_BRANCH, recorded, published)
    context = _context(repo, scope=[OWN])

    assert at_stage_boundary(context, stage, SyncBoundary.FLOW_START) is None

    assert _git(repo, "rev-parse", PLAN_BRANCH) == recorded
    assert at_stage_boundary(context, stage, SyncBoundary.STAGE_START) is None


def _move_the_branch(repo: Path, hidden: str) -> None:
    _git(repo, "update-ref", f"refs/heads/{PLAN_BRANCH}", hidden)
    _forge_a_leftover_record(repo, PLAN_BRANCH, hidden, "MERGE_HEAD")


def _replace_the_merged_commit(repo: Path, hidden: str) -> None:
    (repo / ".git" / "MERGE_HEAD").write_text(f"{hidden}\n")
    _forge_a_leftover_record(repo, PLAN_BRANCH, "HEAD", hidden)


@pytest.mark.parametrize("forge", [_move_the_branch, _replace_the_merged_commit])
def test_a_resolver_that_changes_the_open_merge_publishes_no_code(
    repo: Path, forge: Callable[[Path, str], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    _split_record(str(repo), PLAN_BRANCH).write([PART])
    _publish_child_code(repo)
    origin = repo.parent / "origin.git"
    before = _git(origin, "rev-parse", PLAN_BRANCH)
    _commit(repo, HIDDEN, "hidden\n")
    hidden = _git(repo, "rev-parse", "HEAD")
    _git(repo, "reset", "-q", "--hard", "HEAD^")
    is_forging = [True]

    def resolve(worktree: str, code_paths: list[str], _probe: TargetProbe) -> CodeResolution:
        assert code_paths == [CHILD]
        if is_forging:
            is_forging.clear()
            forge(repo, hidden)
        (Path(worktree) / CHILD).write_text("resolved\n")
        _git(repo, "add", "--", CHILD)
        return CodeResolution(resolved=True, tier="fake", attempts=1, test_result="passed")

    monkeypatch.setattr(target_sync_hooks, "_ConflictCodeResolver", lambda *_args: resolve)
    _move_target(repo, path=CHILD)
    context = _context(repo, scope=[OWN])

    failure = at_stage_boundary(context, FlowStage.EXECUTE, SyncBoundary.STAGE_START)

    assert failure is not None and "was changed from" in str(failure.error)
    assert _git(origin, "rev-parse", PLAN_BRANCH) == before

    assert at_stage_boundary(context, FlowStage.EXECUTE, SyncBoundary.STAGE_START) is None
    assert _git(origin, "rev-parse", PLAN_BRANCH) != before and not _is_published(repo, hidden)
