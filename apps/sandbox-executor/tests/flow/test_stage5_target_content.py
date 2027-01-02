from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from functools import partial
from pathlib import Path

import pytest
from sandbox_executor.flow import stage5
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.host_flow_records import _merge_record, _split_record
from sandbox_executor.flow.stages.flow_start_record import _new_start_key, _write_flow_start_record

from tests.flow.sleep_patch import scoped_sleep_patch

PLAN_BRANCH = "I-1-demo/P-2-ANA-G4N/_"
EXECUTION_BRANCH = "I-1-demo/P-2-ANA-G4N/E-3-ANA-G4N/_"
PART = "I-1-demo/P-2-ANA-G4N/P-4-ANA-G4N/_"
TAKEN = "src/taken.py"
OWN = "src/own.py"


def _git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=Holon Test", "-c", "user.email=test@holon.invalid", "-c", "commit.gpgsign=false"]
    result = subprocess.run(["git", *identity, *args], cwd=repo, capture_output=True, text=True, check=True)
    return result.stdout.strip()


def _commit(repo: Path, path: str, text: str) -> None:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text)
    _git(repo, "add", "--", path)
    _git(repo, "commit", "-q", "-m", f"change {path}")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    origin, work, home = tmp_path / "origin.git", tmp_path / "work", tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    _git(work, "remote", "add", "origin", str(origin))
    _commit(work, TAKEN, "old\n")
    _git(work, "branch", PLAN_BRANCH)
    _git(work, "checkout", "-q", "-b", EXECUTION_BRANCH, PLAN_BRANCH)
    _commit(work, OWN, "own\n")
    _commit(work, TAKEN, "new\n")
    _git(work, "checkout", "-q", "main")
    _commit(work, TAKEN, "middle\n")
    _commit(work, TAKEN, "new\n")
    _git(work, "push", "-q", "origin", "main", PLAN_BRANCH)
    _git(work, "checkout", "-q", EXECUTION_BRANCH)
    _git(work, "merge", "-q", "--no-ff", "-m", "merge main", "main")
    return work


def _context(repo: Path, **intent: object) -> FlowContext:
    intent_data = {"target_branch": "main", **intent}
    _write_flow_start_record(str(repo), _new_start_key(str(repo), intent_data), str(intent_data["target_branch"]))
    return FlowContext(
        target_worktree=str(repo),
        plan_branch=PLAN_BRANCH,
        execution_branch=EXECUTION_BRANCH,
        intent_data=intent_data,
    )


def _changed(repo: Path) -> list[str]:
    files, _head, error = stage5._stage5_diff_files(_context(repo))
    assert error is None
    return files


def test_a_file_the_target_branch_holds_with_the_same_content_is_not_a_change(repo: Path) -> None:
    assert _changed(repo) == [OWN]


def test_stage_5_is_ready_when_only_a_file_taken_over_by_the_target_lies_outside_the_touch_set(repo: Path) -> None:
    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))

    assert (readiness.ready, readiness.out_of_scope_files) == (True, ())


@pytest.mark.parametrize(
    "content",
    ["old\n", "middle\n", "other\n"],
    ids=["back to the version of the plan", "back to a later old version of the target", "edited again"],
)
def test_a_file_that_differs_from_the_target_stays_a_change(repo: Path, content: str) -> None:
    _commit(repo, TAKEN, content)

    assert _changed(repo) == [OWN, TAKEN]


def test_a_deleted_file_stays_a_change(repo: Path) -> None:
    _git(repo, "rm", "-q", "--", TAKEN)
    _git(repo, "commit", "-q", "-m", "delete")

    assert _changed(repo) == [OWN, TAKEN]


def test_a_renamed_file_stays_a_change_under_both_names(repo: Path) -> None:
    _git(repo, "mv", TAKEN, "src/moved.py")
    _git(repo, "commit", "-q", "-m", "rename")

    assert _changed(repo) == ["src/moved.py", OWN, TAKEN]


