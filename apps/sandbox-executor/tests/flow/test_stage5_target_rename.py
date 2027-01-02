from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from sandbox_executor.flow import stage5, stage5_renames
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.git import GitCommandError

from tests.flow.test_stage5_target_content import EXECUTION_BRANCH, PLAN_BRANCH, _commit, _context, _git

ALPHA = "src/pkg/alpha.py"
BETA = "src/pkg/beta.py"
GAMMA = "src/pkg/gamma.py"
MOVED_BETA = "src/moved/beta.py"
MOVED_GAMMA = "src/moved/gamma.py"
OTHER = "src/other.py"
BASE_LINES = [f"alpha line {number}\n" for number in range(20)]
OTHER_LINES = [f"other line {number}\n" for number in range(20)]


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    origin, work, home = tmp_path / "origin.git", tmp_path / "work", tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    _git(work, "remote", "add", "origin", str(origin))
    _commit(work, ALPHA, "".join(BASE_LINES))
    _commit(work, OTHER, "".join(OTHER_LINES))
    _git(work, "branch", PLAN_BRANCH)
    _git(work, "push", "-q", "origin", "main", PLAN_BRANCH)
    _git(work, "checkout", "-q", "-b", EXECUTION_BRANCH, PLAN_BRANCH)
    return work


def _rename_on_main(repo: Path, old: str, new: str, *, edit_lines: list[str] | None = None) -> None:
    _git(repo, "checkout", "-q", "main")
    (repo / new).parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "mv", old, new)
    if edit_lines is not None:
        (repo / new).write_text("".join(edit_lines))
        _git(repo, "add", "--", new)
    _git(repo, "commit", "-q", "-m", f"rename {old} to {new}")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)


def _merge_main(repo: Path) -> None:
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge main", "main")


def _readiness(
    repo: Path,
    scope: list[str],
    *,
    record_start: bool = True,
    pr_diff_files: list[str] | None = None,
) -> tuple[stage5._Stage5Readiness, list[str]]:
    if record_start:
        context = _context(repo, scope=scope)
    else:
        context = FlowContext(
            target_worktree=str(repo),
            plan_branch=PLAN_BRANCH,
            execution_branch=EXECUTION_BRANCH,
            intent_data={"target_branch": "main", "scope": scope},
        )
    logs: list[str] = []
    context.log = logs.append
    return stage5._check_stage5_readiness(context, pr_diff_files=pr_diff_files), logs


def test_one_target_rename_admits_edited_touch_set_file(repo: Path) -> None:
    _commit(repo, ALPHA, "".join([*BASE_LINES, "flow edit\n"]))
    _rename_on_main(repo, ALPHA, BETA)
    _merge_main(repo)

    readiness, logs = _readiness(repo, [ALPHA])

    assert (readiness.ready, readiness.out_of_scope_files) == (True, ())
    assert any(BETA in line and ALPHA in line for line in logs)


def test_two_target_renames_in_one_merge_admit_edited_touch_set_file(repo: Path) -> None:
    _commit(repo, ALPHA, "".join([*BASE_LINES, "flow edit\n"]))
    _rename_on_main(repo, ALPHA, BETA)
    _rename_on_main(repo, BETA, GAMMA)
    _merge_main(repo)

    readiness, logs = _readiness(repo, [ALPHA])

    assert (readiness.ready, readiness.out_of_scope_files) == (True, ())
    assert any(GAMMA in line and ALPHA in line for line in logs)


def test_two_target_renames_across_two_merges_admit_edited_touch_set_file(repo: Path) -> None:
    _commit(repo, ALPHA, "".join([*BASE_LINES, "flow edit\n"]))
    _rename_on_main(repo, ALPHA, BETA)
    _merge_main(repo)
    _rename_on_main(repo, BETA, GAMMA)
    _merge_main(repo)

    readiness, logs = _readiness(repo, [ALPHA])

    assert (readiness.ready, readiness.out_of_scope_files) == (True, ())
    assert any(GAMMA in line and ALPHA in line for line in logs)


