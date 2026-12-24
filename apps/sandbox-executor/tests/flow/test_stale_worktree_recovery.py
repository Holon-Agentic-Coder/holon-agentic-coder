from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from sandbox_executor.flow import FlowContext, FlowStage
from sandbox_executor.flow.resume_guard import _resume_context_error
from sandbox_executor.flow.stale_worktree import _inspect_stale_worktree, _recover_stale_worktree

from tests.process_helpers import checked_git

BRANCH = "I-1-x/P-2-y/E-3-z/_"
LEDGER = "holon-knowledge/ledger/executions.jsonl"


def _commit_detached(repo: Path, where: Path, changes: dict[str, str | None], message: str) -> str:
    checked_git(repo, "worktree", "add", "-q", "--detach", str(where), BRANCH)
    for name, content in changes.items():
        if content is None:
            (where / name).unlink()
        else:
            (where / name).parent.mkdir(parents=True, exist_ok=True)
            (where / name).write_text(content, encoding="utf-8")
    checked_git(where, "add", "-A")
    checked_git(where, "commit", "-qm", message)
    return checked_git(where, "rev-parse", "HEAD")


def _move_branch_under_the_flow_worktree(repo: Path, where: Path, changes: dict[str, str | None]) -> str:
    old = checked_git(repo, "rev-parse", BRANCH)
    new = _commit_detached(repo, where, changes, f"commit in {where.name}")
    checked_git(repo, "update-ref", f"refs/heads/{BRANCH}", new, old)
    checked_git(repo, "worktree", "remove", "--force", str(where))
    return new


@pytest.fixture
def flow(tmp_path: Path) -> Path:
    path = tmp_path / "flow"
    subprocess.run(["git", "init", "-q", "-b", BRANCH, str(path)], capture_output=True, check=True)
    (path / LEDGER).parent.mkdir(parents=True)
    (path / LEDGER).write_text('{"execution_id": "E-1"}\n', encoding="utf-8")
    (path / "app.py").write_text("print('one')\n", encoding="utf-8")
    (path / "old name.txt").write_text("retired\n", encoding="utf-8")
    (path / "other.txt").write_text("untouched\n", encoding="utf-8")
    checked_git(path, "add", "-A")
    checked_git(path, "commit", "-qm", "first")
    return path


@pytest.fixture
def stale(flow: Path, tmp_path: Path) -> Path:
    resolver_fix = {"app.py": "print('fixed')\n", "added file.py": "NEW = 1\n", "old name.txt": None}
    _move_branch_under_the_flow_worktree(flow, tmp_path / "resolver", resolver_fix)
    return flow


def _snapshot(worktree: Path) -> tuple[str, ...]:
    files = sorted(p for p in worktree.rglob("*") if p.is_file() and ".git" not in p.parts)
    contents = tuple(f"{p.relative_to(worktree)}={p.read_bytes()!r}" for p in files)
    return (
        checked_git(worktree, "status", "--porcelain=v2", "--untracked-files=all"),
        checked_git(worktree, "diff", "--cached", "--binary"),
        checked_git(worktree, "rev-parse", "HEAD"),
        *contents,
    )


def _is_clean_at_head(worktree: Path) -> bool:
    return checked_git(worktree, "status", "--porcelain", "--untracked-files=all") == ""


def test_a_stale_index_equal_to_the_reverse_of_the_branch_advance_is_brought_to_the_head(stale: Path) -> None:
    head = checked_git(stale, "rev-parse", "HEAD")
    assert not _is_clean_at_head(stale)
    logs: list[str] = []

    assert _recover_stale_worktree(str(stale), False, logs.append)

    assert _is_clean_at_head(stale)
    assert checked_git(stale, "rev-parse", "HEAD") == head
    assert (stale / "app.py").read_text(encoding="utf-8") == "print('fixed')\n"
    assert (stale / "added file.py").exists() and not (stale / "old name.txt").exists()
    assert any("brought 3 path(s) to HEAD, which is 1 commit(s) ahead" in line for line in logs)


