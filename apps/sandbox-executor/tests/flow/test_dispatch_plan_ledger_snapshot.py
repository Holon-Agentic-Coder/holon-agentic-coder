from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.dispatch import _dispatch_role
from sandbox_executor.plan_ledger_agent_edit import RolePlanLedgerEditError

from tests.flow.helpers import _configure_identity, _git

PLANS = "holon-knowledge/ledger/plans.jsonl"
PENDING_FRAGMENT = "holon-knowledge/ledger/pending/plans/I-1-x.jsonl"
NEW_FRAGMENT = "holon-knowledge/ledger/pending/plans/forged.jsonl"
COMMITTED_ROW = {"plan_id": "P-2-y", "intent_branch": "I-1-x/_", "ledger_revision": 1, "touch_set": ["src/app.py"]}
FORGED_ROW = {**COMMITTED_ROW, "ledger_revision": 7, "touch_set": ["src/app.py", "src/stray.py"]}
ROLES = ["planner", "executor", "review-loop", "resolver", "conflict-resolver"]
RESULT_FILE_ROLES = {"review-loop", "resolver", "conflict-resolver"}
Write = Callable[[Path], None]


def _row_line(row: dict[str, Any]) -> str:
    return json.dumps(row) + "\n"


def _append(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(_row_line(row))


def _stage_a_canonical_edit(work: Path) -> None:
    _append(work / PLANS, FORGED_ROW)
    _git(work, "add", PLANS)


def _leave_an_unstaged_pending_edit(work: Path) -> None:
    _append(work / PENDING_FRAGMENT, FORGED_ROW)


def _add_an_untracked_fragment(work: Path) -> None:
    _append(work / NEW_FRAGMENT, FORGED_ROW)


WRITES = [
    pytest.param(_stage_a_canonical_edit, id="staged-canonical"),
    pytest.param(_leave_an_unstaged_pending_edit, id="unstaged-pending"),
    pytest.param(_add_an_untracked_fragment, id="untracked-fragment"),
]


@pytest.fixture
def work(flow_repos: tuple[Path, Path]) -> Path:
    host, _origin = flow_repos
    _configure_identity(host)
    (host / PLANS).write_text(_row_line(COMMITTED_ROW), encoding="utf-8")
    _append(host / PENDING_FRAGMENT, COMMITTED_ROW)
    _git(host, "add", "-A")
    _git(host, "commit", "-q", "-m", "plan rows")
    return host


class _WritingRole:
    def __init__(self, write: Write | None) -> None:
        self.write = write
        self.calls = 0

    def __call__(self, role: str, agent: str, model: str, args: list[str], **kwargs: Any) -> int:
        self.calls += 1
        worktree = Path(kwargs["target_worktree"])
        if self.write is not None:
            self.write(worktree)
        if kwargs.get("result_file"):
            Path(kwargs["result_file"]).write_text(json.dumps({"verdict": "resolved"}), encoding="utf-8")
        return 0


def _dispatch(work: Path, role: str, write: Write | None, tmp_path: Path) -> int:
    context = FlowContext(repo_dir=str(work), agent="a", model="m", token_reduce=False, dispatcher=_WritingRole(write))
    result_file = str(tmp_path / f"{role}-result.json") if role in RESULT_FILE_ROLES else None
    return _dispatch_role(context, role, [], result_file=result_file)


def _plans_state(work: Path) -> tuple[str, str, str]:
    staged = _git(work, "ls-files", "-s", "--", "holon-knowledge/ledger")
    status = _git(work, "status", "--porcelain", "--untracked-files=all", "--", "holon-knowledge/ledger")
    texts = "".join(path.read_text() for path in sorted((work / "holon-knowledge/ledger").rglob("*.jsonl")))
    return staged, status, texts


@pytest.mark.parametrize("write", WRITES)
@pytest.mark.parametrize("role", ROLES)
def test_a_role_that_changes_the_plans_ledger_is_restored_and_halted_naming_the_row(
    work: Path, tmp_path: Path, role: str, write: Write
) -> None:
    before = _plans_state(work)

    with pytest.raises(RolePlanLedgerEditError) as refused:
        _dispatch(work, role, write, tmp_path)

    assert str(refused.value) == f"role {role} changed the plans ledger: P-2-y revision 7 (added); restored"
    assert _plans_state(work) == before
    assert not (work / NEW_FRAGMENT).exists()


@pytest.mark.parametrize("role", ROLES)
def test_a_role_that_leaves_the_plans_ledger_alone_passes_unchanged(work: Path, tmp_path: Path, role: str) -> None:
    def write_code(worktree: Path) -> None:
        (worktree / "src" / "app.py").write_text("print('changed')\n", encoding="utf-8")

    assert _dispatch(work, role, write_code, tmp_path) == 0
    assert "src/app.py" in _git(work, "status", "--porcelain")


def test_a_changed_row_is_named_as_changed(work: Path, tmp_path: Path) -> None:
    def rewrite_the_committed_row(worktree: Path) -> None:
        (worktree / PLANS).write_text(_row_line({**COMMITTED_ROW, "touch_set": ["src/stray.py"]}), encoding="utf-8")

    with pytest.raises(RolePlanLedgerEditError, match=r"P-2-y revision 1 \(changed\); restored"):
        _dispatch(work, "executor", rewrite_the_committed_row, tmp_path)
    assert (work / PLANS).read_text(encoding="utf-8") == _row_line(COMMITTED_ROW)


def test_a_removed_row_is_named_as_removed(work: Path, tmp_path: Path) -> None:
    def drop_the_pending_row(worktree: Path) -> None:
        (worktree / PENDING_FRAGMENT).unlink()

    with pytest.raises(RolePlanLedgerEditError, match=r"P-2-y revision 1 \(removed\); restored"):
        _dispatch(work, "planner", drop_the_pending_row, tmp_path)
    assert (work / PENDING_FRAGMENT).read_text(encoding="utf-8") == _row_line(COMMITTED_ROW)


def test_uncommitted_plans_rows_present_before_the_role_are_kept(work: Path, tmp_path: Path) -> None:
    engine_row = {**COMMITTED_ROW, "ledger_revision": 2}
    _append(work / NEW_FRAGMENT, engine_row)
    before = _plans_state(work)

    assert _dispatch(work, "review-loop", None, tmp_path) == 0
    assert _plans_state(work) == before


def test_a_role_that_switches_branches_is_judged_against_its_new_head(work: Path, tmp_path: Path) -> None:
    def branch_and_commit(worktree: Path) -> None:
        _git(worktree, "checkout", "-q", "-B", "I-1-x/P-2-y/E-3-z/_")
        (worktree / "src" / "app.py").write_text("print('executed')\n", encoding="utf-8")
        _git(worktree, "commit", "-q", "-am", "execution work")

    assert _dispatch(work, "executor", branch_and_commit, tmp_path) == 0
    assert _git(work, "status", "--porcelain", "--", "holon-knowledge") == ""


def test_a_failed_dispatch_still_restores_the_plans_ledger(work: Path, tmp_path: Path) -> None:
    def write_then_crash(worktree: Path) -> None:
        _add_an_untracked_fragment(worktree)
        raise RuntimeError("container crashed")

    with pytest.raises(RolePlanLedgerEditError):
        _dispatch(work, "executor", write_then_crash, tmp_path)
    assert not (work / NEW_FRAGMENT).exists()