def test_a_mode_change_stays_a_change(repo: Path) -> None:
    _git(repo, "update-index", "--chmod=+x", TAKEN)
    _git(repo, "commit", "-q", "-m", "mode")

    assert _changed(repo) == [OWN, TAKEN]


def test_a_target_branch_missing_on_origin_changes_nothing(repo: Path) -> None:
    _git(repo.parent / "origin.git", "update-ref", "-d", "refs/heads/main")

    assert _changed(repo) == [OWN, TAKEN]


def test_an_unreadable_origin_changes_nothing(repo: Path) -> None:
    _git(repo, "remote", "set-url", "origin", str(repo.parent / "gone.git"))

    assert _changed(repo) == [OWN, TAKEN]


def test_local_references_cannot_hide_a_change(repo: Path) -> None:
    _commit(repo, TAKEN, "other\n")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "branch", "-f", "main", "HEAD")

    assert _changed(repo) == [OWN, TAKEN]


def _merge_target(repo: Path) -> None:
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge main again", "main")


@pytest.mark.parametrize("recreated", [False, True], ids=["renamed", "renamed and created anew"])
def test_an_edit_the_target_branch_moves_to_another_path_stays_a_change(repo: Path, recreated: bool) -> None:
    _commit(repo, "src/big.py", "".join(f"line {number}\n" for number in range(20)))
    _git(repo, "push", "-q", "origin", "HEAD:main")
    _git(repo, "branch", "-f", "main", "HEAD")
    _git(repo, "branch", "-f", PLAN_BRANCH, "HEAD")
    _commit(repo, "src/big.py", "".join(f"line {number}\n" for number in range(20)) + "added by the flow\n")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "mv", "src/big.py", "src/moved.py")
    _git(repo, "commit", "-q", "-m", "rename on main")
    _git(repo, "push", "-q", "origin", "main")
    _merge_target(repo)
    if recreated:
        _git(repo, "checkout", "-q", "main")
        _commit(repo, "src/big.py", "another file\n")
        _git(repo, "push", "-q", "origin", "main")
        _merge_target(repo)

    changed = _changed(repo)

    assert "src/moved.py" in changed


def test_a_target_tip_missing_in_the_worktree_is_fetched(repo: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", "--no-hardlinks", str(repo.parent / "origin.git"), str(other)], check=True)
    _commit(other, "src/later.py", "later\n")
    _git(other, "push", "-q", "origin", "main")

    assert _changed(repo) == [OWN]


def test_a_skipped_comparison_is_logged(repo: Path) -> None:
    _git(repo.parent / "origin.git", "update-ref", "-d", "refs/heads/main")
    context = _context(repo)
    lines: list[str] = []
    context.log = lines.append

    stage5._stage5_diff_files(context)

    assert any("not compared with the target branch" in line for line in lines)


def test_a_replace_reference_cannot_hide_a_change(repo: Path) -> None:
    _commit(repo, TAKEN, "other\n")
    target_tip = _git(repo, "rev-parse", "main")
    _git(repo, "replace", target_tip, _git(repo, "rev-parse", "HEAD"))

    assert _changed(repo) == [OWN, TAKEN]


def test_a_target_without_a_common_commit_stops_with_the_reason(repo: Path) -> None:
    empty_tree = _git(repo, "hash-object", "-t", "tree", "-w", "/dev/null")
    unrelated = _git(repo, "commit-tree", empty_tree, "-m", "unrelated history")
    _git(repo, "push", "-q", "origin", f"{unrelated}:refs/heads/unrelated")
    _git(repo.parent / "origin.git", "update-ref", "refs/heads/main", unrelated)

    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))

    assert (readiness.ready, readiness.out_of_scope_files) == (False, ())
    assert "no common commit with 'main'" in str(readiness.detail)


@pytest.mark.parametrize("split", [True, False], ids=["a merged part", "no part"])
def test_a_file_only_the_plan_branch_added_is_a_change_unless_the_flow_is_split(repo: Path, split: bool) -> None:
    _git(repo, "checkout", "-q", PLAN_BRANCH)
    _commit(repo, "src/planned.py", "planned\n")
    _git(repo, "push", "-q", "origin", PLAN_BRANCH)
    _git(repo, "checkout", "-q", "-B", EXECUTION_BRANCH)
    _commit(repo, OWN, "own\n")
    if split:
        _split_record(str(repo), PLAN_BRANCH).write([PART])

    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))

    assert (readiness.ready, readiness.out_of_scope_files) == (split, () if split else ("src/planned.py",))


