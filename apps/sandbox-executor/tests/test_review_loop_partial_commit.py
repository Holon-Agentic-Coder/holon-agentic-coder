from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint.review_loop_commit import CommitCallbacks, CommitOptions, _commit_resolution
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review import loop_resolver_step, streaming_drops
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

from tests.process_helpers import checked_git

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


@pytest.mark.parametrize("state", ["untracked", "staged", "staged_then_edited"])
def test_multi_file_resolver_removes_a_new_shared_file_and_lands_the_separate_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    (repo / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")
    (repo / "src" / "new.py").write_text("n = 1\nhalf = True\n", encoding="utf-8")
    if state != "untracked":
        checked_git(repo, "add", "src/new.py")
    if state == "staged_then_edited":
        (repo / "src" / "new.py").write_text("n = 2\nhalf = True\n", encoding="utf-8")

    by_id, head, err = _commit_shared_pair_and_separate_fix(repo, base, "src/new.py")

    assert err is None and head != base
    assert checked_git(repo, "diff", "--name-only", base, head) == "src/b.py"
    assert not (repo / "src" / "new.py").exists()
    msg = checked_git(repo, "log", "-1", "--format=%B", head)
    assert "FIND-3" in msg and "FIND-1" not in msg and "FIND-2" not in msg
    assert by_id["FIND-3"].commit_sha == head
    assert by_id["FIND-1"].disposition == "open" and "src/new.py" in (by_id["FIND-1"].evidence or "")
    assert by_id["FIND-2"].disposition == "open"


@pytest.mark.parametrize("separate_path", ["src/b.py", "src/c.py"], ids=["named_by_a_fix", "named_by_no_fix"])
@pytest.mark.parametrize("staged", [False, True], ids=["unstaged", "staged"])
def test_multi_file_resolver_lands_an_unrelated_deletion_beside_a_new_shared_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, staged: bool, separate_path: str
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    (repo / "src" / "b.py").unlink()
    (repo / "src" / "c.py").write_text("merged = 'from b'\n", encoding="utf-8")
    (repo / "src" / "new.py").write_text("def shared() -> None:\n    return None\n", encoding="utf-8")
    if staged:
        checked_git(repo, "add", "-A", "src")

    by_id, head, err = _commit_shared_pair_and_separate_fix(repo, base, "src/new.py", separate_path)

    assert err is None and head != base
    changed = checked_git(repo, "diff", "--name-status", "--no-renames", base, head).split()
    assert changed == ["D", "src/b.py", "A", "src/c.py"]
    assert not (repo / "src" / "new.py").exists()
    assert checked_git(repo, "status", "--porcelain") == ""
    assert by_id["FIND-3"].commit_sha == head
    assert by_id["FIND-1"].disposition == by_id["FIND-2"].disposition == "open"


def test_multi_file_resolver_restores_a_shared_file_renamed_to_another_shared_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    (repo / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")
    (repo / "src" / "a.py").rename(repo / "src" / "new.py")

    _updated, head, _lint_ok, _tests_ok, err = _commit_resolution(
        str(repo),
        _BRANCH,
        1,
        (*_pair("src/a.py", "src/a.py"), *_pair("src/new.py", "src/new.py"), _SEPARATE_FIX),
        CommitOptions(pre_resolver_head=base),
        callbacks=_callbacks(),
    )

    assert err is None
    assert checked_git(repo, "diff", "--name-only", base, head) == "src/b.py"
    assert (repo / "src" / "a.py").read_text(encoding="utf-8") == "a = 1\n"
    assert not (repo / "src" / "new.py").exists()


@pytest.mark.parametrize("half_edit", ["", "half = True\n"], ids=["exact", "edited"])
@pytest.mark.parametrize("staged", [False, True], ids=["unstaged", "staged"])
def test_multi_file_resolver_stops_when_a_new_shared_file_is_a_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, staged: bool, half_edit: str
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    (repo / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")
    (repo / "src" / "a.py").rename(repo / "src" / "new.py")
    (repo / "src" / "new.py").write_text(f"a = 1\n{half_edit}", encoding="utf-8")
    if staged:
        checked_git(repo, "add", "src/a.py", "src/new.py")

    _by_id, head, err = _commit_shared_pair_and_separate_fix(repo, base, "src/new.py")

    assert err is not None and "isolation failed" in err and "src/new.py" in err and "src/a.py" in err
    assert head == base == checked_git(repo, "rev-parse", "HEAD")
    assert (repo / "src" / "new.py").read_text(encoding="utf-8") == f"a = 1\n{half_edit}"


def _repo_with_functions_in_b(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str, list[str]]:
    repo, _seed = _init_repo(tmp_path, monkeypatch)
    functions = [f"def step_{i}() -> int:\n    return {i}\n" for i in range(10)]
    (repo / "src" / "b.py").write_text("".join(functions), encoding="utf-8")
    checked_git(repo, "commit", "-q", "-a", "-m", "functions")
    return repo, checked_git(repo, "rev-parse", "HEAD"), functions


@pytest.mark.parametrize("cut", [6, 9], ids=["large_part", "small_part"])
@pytest.mark.parametrize("staged", [False, True], ids=["unstaged", "staged"])
def test_multi_file_resolver_stops_when_a_split_file_leaves_a_part_only_in_a_shared_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, staged: bool, cut: int
) -> None:
    repo, base, functions = _repo_with_functions_in_b(tmp_path, monkeypatch)
    shared_part = "".join(functions[cut:])
    (repo / "src" / "b.py").unlink()
    (repo / "src" / "c.py").write_text("".join(functions[:cut]), encoding="utf-8")
    (repo / "src" / "new.py").write_text(shared_part, encoding="utf-8")
    if staged:
        checked_git(repo, "add", "-A", "src")

    _by_id, head, err = _commit_shared_pair_and_separate_fix(repo, base, "src/new.py", "src/c.py")

    assert err is not None and "isolation failed" in err and "src/b.py -> src/new.py" in err
    assert head == base == checked_git(repo, "rev-parse", "HEAD")
    assert (repo / "src" / "new.py").read_text(encoding="utf-8") == shared_part


@pytest.mark.parametrize("header", ["", "MOVED = True\n"], ids=["exact", "edited"])
@pytest.mark.parametrize("staged", [False, True], ids=["unstaged", "staged"])
def test_multi_file_resolver_lands_a_separate_move_beside_a_similar_new_shared_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, staged: bool, header: str
) -> None:
    repo, base, functions = _repo_with_functions_in_b(tmp_path, monkeypatch)
    moved = header + "".join(functions)
    (repo / "src" / "b.py").unlink()
    (repo / "src" / "c.py").write_text(moved, encoding="utf-8")
    (repo / "src" / "new.py").write_text("".join(functions[:6]) + "half = True\n", encoding="utf-8")
    if staged:
        checked_git(repo, "add", "-A", "src")

    by_id, head, err = _commit_shared_pair_and_separate_fix(repo, base, "src/new.py")

    assert err is None and head != base
    changed = checked_git(repo, "diff", "--name-status", "--no-renames", base, head).split()
    assert changed == ["D", "src/b.py", "A", "src/c.py"]
    assert checked_git(repo, "show", f"{head}:src/c.py", strip=False) == moved
    assert not (repo / "src" / "new.py").exists()
    assert {d.id: d.disposition for d in by_id.values()} == {"FIND-1": "open", "FIND-2": "open", "FIND-3": "applied"}


def test_multi_file_resolver_stops_when_a_renamed_shared_file_has_no_readable_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _seed = _init_repo(tmp_path, monkeypatch)
    content = b"\xff\xfe\x00\x81" * 50
    (repo / "src" / "icon.bin").write_bytes(content)
    checked_git(repo, "add", "src/icon.bin")
    checked_git(repo, "commit", "-q", "-m", "icon")
    base = checked_git(repo, "rev-parse", "HEAD")
    (repo / "src" / "icon.bin").rename(repo / "src" / "new.bin")
    (repo / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")

    _by_id, head, err = _commit_shared_pair_and_separate_fix(repo, base, "src/new.bin")

    assert err is not None and "src/icon.bin -> src/new.bin" in err
    assert head == base
    assert (repo / "src" / "new.bin").read_bytes() == content


@pytest.mark.parametrize("commit_removal", [False, True], ids=["uncommitted_removal", "committed_removal"])
@pytest.mark.parametrize(
    ("shared", "left_in_b"),
    [
        ("src/a.py", None),
        ("src/a.py", slice(0, 9)),
        ("src/new.py", slice(0, 9)),
        ("src/new.py", slice(0, 5)),
    ],
    ids=["merge_into_tracked", "part_into_tracked", "small_part_into_new", "half_into_new"],
)
def test_multi_file_resolver_stops_when_only_a_shared_file_holds_the_content_moved_out_of_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared: str, left_in_b: slice | None, commit_removal: bool
) -> None:
    repo, base, functions = _repo_with_functions_in_b(tmp_path, monkeypatch)
    moved = functions
    if left_in_b is None:
        (repo / "src" / "b.py").unlink()
    else:
        (repo / "src" / "b.py").write_text("".join(functions[left_in_b]), encoding="utf-8")
        moved = functions[left_in_b.stop :]
    if commit_removal:
        checked_git(repo, "commit", "-q", "-a", "-m", "remove from b")
    merged = "a = 1\n" + "".join(moved)
    (repo / shared).write_text(merged, encoding="utf-8")

    _by_id, head, err = _commit_shared_pair_and_separate_fix(repo, base, shared)

    assert err is not None and "isolation failed" in err and f"src/b.py -> {shared}" in err
    assert head == base == checked_git(repo, "rev-parse", "HEAD")
    assert (repo / shared).read_text(encoding="utf-8") == merged


def test_multi_file_resolver_stops_when_a_part_of_a_file_that_is_not_utf8_moves_into_a_shared_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _seed = _init_repo(tmp_path, monkeypatch)
    (repo / "src" / "b.py").write_bytes("name = 'caf\u00e9'\nlimit = 5\n".encode("latin-1"))
    checked_git(repo, "commit", "-q", "-a", "-m", "latin-1")
    base = checked_git(repo, "rev-parse", "HEAD")
    (repo / "src" / "b.py").write_bytes("name = 'caf\u00e9'\n".encode("latin-1"))
    (repo / "src" / "a.py").write_text("a = 1\nlimit = 5\n", encoding="utf-8")

    _by_id, head, err = _commit_shared_pair_and_separate_fix(repo, base, "src/a.py")

    assert err is not None and "src/b.py -> src/a.py" in err
    assert head == base
    assert checked_git(repo, "status", "--porcelain").split() == ["M", "src/a.py", "M", "src/b.py"]


def test_multi_file_resolver_lands_a_removal_that_shares_only_syntax_with_the_discarded_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _seed = _init_repo(tmp_path, monkeypatch)
    syntax = "from __future__ import annotations\nimport os\n\n\ndef {}() -> None:\n    return None\n"
    (repo / "src" / "b.py").write_text(syntax.format("removed"), encoding="utf-8")
    checked_git(repo, "commit", "-q", "-a", "-m", "syntax")
    base = checked_git(repo, "rev-parse", "HEAD")
    (repo / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")
    (repo / "src" / "a.py").write_text(syntax.format("half"), encoding="utf-8")

    by_id, head, err = _commit_shared_pair_and_separate_fix(repo, base, "src/a.py")

    assert err is None
    assert checked_git(repo, "diff", "--name-only", base, head) == "src/b.py"
    assert (repo / "src" / "a.py").read_text(encoding="utf-8") == "a = 1\n"
    assert by_id["FIND-3"].commit_sha == head and by_id["FIND-1"].disposition == "open"


def test_multi_file_resolver_lands_the_committed_fix_of_a_shared_file_with_a_non_ascii_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    shared = "src/gr\u00f6\u00dfe.py"
    (repo / shared).write_text("size = 2\n", encoding="utf-8")
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-q", "-m", "fix one")
    (repo / shared).write_text("size = 2\nhalf = True\n", encoding="utf-8")
    (repo / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")

    by_id, head, err = _commit_shared_pair_and_separate_fix(repo, base, shared)

    assert err is None
    assert checked_git(repo, "show", f"{head}:{shared}", strip=False) == "size = 2\n"
    assert by_id["FIND-1"].disposition == "applied" and by_id["FIND-1"].commit_sha == head
    assert by_id["FIND-2"].disposition == "open"
    assert by_id["FIND-3"].commit_sha == head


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
    landed = '{"count": 1}\n'
    if committed:
        landed = '{"count": 2}\n'
        record.write_text(landed, encoding="utf-8")
        checked_git(repo, "commit", "-q", "-a", "-m", "fix one")
    record.write_text('{"count": 3, "half": true}\n', encoding="utf-8")
    (repo / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")

    by_id, head, err = _commit_shared_pair_and_separate_fix(repo, base, _LEFTOVER)

    assert err is None and head != base
    assert checked_git(repo, "show", f"{head}:{_LEFTOVER}", strip=False) == landed
    assert record.read_text(encoding="utf-8") == landed
    assert checked_git(repo, "show", f"{head}:src/b.py", strip=False) == "b = 2\n"
    assert by_id["FIND-1"].disposition == ("applied" if committed else "open")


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


def test_m6_single_resolver_on_branch_reports_mixed_applied_and_open_in_log_ledger_finding_and_halt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _init_repo(tmp_path, monkeypatch)
    exec_file = tmp_path / "executions.jsonl"
    ctx = FlowContext(repo_dir=str(repo), target_worktree=str(repo), execution_branch=_BRANCH)
    streaming_drops._record_no_code_round(ctx, base, 1, ("prior round dropped",))
    target = ReviewTarget(raw="pr", pr_number=1, head_branch=_BRANCH, head_sha=base, base_branch="main")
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