def test_target_rename_with_edit_in_one_commit_admits_touch_set_file(repo: Path) -> None:
    _commit(repo, ALPHA, "".join([*BASE_LINES, "flow edit at bottom\n"]))
    _rename_on_main(repo, ALPHA, BETA, edit_lines=["target edit at top\n", *BASE_LINES[1:]])
    _merge_main(repo)

    readiness, logs = _readiness(repo, [ALPHA])

    assert (readiness.ready, readiness.out_of_scope_files) == (True, ())
    assert any(BETA in line and ALPHA in line for line in logs)


def test_target_rename_with_edit_across_two_commits_admits_touch_set_file(repo: Path) -> None:
    _commit(repo, ALPHA, "".join([*BASE_LINES, "flow edit at bottom\n"]))
    step1_lines = ["target edit 1\n", *BASE_LINES[1:]]
    step2_lines = ["target edit 1\n", "target edit 2\n", *BASE_LINES[2:]]
    _rename_on_main(repo, ALPHA, BETA, edit_lines=step1_lines)
    _rename_on_main(repo, BETA, GAMMA, edit_lines=step2_lines)
    _merge_main(repo)

    readiness, logs = _readiness(repo, [ALPHA])

    assert (readiness.ready, readiness.out_of_scope_files) == (True, ())
    assert any(GAMMA in line and ALPHA in line for line in logs)


@pytest.mark.parametrize("scope", [["src/pkg/"], ["src/pkg/*.py"]], ids=["directory", "glob"])
def test_target_rename_admits_directory_and_glob_touch_set_entries(repo: Path, scope: list[str]) -> None:
    _commit(repo, ALPHA, "".join([*BASE_LINES, "flow edit\n"]))
    _rename_on_main(repo, ALPHA, MOVED_BETA)
    _merge_main(repo)

    readiness, logs = _readiness(repo, scope)

    assert (readiness.ready, readiness.out_of_scope_files) == (True, ())
    assert any(MOVED_BETA in line and ALPHA in line for line in logs)


def test_flow_rename_in_plain_commit_stays_reported(repo: Path) -> None:
    (repo / MOVED_BETA).parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "mv", ALPHA, MOVED_BETA)
    _git(repo, "commit", "-q", "-m", "flow rename")

    readiness, _logs = _readiness(repo, [ALPHA])

    assert readiness.ready is False
    assert MOVED_BETA in readiness.out_of_scope_files


def test_flow_rename_in_own_tree_of_target_merge_stays_reported(repo: Path) -> None:
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "src/unrelated.py", "unrelated\n")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _git(repo, "merge", "-q", "--no-ff", "--no-commit", "main")
    (repo / MOVED_BETA).parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "mv", ALPHA, MOVED_BETA)
    _git(repo, "commit", "-q", "-m", "merge main with flow rename")

    readiness, _logs = _readiness(repo, [ALPHA])

    assert readiness.ready is False
    assert MOVED_BETA in readiness.out_of_scope_files


def test_flow_rename_on_merged_side_branch_stays_reported(repo: Path) -> None:
    _git(repo, "checkout", "-q", "-b", "flow-side", EXECUTION_BRANCH)
    (repo / MOVED_BETA).parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "mv", ALPHA, MOVED_BETA)
    _git(repo, "commit", "-q", "-m", "side branch rename")
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    _commit(repo, "src/note.py", "note\n")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge flow side branch", "flow-side")

    readiness, _logs = _readiness(repo, [ALPHA, "src/note.py"])

    assert readiness.ready is False
    assert MOVED_BETA in readiness.out_of_scope_files


def test_flow_moves_file_again_after_target_rename_stays_reported(repo: Path) -> None:
    _commit(repo, ALPHA, "".join([*BASE_LINES, "flow edit\n"]))
    _rename_on_main(repo, ALPHA, MOVED_BETA)
    _merge_main(repo)
    _git(repo, "mv", MOVED_BETA, MOVED_GAMMA)
    _git(repo, "commit", "-q", "-m", "flow moves renamed file again")

    readiness, _logs = _readiness(repo, [ALPHA])

    assert readiness.ready is False
    assert MOVED_GAMMA in readiness.out_of_scope_files


def test_target_rename_of_non_touch_set_file_stays_reported(repo: Path) -> None:
    _commit(repo, OTHER, "".join([*OTHER_LINES, "flow edit outside scope\n"]))
    _rename_on_main(repo, OTHER, "src/other_moved.py")
    _merge_main(repo)

    readiness, _logs = _readiness(repo, [ALPHA])

    assert (readiness.ready, readiness.out_of_scope_files) == (False, ("src/other_moved.py",))