@pytest.mark.parametrize(
    ("part", "plan_branch"),
    [(PART, PART), ("I-1-demo/P-2-ANA-G4N--1-first/_", "I-1-demo/P-2-ANA-G4N--1-first/P-4-ANA-G4N/_")],
    ids=["nested", "named after its part"],
)
def test_a_part_is_compared_with_its_own_plan_branch_also_without_its_intent(
    repo: Path, part: str, plan_branch: str
) -> None:
    _write_flow_start_record(str(repo), _new_start_key(str(repo), {}), PLAN_BRANCH)
    _split_record(str(repo), PLAN_BRANCH).write([part])
    _commit(repo, "src/earlier_part.py", "earlier\n")
    _git(repo, "push", "-q", "origin", f"HEAD:refs/heads/{plan_branch}")
    _commit(repo, "src/part.py", "part\n")
    context = FlowContext(target_worktree=str(repo), plan_branch=plan_branch, execution_branch=EXECUTION_BRANCH)

    assert stage5._stage5_diff_files(context)[0] == ["src/part.py"]


@pytest.mark.parametrize("split", [False, True], ids=["one flow", "split"])
def test_a_file_only_a_merge_of_the_target_edited_stays_unlisted(repo: Path, split: bool) -> None:
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "tests/test_app.py", "main\n")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "--no-commit", "main")
    (repo / "tests/test_app.py").write_text("resolved\n")
    _git(repo, "add", "--", "tests/test_app.py")
    _git(repo, "commit", "-q", "-m", "merge main, resolved")
    if split:
        _split_record(str(repo), PLAN_BRANCH).write([PART])
    else:
        _merge_record(str(repo), _git(repo, "rev-parse", "HEAD")).write(["tests/test_app.py"])
    _commit(repo, TAKEN, "other\n")

    assert _changed(repo) == [OWN, TAKEN]


def _tree_of_the_plan_after(repo: Path, *parents: str) -> str:
    linked = [argument for parent in parents for argument in ("-p", parent)]
    return _git(repo, "commit-tree", f"{PLAN_BRANCH}^{{tree}}", *linked, "-m", "plan")


@pytest.mark.parametrize(
    "parents", [(), ("HEAD",), (PLAN_BRANCH, "HEAD")], ids=["the change itself", "taken back", "joined"]
)
def test_whatever_origin_holds_as_the_plan_branch_cannot_hide_a_change(repo: Path, parents: tuple[str, ...]) -> None:
    _commit(repo, TAKEN, "other\n")
    moved = _tree_of_the_plan_after(repo, *parents) if parents else "HEAD"
    _git(repo, "push", "-q", "-f", "origin", f"{moved}:refs/heads/{PLAN_BRANCH}")

    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))

    assert (readiness.ready, readiness.out_of_scope_files) == (False, (TAKEN,))


def test_an_unreadable_split_record_stops_with_the_reason(repo: Path) -> None:
    _split_record(str(repo), PLAN_BRANCH).write([PART])
    (record_file,) = (repo.parent / "home" / ".holon" / "flow-trust" / "flow-splits").iterdir()
    record_file.write_text("{")

    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))

    assert not readiness.ready and "it holds no valid JSON" in str(readiness.detail)
    assert "I-1-demo/P-2-ANA-G4N" in str(readiness.detail) and "flow-trust" not in str(readiness.detail)


def test_the_comparison_uses_the_merge_base_and_not_a_later_target_tip(repo: Path) -> None:
    _git(repo, "checkout", "-q", "main")
    _commit(repo, TAKEN, "later\n")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)

    assert _changed(repo) == [OWN]


