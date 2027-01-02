from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint.review_loop_commit import CommitCallbacks, CommitOptions, _commit_resolution
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review import loop_iteration, loop_resolver_step, streaming_drops
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs
from sandbox_executor.flow.review.consolidated_verification import _ConsolidatedTreeVerdict
from sandbox_executor.flow.review.local_tests import _ReviewTestGate
from sandbox_executor.flow.review.loop_runtime import _LoopRuntime
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.resolver import DispositionRecorder, ResolverOutcome
from sandbox_executor.flow.review.streaming_consolidation import _consolidated_message, _Issue
from sandbox_executor.flow.review.streaming_dispatch import _StreamingConfig, _StreamingCoordinator
from sandbox_executor.review_report import FindingDisposition, FindingRow
from sandbox_executor.review_target import ReviewTarget

from tests.flow.review.test_loop_out_of_touch_set import IN_SCOPE, PLAN_ROW, _seed_plan_rows
from tests.flow.review.test_touch_set_rollback_and_escalation import TEST_REQUEST, _make_runtime
from tests.process_helpers import checked_git
from tests.review_flow_repo import flow_worktree_copy

_BRANCH = "I-1-x/P-1-test/E-1-test/_"
_LEFTOVER = "holon-knowledge/kb/failure_modes/KB-failure-0a1b2c3d.json"


_SEPARATE_FIX = FindingDisposition(
    id="FIND-3", severity="important", path="src/b.py", line=1, summary="three", disposition="applied"
)