def test_a_stale_index_under_a_later_ledger_commit_is_brought_to_the_head(stale: Path, tmp_path: Path) -> None:
    _move_branch_under_the_flow_worktree(stale, tmp_path / "ledger", {LEDGER: '{"execution_id": "E-2"}\n'})
    logs: list[str] = []

    assert _recover_stale_worktree(str(stale), False, logs.append)

    assert _is_clean_at_head(stale)
    assert '"E-2"' in (stale / LEDGER).read_text(encoding="utf-8")
    assert any("2 commit(s) ahead" in line for line in logs)


def _edit_a_tracked_file(worktree: Path) -> None:
    (worktree / "other.txt").write_text("operator edit\n", encoding="utf-8")


def _stage_a_real_change(worktree: Path) -> None:
    _edit_a_tracked_file(worktree)
    checked_git(worktree, "add", "other.txt")


def _put_an_untracked_file_at_an_added_path(worktree: Path) -> None:
    (worktree / "added file.py").write_text("operator scratch\n", encoding="utf-8")


def _edit_a_stale_path(worktree: Path) -> None:
    (worktree / "app.py").write_text("print('operator')\n", encoding="utf-8")


def _stage_a_different_content_at_a_stale_path(worktree: Path) -> None:
    _edit_a_stale_path(worktree)
    checked_git(worktree, "add", "app.py")


@pytest.mark.parametrize(
    ("extra_change", "reason"),
    [
        (_edit_a_tracked_file, "paths changed after staging: other.txt"),
        (_stage_a_real_change, "not the content of one of the last"),
        (_put_an_untracked_file_at_an_added_path, "untracked files are in the way of the branch head: added file.py"),
        (_edit_a_stale_path, "paths changed after staging: app.py"),
        (_stage_a_different_content_at_a_stale_path, "not the content of one of the last"),
    ],
)
def test_a_stale_index_with_any_further_change_is_left_as_it_is_and_reported(stale: Path, extra_change, reason) -> None:
    extra_change(stale)
    before = _snapshot(stale)
    logs: list[str] = []

    assert not _recover_stale_worktree(str(stale), False, logs.append)

    assert _snapshot(stale) == before
    assert any("left untouched" in line and reason in line for line in logs)


def test_a_detached_stale_worktree_is_left_as_it_is(stale: Path) -> None:
    checked_git(stale, "checkout", "-q", "--detach")
    before = _snapshot(stale)

    verdict = _inspect_stale_worktree(str(stale))

    assert verdict is not None and not verdict.recoverable
    assert verdict.reason == "HEAD is detached"
    assert _snapshot(stale) == before


def test_a_dry_run_only_reports(stale: Path) -> None:
    before = _snapshot(stale)
    logs: list[str] = []

    assert not _recover_stale_worktree(str(stale), True, logs.append)

    assert _snapshot(stale) == before
    assert any(line.startswith("Dry run:") and "would be brought to HEAD" in line for line in logs)


def test_a_clean_worktree_and_a_directory_outside_git_need_nothing(flow: Path, tmp_path: Path) -> None:
    logs: list[str] = []

    assert _inspect_stale_worktree(str(flow)) is None
    assert _inspect_stale_worktree(str(tmp_path / "absent")) is None
    assert not _recover_stale_worktree(str(tmp_path), False, logs.append)
    assert logs == []


def test_after_recovery_the_resume_checks_pass_with_an_unpushed_commit_on_the_branch(stale: Path) -> None:
    context = FlowContext(target_worktree=str(stale), intent_data={"slug": "x"}, execution_branch=BRANCH)

    assert _resume_context_error(context, FlowStage.REVIEW) is None

    assert _is_clean_at_head(stale)
    assert any("1 commit(s) ahead" in line for line in context.logs)
    assert checked_git(stale, "log", "--oneline", f"{BRANCH}", "--not", "--remotes") != ""
    assert checked_git(stale, "symbolic-ref", "--short", "HEAD") == BRANCH