def _merge_flow_and_target_into_each_other(repo: Path) -> None:
    flow_tip = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "src/side.py", "side\n")
    target_tip = _git(repo, "rev-parse", "HEAD")
    _git(repo, "merge", "-q", "--no-ff", "-m", "main takes the flow", flow_tip)
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "-m", "the flow takes main", target_tip)
    assert set(_git(repo, "merge-base", "--all", "HEAD", "main").split()) == {flow_tip, target_tip}


@pytest.mark.parametrize("split", [False, True], ids=["one flow", "split"])
def test_every_merge_base_must_hold_the_file(repo: Path, monkeypatch: pytest.MonkeyPatch, split: bool) -> None:
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2040-01-01T00:00:00Z")
    _commit(repo, "src/cross.py", "cross\n")
    monkeypatch.delenv("GIT_COMMITTER_DATE")
    _merge_flow_and_target_into_each_other(repo)
    if split:
        _split_record(str(repo), PLAN_BRANCH).write([PART])
    else:
        _git(repo, "checkout", "-q", "main")
        _git(repo, "rm", "-q", "--", "src/cross.py")
        _git(repo, "commit", "-q", "-m", "main drops the file again")
        _git(repo, "push", "-q", "origin", "main")
        _git(repo, "checkout", "-q", EXECUTION_BRANCH)

    assert "src/cross.py" in _changed(repo)


def _change_on_the_target(repo: Path, path: str, text: str) -> None:
    _git(repo, "checkout", "-q", "main")
    _commit(repo, path, text)
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)


@pytest.mark.parametrize("changed_again", [False, True], ids=["target unmoved", "target changes the file again"])
def test_a_file_only_the_target_changed_between_two_merge_bases_does_not_stop_the_flow(
    repo: Path, changed_again: bool
) -> None:
    _merge_flow_and_target_into_each_other(repo)
    _commit(repo, OWN, "own, once more\n")
    if changed_again:
        _change_on_the_target(repo, "src/side.py", "side, once more\n")

    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))

    assert (_changed(repo), readiness.ready) == ([OWN], True)


def test_a_merged_change_the_flow_takes_back_is_named_although_an_older_target_held_it(repo: Path) -> None:
    _change_on_the_target(repo, "src/cross.py", "of main\n")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge main", "main")
    _commit(repo, "src/cross.py", "of the flow\n")
    _merge_flow_and_target_into_each_other(repo)
    _commit(repo, "src/cross.py", "of main\n")

    assert _changed(repo) == ["src/cross.py"]


def _rename_on_the_target(repo: Path, old: str, new: str) -> None:
    _git(repo, "checkout", "-q", "main")
    _git(repo, "mv", old, new)
    _git(repo, "commit", "-q", "-m", "rename on main")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)


_take_back = partial(_commit, path="src/cross.py", text="of main\n")


def _delete(repo: Path) -> None:
    _git(repo, "rm", "-q", "--", "src/cross.py")
    _git(repo, "commit", "-q", "-m", "delete")


def _take_back_and_hold_the_renamed_file(repo: Path) -> None:
    _take_back(repo)
    _commit(repo, "src/renamed.py", "of the flow\n")


@pytest.mark.parametrize("change", [_take_back, _delete, _take_back_and_hold_the_renamed_file])
def test_a_change_that_lands_at_the_new_name_of_the_target_is_named(repo: Path, change: Callable[[Path], None]) -> None:
    _change_on_the_target(repo, "src/cross.py", "of main\n")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge main", "main")
    _commit(repo, "src/cross.py", "of the flow\n")
    _merge_flow_and_target_into_each_other(repo)
    change(repo)
    _rename_on_the_target(repo, "src/cross.py", "src/renamed.py")

    assert _changed(repo) == ["src/cross.py"]


def test_a_file_only_the_target_changed_and_later_renamed_does_not_stop_the_flow(repo: Path) -> None:
    _merge_flow_and_target_into_each_other(repo)
    _rename_on_the_target(repo, "src/side.py", "src/renamed.py")

    assert _changed(repo) == []


RENAMED_LINES = [f"line {number}\n" for number in range(20)]


