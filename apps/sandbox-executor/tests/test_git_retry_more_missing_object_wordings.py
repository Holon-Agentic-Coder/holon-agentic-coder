from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from sandbox_executor.git import run_git
from sandbox_executor.git_missing_object import missing_object_id, missing_object_note

from tests.git_retry_repos import delete_loose_object, plain_repository
from tests.process_helpers import checked_git

RESUME_MARK = "resume the flow"
ANY_OBJECT = "0123456789abcdef0123456789abcdef01234567"
ABSENT_OBJECT = "12345678ab" * 4


def _assert_missing_object_noted(result: subprocess.CompletedProcess[str], named: str, expected_wording: str) -> None:
    lines = result.stderr.splitlines()
    assert expected_wording in lines
    assert result.returncode != 0
    assert lines[0] == missing_object_note(named)
    assert result.stderr.count(RESUME_MARK) == 1


def test_rev_list_objects_with_deleted_blob_gives_resume_note(tmp_path: Path) -> None:
    repo = plain_repository(tmp_path / "repo")
    blob = delete_loose_object(repo, "HEAD:a.txt")
    direct = subprocess.run(["git", "rev-list", "--objects", "HEAD"], cwd=repo, capture_output=True, text=True)
    result = run_git(["rev-list", "--objects", "HEAD"], cwd=str(repo), check=False)
    assert result.returncode == direct.returncode != 0
    _assert_missing_object_noted(result, blob, f"fatal: missing blob object '{blob}'")


def test_grep_with_deleted_blob_gives_resume_note(tmp_path: Path) -> None:
    repo = plain_repository(tmp_path / "repo")
    blob = delete_loose_object(repo, "HEAD:a.txt")
    direct = subprocess.run(["git", "grep", "one", "HEAD"], cwd=repo, capture_output=True, text=True)
    result = run_git(["grep", "one", "HEAD"], cwd=str(repo), check=False)
    assert result.returncode == direct.returncode != 0
    _assert_missing_object_noted(result, blob, f"error: 'HEAD:a.txt': unable to read {blob}")


def test_blame_with_deleted_blob_gives_resume_note(tmp_path: Path) -> None:
    repo = plain_repository(tmp_path / "repo", ("one\n", "two\n"))
    blob = delete_loose_object(repo, "HEAD~1:a.txt")
    direct = subprocess.run(["git", "blame", "HEAD", "--", "a.txt"], cwd=repo, capture_output=True, text=True)
    result = run_git(["blame", "HEAD", "--", "a.txt"], cwd=str(repo), check=False)
    assert result.returncode == direct.returncode != 0
    _assert_missing_object_noted(result, blob, f"fatal: Cannot read blob {blob} for path a.txt")


def test_show_of_annotated_tag_with_deleted_target_object_gives_resume_note(tmp_path: Path) -> None:
    repo = plain_repository(tmp_path / "repo", ("one\n", "two\n"))
    checked_git(repo, "tag", "-a", "-m", "release", "v1", "HEAD~1")
    target_id = delete_loose_object(repo, "HEAD~1")
    direct = subprocess.run(["git", "show", "v1"], cwd=repo, capture_output=True, text=True)
    result = run_git(["show", "v1"], cwd=str(repo), check=False)
    assert result.returncode == direct.returncode != 0
    _assert_missing_object_noted(result, target_id, f"error: could not read object {target_id}")


@pytest.mark.parametrize(
    "line",
    [
        "fatal: missing blob object '{id}'",
        "error: 'HEAD:a.txt': unable to read {id}",
        "fatal: Cannot read blob {id} for path a.txt",
        "error: could not read object {id}",
        "fatal: could not read object {id}",
    ],
)
def test_literal_wordings_name_the_missing_object(line: str) -> None:
    assert missing_object_id(f"{line.format(id=ANY_OBJECT)}\n") == ANY_OBJECT


@pytest.mark.parametrize(
    "line",
    [
        "warning: missing blob object '{id}'",
        "hint: Cannot read blob {id} for path a.txt",
        "could not read object {id}",
        "fatal: missing blob object 'not-an-id'",
    ],
)
def test_non_error_or_non_id_wordings_name_no_missing_object(line: str) -> None:
    assert missing_object_id(f"{line.format(id=ANY_OBJECT)}\n") is None


def test_nonexistent_name_still_gets_no_note(tmp_path: Path) -> None:
    repo = plain_repository(tmp_path / "repo")
    direct = subprocess.run(["git", "show", ABSENT_OBJECT], cwd=repo, capture_output=True, text=True)
    result = run_git(["show", ABSENT_OBJECT], cwd=str(repo), check=False)
    assert (result.returncode, result.stderr) == (direct.returncode, direct.stderr)
    assert RESUME_MARK not in result.stderr