def test_reused_old_name_on_target_does_not_admit_third_file(repo: Path) -> None:
    _commit(repo, ALPHA, "".join([*BASE_LINES, "flow edit\n"]))
    _commit(repo, "src/third.py", "third file\n")
    _rename_on_main(repo, ALPHA, MOVED_BETA)
    _merge_main(repo)
    _git(repo, "checkout", "-q", "main")
    _commit(repo, ALPHA, "brand new file at old path\n")
    _git(repo, "push", "-q", "origin", "main")
    _merge_main(repo)

    readiness, _logs = _readiness(repo, [ALPHA])

    assert (readiness.ready, readiness.out_of_scope_files) == (False, ("src/third.py",))


def test_only_target_renamed_path_is_admitted_when_second_file_is_out_of_scope(repo: Path) -> None:
    _commit(repo, ALPHA, "".join([*BASE_LINES, "flow edit\n"]))
    _commit(repo, "src/extra.py", "extra edit\n")
    _rename_on_main(repo, ALPHA, MOVED_BETA)
    _merge_main(repo)

    readiness, logs = _readiness(repo, [ALPHA])

    assert (readiness.ready, readiness.out_of_scope_files) == (False, ("src/extra.py",))
    assert any(MOVED_BETA in line and ALPHA in line for line in logs)


def test_flow_without_start_record_still_reports_target_renamed_path(repo: Path) -> None:
    _commit(repo, ALPHA, "".join([*BASE_LINES, "flow edit\n"]))
    _rename_on_main(repo, ALPHA, MOVED_BETA)
    _merge_main(repo)

    readiness, _logs = _readiness(repo, [ALPHA], record_start=False)

    assert (readiness.ready, readiness.out_of_scope_files) == (False, (MOVED_BETA,))


def test_explicit_pr_diff_files_behaves_as_today(repo: Path) -> None:
    _commit(repo, ALPHA, "".join([*BASE_LINES, "flow edit\n"]))
    _rename_on_main(repo, ALPHA, MOVED_BETA)
    _merge_main(repo)

    readiness, _logs = _readiness(repo, [ALPHA], pr_diff_files=[MOVED_BETA])

    assert (readiness.ready, readiness.out_of_scope_files) == (False, (MOVED_BETA,))


def test_non_git_directory_behaves_as_today(tmp_path: Path) -> None:
    plain_dir = tmp_path / "not-a-git-repo"
    plain_dir.mkdir()
    context = FlowContext(target_worktree=str(plain_dir), intent_data={"scope": [ALPHA]})

    readiness = stage5._check_stage5_readiness(context)

    assert (readiness.ready, readiness.out_of_scope_files) == (True, ())