_edit_the_renamed_file = partial(_commit, path="src/renamed.py", text="".join([*RENAMED_LINES, "of the flow\n"]))


def _delete_the_renamed_file(repo: Path) -> None:
    _git(repo, "rm", "-q", "--", "src/renamed.py")
    _git(repo, "commit", "-q", "-m", "delete")


def _move_the_renamed_file(repo: Path) -> None:
    _git(repo, "mv", "src/renamed.py", "src/moved.py")
    _git(repo, "commit", "-q", "-m", "move")


def _edit_the_file_the_target_renames_again(repo: Path) -> None:
    _edit_the_renamed_file(repo)
    _rename_on_the_target(repo, "src/renamed.py", "src/renamed_again.py")


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (_edit_the_renamed_file, ["src/renamed.py"]),
        (_delete_the_renamed_file, ["src/renamed.py"]),
        (_move_the_renamed_file, ["src/moved.py", "src/renamed.py"]),
        (_edit_the_file_the_target_renames_again, ["src/renamed.py"]),
    ],
)
def test_a_change_at_the_new_name_does_not_bring_back_the_old_name(
    repo: Path, change: Callable[[Path], None], named: list[str]
) -> None:
    _change_on_the_target(repo, "src/before.py", "".join(RENAMED_LINES))
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge main", "main")
    _commit(repo, OWN, "own, once more\n")
    _rename_on_the_target(repo, "src/before.py", "src/renamed.py")
    _merge_flow_and_target_into_each_other(repo)
    change(repo)

    readiness = stage5._check_stage5_readiness(_context(repo, scope=named))

    assert (_changed(repo), readiness.ready) == (named, True)


def test_a_file_both_sides_deleted_after_two_merge_bases_does_not_stop_the_flow(repo: Path) -> None:
    _merge_flow_and_target_into_each_other(repo)
    _git(repo, "checkout", "-q", "main")
    _git(repo, "rm", "-q", "--", TAKEN)
    _git(repo, "commit", "-q", "-m", "delete on main")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _git(repo, "rm", "-q", "--", TAKEN)
    _git(repo, "commit", "-q", "-m", "delete")

    assert _changed(repo) == []


def test_three_merge_bases_tell_a_change_of_the_flow_from_one_of_the_target(repo: Path) -> None:
    _change_on_the_target(repo, "src/cross.py", "of main\n")
    _git(repo, "branch", "third", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge main", "main")
    _commit(repo, "src/cross.py", "of the flow\n")
    _git(repo, "checkout", "-q", "third")
    _commit(repo, "src/third.py", "third\n")
    merge_third = ("merge", "-q", "--no-ff", "-m", "merge the third", "third")
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _merge_flow_and_target_into_each_other(repo)
    _git(repo, *merge_third)
    _git(repo, "checkout", "-q", "main")
    _git(repo, *merge_third)
    _change_on_the_target(repo, "src/side.py", "side, once more\n")
    _take_back(repo)

    assert len(_git(repo, "merge-base", "--all", "HEAD", "main").split()) == 3
    assert _changed(repo) == ["src/cross.py"]


def _delete_in_the_renamed_directory(repo: Path) -> None:
    _git(repo, "rm", "-q", "--", "old/new.py")
    _git(repo, "commit", "-q", "-m", "delete")


def _move_out_of_the_renamed_directory(repo: Path) -> None:
    _git(repo, "mv", "old/new.py", "src/moved.py")
    _git(repo, "commit", "-q", "-m", "move")


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (_delete_in_the_renamed_directory, ("old/new.py",)),
        (_move_out_of_the_renamed_directory, ("old/new.py", "src/moved.py")),
    ],
)
def test_a_file_the_flow_removes_from_a_directory_the_target_renamed_is_named(
    repo: Path, change: Callable[[Path], None], named: tuple[str, ...]
) -> None:
    _git(repo, "config", "merge.directoryRenames", "false")
    _change_on_the_target(repo, "old/kept.py", "".join(RENAMED_LINES))
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge main", "main")
    _commit(repo, "old/new.py", "new\n")
    _rename_on_the_target(repo, "old", "renamed")
    _merge_flow_and_target_into_each_other(repo)
    change(repo)

    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))

    assert (readiness.ready, readiness.out_of_scope_files) == (False, named)