def _init_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Holon Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@holon.com")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
    (repo / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
    checked_git(repo, "init", "-q", "-b", "main")
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-q", "-m", "seed")
    checked_git(repo, "checkout", "-q", "-b", _BRANCH)
    return repo, checked_git(repo, "rev-parse", "HEAD")


def _callbacks() -> CommitCallbacks:
    return CommitCallbacks(
        run_cmd=partial(subprocess.run, text=True, capture_output=True),
        verify_before_push=lambda _r, _i: (True, True, None),
        checked=lambda cmd, cwd, _s: subprocess.run(cmd, cwd=cwd, check=True, text=True, capture_output=True),
        restore_budget_config=lambda _r, _i: None,
        log_stderr=lambda _m: None,
    )


def _pair(path_a: str = "src/a.py", path_b: str = "src/a.py") -> tuple[FindingDisposition, FindingDisposition]:
    return (
        FindingDisposition(
            id="FIND-1", severity="important", path=path_a, line=1, summary="one", disposition="applied"
        ),
        FindingDisposition(id="FIND-2", severity="important", path=path_b, line=2, summary="two", disposition="open"),
    )


def _commit_shared_pair_and_separate_fix(
    repo: Path, base: str, shared: str, separate_path: str = "src/b.py"
) -> tuple[dict[str, FindingDisposition], str, str | None]:
    updated, head, lint_ok, tests_ok, err = _commit_resolution(
        str(repo),
        _BRANCH,
        1,
        (*_pair(shared, shared), replace(_SEPARATE_FIX, path=separate_path)),
        CommitOptions(pre_resolver_head=base),
        callbacks=_callbacks(),
    )
    assert lint_ok is tests_ok is (head != base)
    return {d.id: d for d in updated}, head, err


def _assert_everything_held_back(repo: Path, base: str, shared: str) -> None:
    by_id, head, err = _commit_shared_pair_and_separate_fix(repo, base, shared)
    assert err is None and head == base == checked_git(repo, "rev-parse", "HEAD")
    assert all(d.disposition == "open" and d.commit_sha is None for d in by_id.values())
    assert all(shared in (by_id[key].evidence or "") for key in ("FIND-1", "FIND-3"))


def test_single_file_both_uncommitted_in_same_file_leaves_both_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    (repo / "src" / "a.py").write_text("a = 2\nhalf = True\n", encoding="utf-8")

    updated, head, _lint, _tests, err = _commit_resolution(
        str(repo), _BRANCH, 1, _pair(), CommitOptions(pre_resolver_head=base), callbacks=_callbacks()
    )

    assert err is None and head == base
    assert checked_git(repo, "rev-parse", "HEAD") == base
    assert (repo / "src" / "a.py").read_text(encoding="utf-8") == "a = 1\n"
    assert checked_git(repo, "status", "--porcelain") == ""
    assert all(d.disposition == "open" and d.commit_sha is None for d in updated)
    assert all("0 commits" in (d.evidence or "") and "src/a.py" in (d.evidence or "") for d in updated)


def test_single_file_one_committed_and_half_uncommitted_same_file_lands_only_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    (repo / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
    checked_git(repo, "add", "src/a.py")
    checked_git(repo, "commit", "-q", "-m", "fix one")
    (repo / "src" / "a.py").write_text("a = 2\nhalf_two = True\n", encoding="utf-8")

    updated, head, lint_ok, tests_ok, err = _commit_resolution(
        str(repo), _BRANCH, 1, _pair(), CommitOptions(pre_resolver_head=base), callbacks=_callbacks()
    )

    assert err is None and lint_ok and tests_ok and head != base
    assert checked_git(repo, "show", f"{head}:src/a.py", strip=False) == "a = 2\n"
    msg = checked_git(repo, "log", "-1", "--format=%B", head)
    assert "FIND-1" in msg and "FIND-2" not in msg
    by_id = {d.id: d for d in updated}
    assert by_id["FIND-1"].disposition == "applied" and by_id["FIND-1"].commit_sha == head
    assert by_id["FIND-2"].disposition == "open" and by_id["FIND-2"].commit_sha is None


def test_single_file_one_committed_and_half_uncommitted_other_file_lands_only_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    leftover = repo / _LEFTOVER
    leftover.parent.mkdir(parents=True, exist_ok=True)
    leftover.write_text('{"id": "KB-failure-0a1b2c3d"}\n', encoding="utf-8")
    (repo / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
    checked_git(repo, "add", "src/a.py")
    checked_git(repo, "commit", "-q", "-m", "fix one")
    (repo / "src" / "b.py").write_text("b = 99\n", encoding="utf-8")
    (repo / "src" / "extra.py").write_text("extra = 1\n", encoding="utf-8")

    updated, head, lint_ok, tests_ok, err = _commit_resolution(
        str(repo), _BRANCH, 1, _pair(), CommitOptions(pre_resolver_head=base), callbacks=_callbacks()
    )

    assert err is None and lint_ok and tests_ok and head != base
    assert checked_git(repo, "show", f"{head}:src/a.py", strip=False) == "a = 2\n"
    assert checked_git(repo, "show", f"{head}:src/b.py", strip=False) == "b = 1\n"
    assert not (repo / "src" / "extra.py").exists()
    assert leftover.exists()
    msg = checked_git(repo, "log", "-1", "--format=%B", head)
    assert "FIND-1" in msg and "FIND-2" not in msg
    assert next(d for d in updated if d.id == "FIND-1").disposition == "applied"
    assert next(d for d in updated if d.id == "FIND-2").disposition == "open"


def test_single_file_half_of_two_committed_after_one_in_same_file_leaves_both_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    (repo / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
    checked_git(repo, "add", "src/a.py")
    checked_git(repo, "commit", "-q", "-m", "fix one")
    (repo / "src" / "a.py").write_text("a = 2\nhalf = True\n", encoding="utf-8")
    checked_git(repo, "add", "src/a.py")
    checked_git(repo, "commit", "-q", "-m", "half of two")

    updated, head, _lint, _tests, err = _commit_resolution(
        str(repo), _BRANCH, 1, _pair(), CommitOptions(pre_resolver_head=base), callbacks=_callbacks()
    )

    assert err is None and head == base
    assert checked_git(repo, "rev-parse", "HEAD") == base
    assert (repo / "src" / "a.py").read_text(encoding="utf-8") == "a = 1\n"
    assert all(d.disposition == "open" and d.commit_sha is None for d in updated)
    assert all("2 commits" in (d.evidence or "") for d in updated)


def test_single_file_half_of_two_committed_after_one_in_other_file_leaves_both_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    (repo / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
    checked_git(repo, "add", "src/a.py")
    checked_git(repo, "commit", "-q", "-m", "fix one")
    (repo / "src" / "b.py").write_text("b = 99\n", encoding="utf-8")
    checked_git(repo, "add", "src/b.py")
    checked_git(repo, "commit", "-q", "-m", "half of two in other file")

    updated, head, _lint, _tests, err = _commit_resolution(
        str(repo), _BRANCH, 1, _pair(), CommitOptions(pre_resolver_head=base), callbacks=_callbacks()
    )

    assert err is None and head == base
    assert checked_git(repo, "rev-parse", "HEAD") == base
    assert (repo / "src" / "a.py").read_text(encoding="utf-8") == "a = 1\n"
    assert (repo / "src" / "b.py").read_text(encoding="utf-8") == "b = 1\n"
    assert all(d.disposition == "open" and d.commit_sha is None for d in updated)
    assert all("2 commits" in (d.evidence or "") for d in updated)


def test_single_file_both_uncommitted_in_two_files_leaves_both_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    (repo / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
    (repo / "src" / "b.py").write_text("b = 99\n", encoding="utf-8")

    updated, head, _lint, _tests, err = _commit_resolution(
        str(repo), _BRANCH, 1, _pair(), CommitOptions(pre_resolver_head=base), callbacks=_callbacks()
    )

    assert err is None and head == base
    assert checked_git(repo, "rev-parse", "HEAD") == base
    assert (repo / "src" / "a.py").read_text(encoding="utf-8") == "a = 1\n"
    assert (repo / "src" / "b.py").read_text(encoding="utf-8") == "b = 1\n"
    assert all(d.disposition == "open" and d.commit_sha is None for d in updated)
    assert all("0 commits" in (d.evidence or "") for d in updated)


def test_multi_file_resolver_keeps_applied_file_when_open_is_in_other_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    (repo / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")

    updated, head, lint_ok, tests_ok, err = _commit_resolution(
        str(repo),
        _BRANCH,
        1,
        _pair("src/a.py", "src/b.py"),
        CommitOptions(pre_resolver_head=base),
        callbacks=_callbacks(),
    )

    assert err is None and lint_ok and tests_ok and head != base
    assert checked_git(repo, "show", f"{head}:src/a.py", strip=False) == "a = 2\n"
    msg = checked_git(repo, "log", "-1", "--format=%B", head)
    assert "FIND-1" in msg and "FIND-2" not in msg
    assert next(d for d in updated if d.id == "FIND-1").disposition == "applied"
    assert next(d for d in updated if d.id == "FIND-2").disposition == "open"


@pytest.mark.parametrize("committed", [False, True], ids=["uncommitted", "committed"])
def test_multi_file_resolver_holds_back_everything_when_content_moves_into_a_shared_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, committed: bool
) -> None:
    repo, _seed = _init_repo(tmp_path, monkeypatch)
    ledger = repo / "holon-knowledge" / "ledger" / "executions.jsonl"
    ledger.parent.mkdir(parents=True)
    ledger.write_text('{"action_id": "ACT-SEED"}\n', encoding="utf-8")
    (repo / "src" / "b.py").write_text("b = 1\nmoved = 'content'\n", encoding="utf-8")
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-q", "-m", "track ledger")
    base = checked_git(repo, "rev-parse", "HEAD")
    (repo / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
    (repo / "src" / "a.py").write_text("a = 1\nmoved = 'content'\n", encoding="utf-8")
    if committed:
        checked_git(repo, "commit", "-q", "-a", "-m", "fix one and three")
    rows = '{"action_id": "ACT-SEED"}\n{"action_id": "ACT-PENDING"}\n'
    ledger.write_text(rows, encoding="utf-8")

    _assert_everything_held_back(repo, base, "src/a.py")

    assert checked_git(repo, "diff", "--name-only", base) == "holon-knowledge/ledger/executions.jsonl"
    assert ledger.read_text(encoding="utf-8") == rows


@pytest.mark.parametrize("state", ["untracked", "staged", "staged_then_edited"])
def test_multi_file_resolver_removes_a_new_shared_file_and_holds_back_the_separate_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    (repo / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")
    (repo / "src" / "new.py").write_text("n = 1\nhalf = True\n", encoding="utf-8")
    if state != "untracked":
        checked_git(repo, "add", "src/new.py")
    if state == "staged_then_edited":
        (repo / "src" / "new.py").write_text("n = 2\nhalf = True\n", encoding="utf-8")

    _assert_everything_held_back(repo, base, "src/new.py")

    assert not (repo / "src" / "new.py").exists()
    assert (repo / "src" / "b.py").read_text(encoding="utf-8") == "b = 1\n"
    assert checked_git(repo, "status", "--porcelain") == ""


def test_multi_file_resolver_restores_a_shared_file_renamed_to_another_shared_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    (repo / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")
    (repo / "src" / "a.py").rename(repo / "src" / "new.py")

    updated, head, _lint_ok, _tests_ok, err = _commit_resolution(
        str(repo),
        _BRANCH,
        1,
        (*_pair("src/a.py", "src/a.py"), *_pair("src/new.py", "src/new.py"), _SEPARATE_FIX),
        CommitOptions(pre_resolver_head=base),
        callbacks=_callbacks(),
    )

    assert err is None and head == base == checked_git(repo, "rev-parse", "HEAD")
    assert all(d.disposition == "open" and d.commit_sha is None for d in updated)
    assert (repo / "src" / "a.py").read_text(encoding="utf-8") == "a = 1\n"
    assert not (repo / "src" / "new.py").exists()
    assert checked_git(repo, "status", "--porcelain") == ""


def test_multi_file_resolver_undoes_the_committed_fix_of_a_shared_file_with_a_non_ascii_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    shared = "src/gr\u00f6\u00dfe.py"
    (repo / shared).write_text("size = 2\n", encoding="utf-8")
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-q", "-m", "fix one")
    (repo / shared).write_text("size = 2\nhalf = True\n", encoding="utf-8")
    (repo / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")

    _assert_everything_held_back(repo, base, shared)

    assert not (repo / shared).exists()
    assert checked_git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("committed", [False, True], ids=["uncommitted", "committed"])
def test_multi_file_resolver_restores_the_half_edit_of_a_tracked_failure_mode_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, committed: bool
) -> None:
    repo, _seed = _init_repo(tmp_path, monkeypatch)
    record = repo / _LEFTOVER
    record.parent.mkdir(parents=True)
    record.write_text('{"count": 1}\n', encoding="utf-8")
    checked_git(repo, "add", _LEFTOVER)
    checked_git(repo, "commit", "-q", "-m", "track record")
    base = checked_git(repo, "rev-parse", "HEAD")
    if committed:
        record.write_text('{"count": 2}\n', encoding="utf-8")
        checked_git(repo, "commit", "-q", "-a", "-m", "fix one")
    record.write_text('{"count": 3, "half": true}\n', encoding="utf-8")
    (repo / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")

    _assert_everything_held_back(repo, base, _LEFTOVER)

    assert record.read_text(encoding="utf-8") == '{"count": 1}\n'
    assert checked_git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("state", ["unstaged", "staged", "committed"])
@pytest.mark.parametrize("replaced", ["file", "directory"])
def test_multi_file_resolver_restores_a_file_and_a_directory_that_took_each_others_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replaced: str, state: str
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    taken = repo / "src" / "a.py" if replaced == "file" else repo / "src"
    if replaced == "file":
        taken.unlink()
        (taken / "sub").mkdir(parents=True)
        (taken / "sub" / "part.py").write_text("p = 1\n", encoding="utf-8")
    else:
        shutil.rmtree(taken)
        taken.write_text("flat = 1\n", encoding="utf-8")
    if state != "unstaged":
        checked_git(repo, "add", "-A")
    if state == "committed":
        checked_git(repo, "commit", "-q", "-m", "fix one")

    _assert_everything_held_back(repo, base, "src/a.py")

    assert (repo / "src" / "a.py").read_text(encoding="utf-8") == "a = 1\n"
    assert (repo / "src" / "b.py").read_text(encoding="utf-8") == "b = 1\n"
    assert checked_git(repo, "status", "--porcelain") == ""


def test_discard_keeps_a_staged_new_failure_mode_record_as_an_untracked_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    record = repo / _LEFTOVER
    record.parent.mkdir(parents=True)
    record.write_text('{"count": 1}\n', encoding="utf-8")
    checked_git(repo, "add", _LEFTOVER)
    (repo / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")

    _updated, head, _lint_ok, _tests_ok, err = _commit_resolution(
        str(repo), _BRANCH, 1, _pair(), CommitOptions(pre_resolver_head=base), callbacks=_callbacks()
    )

    assert err is None and head == base
    assert record.read_text(encoding="utf-8") == '{"count": 1}\n'
    assert checked_git(repo, "status", "--porcelain", "--untracked-files=all") == f"?? {_LEFTOVER}"


def test_single_resolver_keeps_applied_file_when_open_is_pathless_ci_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    (repo / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
    dispositions = (
        FindingDisposition(
            id="FIND-1", severity="important", path="src/a.py", line=1, summary="one", disposition="applied"
        ),
        FindingDisposition(
            id="FIND-CI-1", severity="critical", path="", line=None, summary="ci failed", disposition="open"
        ),
    )

    updated, head, lint_ok, tests_ok, err = _commit_resolution(
        str(repo), _BRANCH, 1, dispositions, CommitOptions(pre_resolver_head=base), callbacks=_callbacks()
    )

    assert err is None and lint_ok and tests_ok and head != base
    assert checked_git(repo, "show", f"{head}:src/a.py", strip=False) == "a = 2\n"
    msg = checked_git(repo, "log", "-1", "--format=%B", head)
    assert "FIND-1" in msg and "FIND-CI-1" not in msg
    by_id = {d.id: d for d in updated}
    assert by_id["FIND-1"].disposition == "applied" and by_id["FIND-1"].commit_sha == head
    assert by_id["FIND-CI-1"].disposition == "open" and by_id["FIND-CI-1"].commit_sha is None


def test_consolidated_message_excludes_open_finding_ids() -> None:
    rows = (
        FindingRow(
            id="FIND-1",
            severity="important",
            path="src/a.py",
            line=1,
            summary="one",
            recommendation="r1",
            reviewers=("r",),
        ),
        FindingRow(
            id="FIND-2",
            severity="critical",
            path="src/a.py",
            line=2,
            summary="two",
            recommendation="r2",
            reviewers=("r",),
        ),
    )
    issue = _Issue("review:src/a.py", rows)
    issue.outcome = ResolverOutcome(dispositions=_pair())

    msg = _consolidated_message(1, [issue])

    assert "FIND-1" in msg
    assert "FIND-2" not in msg
    assert "Review-Severity: important" in msg


def _run_streaming_mixed_commit_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commit_count: int,
) -> tuple[ResolverOutcome, FlowContext, Path, _StreamingCoordinator]:
    repo, base = _init_repo(tmp_path, monkeypatch)
    exec_file = tmp_path / "executions.jsonl"
    ctx = FlowContext(repo_dir=str(repo), target_worktree=str(repo), execution_branch=_BRANCH)
    target = ReviewTarget(raw="pr", pr_number=1, head_branch=_BRANCH, head_sha=base, base_branch="main")
    findings = (
        FindingRow(
            id="FIND-1",
            severity="important",
            path="src/a.py",
            line=1,
            summary="one",
            recommendation="r1",
            reviewers=("r",),
        ),
        FindingRow(
            id="FIND-2",
            severity="important",
            path="src/a.py",
            line=2,
            summary="two",
            recommendation="r2",
            reviewers=("r",),
        ),
    )

    def resolver_fn(**kwargs: Any) -> dict[str, Any]:
        wt = Path(kwargs["worktree"])
        if commit_count == 2:
            (wt / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
            checked_git(wt, "add", "src/a.py")
            checked_git(wt, "commit", "-q", "-m", "fix one")
            (wt / "src" / "a.py").write_text("a = 2\nhalf = True\n", encoding="utf-8")
            checked_git(wt, "add", "src/a.py")
            checked_git(wt, "commit", "-q", "-m", "half two")
        else:
            (wt / "src" / "a.py").write_text("a = 2\nhalf = True\n", encoding="utf-8")
        updated, head, lint_ok, tests_ok, err = _commit_resolution(
            str(wt), _BRANCH, 1, _pair(), CommitOptions(pre_resolver_head=base), callbacks=_callbacks()
        )
        return {
            "dispositions": updated,
            "head_sha": head,
            "lint_passed": lint_ok,
            "tests_passed": tests_ok,
            "error": err,
        }

    ci_inputs = CiInspectionInputs(
        repo_dir=str(repo),
        review_target="pr",
        proxy_env={},
        github=None,
        test_gate=None,
        ci_policy=CiWaitPolicy(60.0, 1.0, clock=lambda: 0.0, sleep=lambda _s: None),
        probe_ci=lambda: {"source": "none", "checks": []},
        wait_registration=lambda *_a, **_k: None,
        pr_allowed=True,
        ci_registration_timeout=None,
        ci_poll_interval=1.0,
        clock=lambda: 0.0,
        sleep=lambda _s: None,
    )
    cfg = _StreamingConfig(
        context=ctx,
        target=target,
        iteration=1,
        ci_inputs=ci_inputs,
        run_resolver_fn=resolver_fn,
        push_fn=lambda *_a: (True, None),
        verify_fn=lambda _wt: _ConsolidatedTreeVerdict(True, True),
        exec_file=str(exec_file),
        review_target="pr",
    )
    coord = _StreamingCoordinator(cfg)
    outcome, *_rest = coord.run({"source": "none", "checks": []}, findings)
    return outcome, ctx, exec_file, coord


def test_streaming_propagates_two_commit_mixed_reason_to_log_ledger_and_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcome, ctx, exec_file, coord = _run_streaming_mixed_commit_case(tmp_path, monkeypatch, 2)

    assert not outcome.pushed
    assert all(d.disposition == "open" for d in outcome.dispositions)
    assert any("2 commits" in line for line in ctx.logs)
    rows = [json.loads(line) for line in exec_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any("2 commits" in row.get("error_context", "") for row in rows)
    assert any("2 commits" in row.recommendation for row in coord.dropped_findings)


def test_streaming_propagates_zero_commit_mixed_reason_to_log_ledger_and_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcome, ctx, exec_file, coord = _run_streaming_mixed_commit_case(tmp_path, monkeypatch, 0)

    assert not outcome.pushed
    assert all(d.disposition == "open" for d in outcome.dispositions)
    assert any("0 commits" in line for line in ctx.logs)
    rows = [json.loads(line) for line in exec_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any("0 commits" in row.get("error_context", "") for row in rows)
    assert any("0 commits" in row.recommendation for row in coord.dropped_findings)


def test_m4_discard_preserves_pending_row_in_tracked_ledger_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _seed = _init_repo(tmp_path, monkeypatch)
    ledger = repo / "holon-knowledge" / "ledger" / "executions.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text('{"action_id": "ACT-SEED"}\n', encoding="utf-8")
    checked_git(repo, "add", "holon-knowledge/ledger/executions.jsonl")
    checked_git(repo, "commit", "-q", "-m", "track ledger")
    base = checked_git(repo, "rev-parse", "HEAD")

    pending_file = repo / "holon-knowledge" / "ledger" / "pending" / "p1.jsonl"
    pending_file.parent.mkdir(parents=True, exist_ok=True)
    pending_file.write_text('{"action_id": "ACT-UNTRACKED"}\n', encoding="utf-8")

    (repo / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
    checked_git(repo, "add", "src/a.py")
    checked_git(repo, "commit", "-q", "-m", "fix one")
    (repo / "src" / "b.py").write_text("b = 99\n", encoding="utf-8")
    ledger.write_text('{"action_id": "ACT-SEED"}\n{"action_id": "ACT-PENDING-1"}\n', encoding="utf-8")

    _updated, head, _lint, _tests, err = _commit_resolution(
        str(repo), _BRANCH, 1, _pair(), CommitOptions(pre_resolver_head=base), callbacks=_callbacks()
    )

    assert err is None and head != base
    assert (repo / "src" / "b.py").read_text(encoding="utf-8") == "b = 1\n"
    assert "ACT-PENDING-1" in ledger.read_text(encoding="utf-8")
    assert pending_file.exists()

    base2 = checked_git(repo, "rev-parse", "HEAD")
    (repo / "src" / "a.py").write_text("a = 3\n", encoding="utf-8")
    checked_git(repo, "add", "src/a.py")
    checked_git(repo, "commit", "-q", "-m", "c1")
    (repo / "src" / "a.py").write_text("a = 4\n", encoding="utf-8")
    checked_git(repo, "add", "src/a.py")
    checked_git(repo, "commit", "-q", "-m", "c2")
    (repo / "src" / "b.py").write_text("b = 88\n", encoding="utf-8")
    (repo / "src" / "junk.py").write_text("junk = 1\n", encoding="utf-8")
    ledger.write_text(
        '{"action_id": "ACT-SEED"}\n{"action_id": "ACT-PENDING-1"}\n{"action_id": "ACT-PENDING-2"}\n',
        encoding="utf-8",
    )

    updated2, head2, _lint2, _tests2, err2 = _commit_resolution(
        str(repo), _BRANCH, 2, _pair(), CommitOptions(pre_resolver_head=base2), callbacks=_callbacks()
    )

    assert err2 is None and head2 == base2
    assert checked_git(repo, "rev-parse", "HEAD") == base2
    assert (repo / "src" / "a.py").read_text(encoding="utf-8") == "a = 2\n"
    assert (repo / "src" / "b.py").read_text(encoding="utf-8") == "b = 1\n"
    assert not (repo / "src" / "junk.py").exists()
    assert all(d.disposition == "open" for d in updated2)
    assert "ACT-PENDING-2" in ledger.read_text(encoding="utf-8")
    assert pending_file.exists()


def test_m5_single_resolver_pathless_ci_applied_and_one_file_review_open_lands_ci_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    (repo / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")
    dispositions = (
        FindingDisposition(
            id="FIND-CI-1", severity="critical", path="", line=None, summary="ci failed", disposition="applied"
        ),
        FindingDisposition(
            id="FIND-1", severity="important", path="src/a.py", line=1, summary="one", disposition="open"
        ),
    )

    updated, head, lint_ok, tests_ok, err = _commit_resolution(
        str(repo), _BRANCH, 1, dispositions, CommitOptions(pre_resolver_head=base), callbacks=_callbacks()
    )

    assert err is None and lint_ok and tests_ok and head != base
    assert checked_git(repo, "show", f"{head}:src/b.py", strip=False) == "b = 2\n"
    msg = checked_git(repo, "log", "-1", "--format=%B", head)
    assert "FIND-CI-1" in msg and "FIND-1" not in msg
    by_id = {d.id: d for d in updated}
    assert by_id["FIND-CI-1"].disposition == "applied" and by_id["FIND-CI-1"].commit_sha == head
    assert by_id["FIND-1"].disposition == "open" and by_id["FIND-1"].commit_sha is None


def _branch_resolver_runtime(
    ctx: FlowContext, repo: Path, base: str, exec_file: Path, run_resolver_fn: Any
) -> tuple[_LoopRuntime, _ReviewLoopState]:
    target = ReviewTarget(raw="pr", pr_number=1, head_branch=_BRANCH, head_sha=base, base_branch="main")
    ci_inputs = CiInspectionInputs(
        repo_dir=str(repo),
        review_target="pr",
        proxy_env={},
        github=None,
        test_gate=None,
        ci_policy=CiWaitPolicy(60.0, 1.0, clock=lambda: 0.0, sleep=lambda _s: None),
        probe_ci=lambda: {"source": "none", "checks": []},
        wait_registration=lambda *_a, **_k: None,
        pr_allowed=True,
        ci_registration_timeout=None,
        ci_poll_interval=1.0,
        clock=lambda: 0.0,
        sleep=lambda _s: None,
    )
    state = _ReviewLoopState(first_label=1, last_label=3, budget=3, resolved_target=target, iteration=2)
    rt = _LoopRuntime(
        context=ctx,
        repo_dir=str(repo),
        review_target="pr",
        target_branch="main",
        effective_dry_run=False,
        github=None,  # type: ignore[arg-type]
        proxy_env={},
        test_gate=_ReviewTestGate(ctx, str(repo), "main", False),
        ci_seams=ci_inputs,
        recorder=DispositionRecorder(
            ctx,
            str(exec_file),
            "pr",
            state.finding_action_ids,
            state.recorded_disposition_keys,
            state.all_dispositions,
            effective_dry_run=False,
        ),
        exec_file=str(exec_file),
        run_ensemble_fn=None,
        run_resolver_fn=run_resolver_fn,
        ensemble_size=1,
        resolver_enabled=True,
        noise_rerun_enabled=False,
        iteration_budget_seconds=None,
        clock=lambda: 0.0,
        pr_text=("", ""),
        skip_post=True,
        auto_pr=False,
    )
    return rt, state


def test_m6_single_resolver_on_branch_reports_mixed_applied_and_open_in_log_ledger_finding_and_halt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    exec_file = tmp_path / "executions.jsonl"
    ctx = FlowContext(repo_dir=str(repo), target_worktree=str(repo), execution_branch=_BRANCH)
    streaming_drops._record_no_code_round(ctx, base, 1, ("prior round dropped",))
    findings = [
        FindingRow(
            id="FIND-1",
            severity="important",
            path="src/a.py",
            line=1,
            summary="one",
            recommendation="r1",
            reviewers=("r",),
        ),
        FindingRow(
            id="FIND-2",
            severity="important",
            path="src/a.py",
            line=2,
            summary="two",
            recommendation="r2",
            reviewers=("r",),
        ),
    ]

    def run_resolver_fn(**_kwargs: Any) -> dict[str, Any]:
        (repo / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
        checked_git(repo, "add", "src/a.py")
        checked_git(repo, "commit", "-q", "-m", "c1")
        (repo / "src" / "a.py").write_text("a = 3\n", encoding="utf-8")
        checked_git(repo, "add", "src/a.py")
        checked_git(repo, "commit", "-q", "-m", "c2")
        updated, head, lint_ok, tests_ok, err = _commit_resolution(
            str(repo), _BRANCH, 2, _pair(), CommitOptions(pre_resolver_head=base), callbacks=_callbacks()
        )
        return {
            "dispositions": updated,
            "head_sha": head,
            "pushed": False,
            "lint_passed": lint_ok,
            "tests_passed": tests_ok,
            "error": err,
        }

    rt, state = _branch_resolver_runtime(ctx, repo, base, exec_file, run_resolver_fn)

    outcome = loop_resolver_step._dispatch_and_apply(rt, state, findings)

    assert outcome is None
    assert state.resolver_error is not None and "mixed applied and open" in state.resolver_error
    assert any("mixed applied and open" in line for line in ctx.logs)
    rows = [json.loads(line) for line in exec_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(
        "mixed applied and open" in row.get("error_context", "")
        and set(row.get("review_finding_ids", [])) >= {"FIND-1", "FIND-2"}
        for row in rows
    )
    assert len(state.carried_rows) == 2
    assert all("mixed applied and open" in row.recommendation for row in state.carried_rows)


def _held_back_round_findings() -> list[FindingRow]:
    return [FindingRow(d.id, d.severity, d.path, d.line, (1,), d.summary, "fix it") for d in (*_pair(), _SEPARATE_FIX)]


def _resolver_held_back_once(repo: Path, given: list[tuple[str, ...]], **second_run: str) -> Callable[..., Any]:
    def run_resolver_fn(**kwargs: Any) -> dict[str, Any]:
        base = kwargs["target"].head_sha
        given.append(tuple(row.id for row in kwargs["findings"]))
        claimed = (*_pair(), _SEPARATE_FIX)
        if len(given) > 1:
            claimed = tuple(replace(d, **second_run) for d in claimed if d.id in given[-1])
        if any(d.disposition == "applied" for d in claimed):
            (repo / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
            (repo / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")
        updated, head, lint_ok, tests_ok, err = _commit_resolution(
            str(repo), _BRANCH, 2, claimed, CommitOptions(pre_resolver_head=base), callbacks=_callbacks()
        )
        return {
            "dispositions": updated,
            "head_sha": head,
            "pushed": head != base,
            "lint_passed": lint_ok,
            "tests_passed": tests_ok,
            "error": err,
        }

    return run_resolver_fn


def _loop_with_held_back_first_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **second_run: str
) -> tuple[_LoopRuntime, _ReviewLoopState, list[FindingRow], list[tuple[str, ...]]]:
    repo, base = _init_repo(tmp_path, monkeypatch)
    ctx = FlowContext(repo_dir=str(repo), target_worktree=str(repo), execution_branch=_BRANCH)
    streaming_drops._record_no_code_round(ctx, base, 1, ("prior round dropped",))
    given: list[tuple[str, ...]] = []
    resolver = _resolver_held_back_once(repo, given, **second_run)
    rt, state = _branch_resolver_runtime(ctx, repo, base, tmp_path / "executions.jsonl", resolver)
    return rt, state, _held_back_round_findings(), given


def test_held_back_findings_land_in_a_second_run_of_the_same_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, state, findings, given = _loop_with_held_back_first_run(tmp_path, monkeypatch, disposition="applied")

    outcome = loop_resolver_step._dispatch_and_apply(rt, state, findings)

    assert given == [("FIND-1", "FIND-2", "FIND-3"), ("FIND-1", "FIND-3")]
    assert outcome is not None and outcome.pushed and state.resolver_error is None
    decided = {d.id: d.disposition for d in outcome.dispositions}
    assert decided == {"FIND-1": "applied", "FIND-2": "open", "FIND-3": "applied"}
    assert {d.id for d in state.all_dispositions if d.commit_sha == outcome.head_sha} == {"FIND-1", "FIND-3"}
    assert [row.id for row in state.carried_rows] == ["FIND-2"]
    assert "streaming_no_code" not in rt.context.review_state


def test_a_second_run_without_code_halts_with_the_reasons_of_both_rounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, state, findings, given = _loop_with_held_back_first_run(tmp_path, monkeypatch, disposition="open")

    outcome = loop_resolver_step._dispatch_and_apply(rt, state, findings)

    assert given == [("FIND-1", "FIND-2", "FIND-3"), ("FIND-1", "FIND-3")]
    assert outcome is None and state.resolver_error is not None
    assert "prior round dropped" in state.resolver_error
    assert "mixed applied and open findings on shared file(s): src/a.py" in state.resolver_error
    assert [row.id for row in state.carried_rows] == ["FIND-1", "FIND-2", "FIND-3"]


def test_a_second_run_that_rejects_every_held_back_finding_does_not_halt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rejection = {"disposition": "rejected", "rejection_reason": "inaccurate", "evidence": "src/a.py:1"}
    rt, state, findings, given = _loop_with_held_back_first_run(tmp_path, monkeypatch, **rejection)

    outcome = loop_resolver_step._dispatch_and_apply(rt, state, findings)

    assert given == [("FIND-1", "FIND-2", "FIND-3"), ("FIND-1", "FIND-3")]
    assert outcome is not None and state.resolver_error is None
    assert {d.id: d.disposition for d in state.all_dispositions} == {"FIND-1": "rejected", "FIND-3": "rejected"}
    assert [row.id for row in state.carried_rows] == ["FIND-2"]


def test_held_back_findings_keep_their_reason_after_the_touch_set_was_widened(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    _, work = flow_worktree_copy(tmp_path_factory, tmp_path)
    _seed_plan_rows(work, [PLAN_ROW])
    given: list[tuple[str, ...]] = []
    resolver = _resolver_held_back_once(work, given, disposition="open")
    rt, state, _ = _make_runtime(work, {"scope": IN_SCOPE}, resolver)
    state.carried_rows = _held_back_round_findings()
    request = replace(TEST_REQUEST, finding_ids=("FIND-1", "FIND-2", "FIND-3"))

    assert loop_resolver_step._act_on_out_of_touch_set(rt, state, request)

    assert given == [("FIND-1", "FIND-2", "FIND-3"), ("FIND-1", "FIND-3")]
    reason = "mixed applied and open findings on shared file(s): src/a.py"
    assert {row.id for row in state.carried_rows if reason in row.recommendation} == {"FIND-1", "FIND-3"}
    assert [row.id for row in state.carried_rows] == ["FIND-1", "FIND-2", "FIND-3"]


def test_carried_pass_names_the_shared_file_in_log_ledger_and_carried_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, state, findings, given = _loop_with_held_back_first_run(tmp_path, monkeypatch, disposition="applied")
    state.iteration, state.carried_rows = 0, findings

    loop_iteration._run_carried_pre_pass(rt, state)

    reason = "mixed applied and open findings on shared file(s): src/a.py"
    assert given == [("FIND-1", "FIND-2", "FIND-3")] and state.resolver_error is None
    assert any("at iteration 1 for FIND-1, FIND-3" in line and reason in line for line in rt.context.logs)
    rows = [json.loads(line) for line in Path(rt.exec_file).read_text(encoding="utf-8").splitlines() if line.strip()]
    dropped = [
        (r["review_iteration"], r["review_finding_ids"]) for r in rows if reason in (r.get("error_context") or "")
    ]
    assert dropped == [(1, ["FIND-1", "FIND-3"])]
    assert {row.id for row in state.carried_rows if reason in row.recommendation} == {"FIND-1", "FIND-3"}
    assert [row.id for row in state.carried_rows] == ["FIND-1", "FIND-2", "FIND-3"]