def test_unreadable_rename_history_fails_closed(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _commit(repo, ALPHA, "".join([*BASE_LINES, "flow edit\n"]))
    _rename_on_main(repo, ALPHA, MOVED_BETA)
    _merge_main(repo)

    def _fail_renames(scratch: str, old: str, new: str) -> list[tuple[str, str]]:
        raise GitCommandError(["diff-tree", old, new], 128, "corrupt")

    monkeypatch.setattr(stage5_renames, "_renames_between", _fail_renames)

    readiness, _logs = _readiness(repo, [ALPHA])

    assert (readiness.ready, readiness.out_of_scope_files) == (False, (MOVED_BETA,))


def test_no_rename_history_read_when_all_changes_are_in_scope(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _commit(repo, ALPHA, "".join([*BASE_LINES, "flow edit\n"]))
    _rename_on_main(repo, OTHER, "src/other_moved.py")
    _merge_main(repo)

    def _forbid_lookup(*_args: object, **_kwargs: object) -> list[str]:
        raise AssertionError("rename history must not be read when no file is out of scope")

    monkeypatch.setattr(stage5, "without_target_renames", _forbid_lookup)

    readiness, _logs = _readiness(repo, [ALPHA])

    assert (readiness.ready, readiness.out_of_scope_files) == (True, ())


def test_reused_intermediate_path_in_one_merge_stays_reported(repo: Path) -> None:
    _commit(repo, ALPHA, "".join([*BASE_LINES, "flow edit\n"]))
    _rename_on_main(repo, ALPHA, BETA)
    _rename_on_main(repo, BETA, GAMMA)
    _git(repo, "checkout", "-q", "main")
    _commit(repo, BETA, "unrelated new file at beta\n")
    _git(repo, "push", "-q", "origin", "main")
    _merge_main(repo)
    _commit(repo, BETA, "unrelated new file at beta\nflow edit on reused path\n")

    readiness, logs = _readiness(repo, [ALPHA])

    assert (readiness.ready, readiness.out_of_scope_files) == (False, (BETA,))
    assert any(GAMMA in line and ALPHA in line for line in logs)


def test_reused_intermediate_path_across_two_merges_stays_reported(repo: Path) -> None:
    _commit(repo, ALPHA, "".join([*BASE_LINES, "flow edit\n"]))
    _rename_on_main(repo, ALPHA, BETA)
    _merge_main(repo)
    _rename_on_main(repo, BETA, GAMMA)
    _git(repo, "checkout", "-q", "main")
    _commit(repo, BETA, "unrelated new file at beta\n")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    subprocess.run(["git", "merge", "-q", "--no-ff", "main"], cwd=repo, capture_output=True, text=True, check=False)
    (repo / BETA).write_text("unrelated new file at beta\n")
    (repo / GAMMA).write_text("".join([*BASE_LINES, "flow edit\n"]))
    _git(repo, "add", "--", BETA, GAMMA)
    _git(repo, "commit", "-q", "-m", "merge main")
    _commit(repo, BETA, "unrelated new file at beta\nflow edit on reused path\n")

    readiness, logs = _readiness(repo, [ALPHA])

    assert (readiness.ready, readiness.out_of_scope_files) == (False, (BETA,))
    assert any(GAMMA in line and ALPHA in line for line in logs)


def test_flow_file_at_vacated_intermediate_path_in_one_merge_stays_reported(repo: Path) -> None:
    _commit(repo, ALPHA, "".join([*BASE_LINES, "flow edit\n"]))
    _rename_on_main(repo, ALPHA, BETA)
    _rename_on_main(repo, BETA, GAMMA)
    _merge_main(repo)
    _commit(repo, BETA, "flow created file at vacated path\n")

    readiness, logs = _readiness(repo, [ALPHA])

    assert (readiness.ready, readiness.out_of_scope_files) == (False, (BETA,))
    assert any(GAMMA in line and ALPHA in line for line in logs)


def test_flow_file_at_vacated_intermediate_path_across_two_merges_stays_reported(repo: Path) -> None:
    _commit(repo, ALPHA, "".join([*BASE_LINES, "flow edit\n"]))
    _rename_on_main(repo, ALPHA, BETA)
    _merge_main(repo)
    _rename_on_main(repo, BETA, GAMMA)
    _merge_main(repo)
    _commit(repo, BETA, "flow created file at vacated path\n")

    readiness, logs = _readiness(repo, [ALPHA])

    assert (readiness.ready, readiness.out_of_scope_files) == (False, (BETA,))
    assert any(GAMMA in line and ALPHA in line for line in logs)


def test_deleted_and_recreated_renamed_path_stays_reported(repo: Path) -> None:
    _commit(repo, ALPHA, "".join([*BASE_LINES, "flow edit\n"]))
    _rename_on_main(repo, ALPHA, BETA)
    _merge_main(repo)
    _git(repo, "checkout", "-q", "main")
    _git(repo, "rm", "-q", BETA)
    _git(repo, "commit", "-q", "-m", "delete beta")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "checkout", "-q", EXECUTION_BRANCH)
    subprocess.run(["git", "merge", "-q", "--no-ff", "main"], cwd=repo, capture_output=True, text=True, check=False)
    _git(repo, "rm", "-q", "-f", BETA)
    _git(repo, "commit", "-q", "-m", "merge main")
    _commit(repo, BETA, "flow recreated deleted path\n")

    readiness, _logs = _readiness(repo, [ALPHA])

    assert (readiness.ready, readiness.out_of_scope_files) == (False, (BETA,))