def _set_file(repo: Path, content: bytes | None) -> None:
    if content is None:
        _git(repo, "rm", "-q", "-f", "--ignore-unmatch", "--", "src/cross.py")
        return
    (repo / "src/cross.py").write_bytes(content)
    _git(repo, "add", "--", "src/cross.py")


def _merge_settled_as(repo: Path, other: str, content: bytes | None) -> None:
    subprocess.run(["git", "merge", "-q", "--no-ff", "--no-commit", other], cwd=repo, capture_output=True, check=False)
    _set_file(repo, content)
    _git(repo, "commit", "-q", "-m", "merge, settled by hand")


def _commit_in(repo: Path, year: int, message: str) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("GIT_COMMITTER_DATE", f"{year}-01-01T00:00:00Z")
        _git(repo, "commit", "-q", "-m", message)


def _merge_into_each_other_with_a_conflict(
    repo: Path,
    versions: tuple[bytes | None, bytes | None, bytes | None],
    settled_by_target: bytes | None,
    flow_year: int = 2040,
) -> None:
    before, of_the_flow, of_the_target = versions
    _git(repo, "checkout", "-q", "main")
    _set_file(repo, before)
    _git(repo, "commit", "-q", "-m", "before")
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge main", "main")
    _set_file(repo, of_the_flow)
    _commit_in(repo, flow_year, "of the flow")
    flow_tip = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    _set_file(repo, of_the_target)
    _commit_in(repo, 2041, "of the target")
    target_tip = _git(repo, "rev-parse", "HEAD")
    _merge_settled_as(repo, flow_tip, settled_by_target)
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _merge_settled_as(repo, target_tip, of_the_target)
    assert set(_git(repo, "merge-base", "--all", "HEAD", "main").split()) == {flow_tip, target_tip}


COMMON_LINES = "".join(RENAMED_LINES).encode()
TEXT_VERSIONS = (COMMON_LINES, b"of the flow\n" + COMMON_LINES, b"of main\n" + COMMON_LINES)


@pytest.mark.parametrize("flow_year", [2040, 2042], ids=["target newer", "flow newer"])
@pytest.mark.parametrize(
    "versions",
    [
        (b"before\n", None, b"of main\n"),
        (b"before\n", b"of the flow\n", None),
        (b"\0before", b"\0of the flow", b"\0of main"),
        TEXT_VERSIONS,
    ],
    ids=["deleted by the flow", "deleted by the target", "binary", "text"],
)
def test_a_conflict_of_the_merge_bases_does_not_hide_that_the_flow_restores_the_old_version(
    repo: Path, versions: tuple[bytes | None, bytes | None, bytes | None], flow_year: int
) -> None:
    _merge_into_each_other_with_a_conflict(repo, versions, settled_by_target=versions[1], flow_year=flow_year)

    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))

    assert (readiness.ready, readiness.out_of_scope_files) == (False, ("src/cross.py",))


def test_a_restored_version_is_named_when_the_target_renames_the_file_the_merge_bases_conflict_in(repo: Path) -> None:
    _merge_into_each_other_with_a_conflict(repo, TEXT_VERSIONS, settled_by_target=TEXT_VERSIONS[1])
    _rename_on_the_target(repo, "src/cross.py", "src/renamed.py")

    assert _changed(repo) == ["src/cross.py"]


def test_a_target_version_both_sides_kept_does_not_stop_the_flow_when_the_target_edits_it_again(repo: Path) -> None:
    of_the_target = TEXT_VERSIONS[2]
    _merge_into_each_other_with_a_conflict(repo, TEXT_VERSIONS, settled_by_target=of_the_target)
    _commit(repo, OWN, "own, once more\n")
    _change_on_the_target(repo, "src/cross.py", of_the_target.decode() + "edited again\n")

    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))

    assert (_changed(repo), readiness.ready) == ([OWN], True)


def test_the_target_branch_of_the_intent_is_the_one_compared(repo: Path) -> None:
    _git(repo, "checkout", "-q", "-b", "release", "main")
    _commit(repo, TAKEN, "released\n")
    _git(repo, "push", "-q", "origin", "release")
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge release", "release")

    released, _head, _error = stage5._stage5_diff_files(_context(repo, target_branch="release"))

    assert released == [OWN]
    assert _changed(repo) == [OWN, TAKEN]


def test_a_target_commit_that_cannot_be_fetched_stops_with_the_reason(repo: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", "--no-hardlinks", str(repo.parent / "origin.git"), str(other)], check=True)
    _commit(other, "src/later.py", "later\n")
    _git(other, "push", "-q", "origin", "main")
    tip = _git(other, "rev-parse", "HEAD")
    (repo.parent / "origin.git" / "objects" / tip[:2] / tip[2:]).unlink()

    files, _head, error = stage5._stage5_diff_files(_context(repo))
    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))

    assert files == []
    assert error is not None and "cannot be fetched" in error and tip in error
    assert not readiness.ready and "resume from calibrate" in str(readiness.detail)


@pytest.mark.parametrize("later_commits", [0, 1], ids=["to the change", "past the change"])
def test_a_local_plan_branch_moved_forward_cannot_hide_a_change(repo: Path, later_commits: int) -> None:
    _commit(repo, TAKEN, "other\n")
    head = _git(repo, "rev-parse", "HEAD")
    for number in range(later_commits):
        head = _git(repo, "commit-tree", f"{head}^{{tree}}", "-p", head, "-m", f"later {number}")
    _git(repo, "branch", "-f", PLAN_BRANCH, head)
    _git(repo, "update-ref", f"refs/remotes/origin/{PLAN_BRANCH}", head)

    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))

    assert _changed(repo) == [OWN, TAKEN]
    assert (readiness.ready, readiness.out_of_scope_files) == (False, (TAKEN,))


def test_a_deleted_local_plan_branch_and_a_moved_main_cannot_hide_a_change(repo: Path) -> None:
    _commit(repo, TAKEN, "other\n")
    _git(repo, "branch", "-D", PLAN_BRANCH)
    _git(repo, "update-ref", "-d", f"refs/remotes/origin/{PLAN_BRANCH}")
    _git(repo, "branch", "-f", "main", "HEAD")

    assert _changed(repo) == [OWN, TAKEN]


def test_a_plan_branch_never_published_is_not_taken_as_the_base(repo: Path) -> None:
    _commit(repo, TAKEN, "other\n")
    _git(repo.parent / "origin.git", "update-ref", "-d", f"refs/heads/{PLAN_BRANCH}")
    _git(repo, "branch", "-f", PLAN_BRANCH, "HEAD")

    assert _changed(repo) == [OWN, TAKEN]


def test_unpushed_commits_of_the_plan_do_not_stop_the_flow(repo: Path) -> None:
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "src/of_main.py", "main\n")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", PLAN_BRANCH)
    _commit(repo, "plans/I-1-demo/P-2-ANA-G4N.md", "plan\n")
    _commit(repo, "holon-knowledge/ledger/pending/plans/I-1-demo.jsonl", "{}\n")
    _git(repo, "merge", "-q", "--no-ff", "-m", "refresh the plan", "main")
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge the plan", PLAN_BRANCH)

    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))

    assert _git(repo, "log", "--oneline", f"origin/{PLAN_BRANCH}..{PLAN_BRANCH}")
    assert (readiness.ready, readiness.out_of_scope_files) == (True, ())


def test_an_execution_on_top_of_unpushed_plan_commits_is_not_stopped(repo: Path) -> None:
    _git(repo, "checkout", "-q", PLAN_BRANCH)
    _commit(repo, "plans/I-1-demo/P-2-ANA-G4N.md", "plan\n")
    _git(repo, "checkout", "-q", "-B", EXECUTION_BRANCH, PLAN_BRANCH)
    _commit(repo, OWN, "own\n")

    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))

    assert (_changed(repo), readiness.ready) == ([OWN], True)


def test_a_graft_cannot_hide_a_change(repo: Path) -> None:
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "src/later.py", "later\n")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _commit(repo, TAKEN, "other\n")
    target_tip, head = _git(repo, "rev-parse", "main"), _git(repo, "rev-parse", "HEAD")
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "grafts").write_text(f"{target_tip} {head}\n")

    assert _changed(repo) == [OWN, TAKEN]


def _publish_a_plan_commit_from_elsewhere(repo: Path, other: Path) -> str:
    subprocess.run(["git", "clone", "-q", "--no-hardlinks", str(repo.parent / "origin.git"), str(other)], check=True)
    _git(other, "checkout", "-q", PLAN_BRANCH)
    _commit(other, "plans/later.md", "later\n")
    _git(other, "push", "-q", "origin", PLAN_BRANCH)
    return _git(other, "rev-parse", "HEAD")


def test_a_plan_tip_missing_in_the_worktree_is_fetched(repo: Path, tmp_path: Path) -> None:
    tip = _publish_a_plan_commit_from_elsewhere(repo, tmp_path / "other")
    _split_record(str(repo), PLAN_BRANCH).write([PART])

    assert _changed(repo) == [OWN]
    assert _git(repo, "cat-file", "-t", tip) == "commit"


def test_a_plan_commit_that_cannot_be_fetched_stops_with_the_reason(repo: Path, tmp_path: Path) -> None:
    _split_record(str(repo), PLAN_BRANCH).write([PART])
    tip = _publish_a_plan_commit_from_elsewhere(repo, tmp_path / "other")
    (repo.parent / "origin.git" / "objects" / tip[:2] / tip[2:]).unlink()

    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))

    assert not readiness.ready
    assert "cannot be fetched" in str(readiness.detail) and PLAN_BRANCH in str(readiness.detail)


def _fail_reads_matching(
    repo: Path, monkeypatch: pytest.MonkeyPatch, name: str, message: str, times: int
) -> Callable[[], int]:
    shim, reads = repo.parent / "shim", repo.parent / "reads"
    shim.mkdir()
    reads.write_text("")
    (shim / "git").write_text(
        f"""#!/bin/sh
case "$*" in ls-remote*{name}*)
  echo read >> "{reads}"
  if [ "$(wc -l < "{reads}")" -le {times} ]; then echo "{message}" >&2; exit 128; fi;;
esac
exec "{shutil.which("git")}" "$@"
"""
    )
    (shim / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")
    return lambda: len(reads.read_text().splitlines())


@pytest.mark.parametrize(
    ("message", "failures", "expected_reads"),
    [
        ("fatal: unable to access: The requested URL returned error: 502", 1, 2),
        ("fatal: unable to access: The requested URL returned error: 502", 99, 6),
        ("fatal: Authentication failed", 99, 1),
    ],
    ids=["once", "always", "refused"],
)
def test_an_unreadable_plan_branch_of_a_split_flow_cannot_hide_a_change(
    repo: Path, monkeypatch: pytest.MonkeyPatch, message: str, failures: int, expected_reads: int
) -> None:
    _commit(repo, TAKEN, "other\n")
    _split_record(str(repo), PLAN_BRANCH).write([PART])
    _git(repo, "branch", "-f", PLAN_BRANCH, "HEAD")
    reads = _fail_reads_matching(repo, monkeypatch, PLAN_BRANCH, message, failures)

    with scoped_sleep_patch("sandbox_executor.flow.host_remote"):
        readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))

    assert reads() == expected_reads
    assert (readiness.ready, readiness.out_of_scope_files) == (False, (TAKEN,))


def test_a_healthy_split_flow_is_ready_although_the_plan_branch_cannot_be_read(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _split_record(str(repo), PLAN_BRANCH).write([PART])
    _fail_reads_matching(repo, monkeypatch, PLAN_BRANCH, "fatal: Authentication failed", 99)

    readiness = stage5._check_stage5_readiness(_context(repo, scope=[OWN]))

    assert (readiness.ready, readiness.out_of_scope_files) == (True, ())
