from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from sandbox_executor.git import run_git
from sandbox_executor.git_missing_object import (
    is_missing_on_the_remote_side,
    missing_object_id,
    missing_object_note,
    remote_missing_object_note,
)

from tests.git_retry_repos import commit_file, delete_loose_object, object_id, plain_repository, recorded_waits
from tests.process_helpers import checked_git

OLD_BLOB, OLD_TREE, OLD_COMMIT = "HEAD~1:a.txt", "HEAD~1^{tree}", "HEAD~1"
TIP_BLOB, TIP_TREE, TIP_COMMIT = "HEAD:a.txt", "HEAD^{tree}", "HEAD"
SIDE_BLOB, SIDE_TREE, SIDE_COMMIT = "side:b.txt", "side^{tree}", "side"

UNABLE_TO_READ = "fatal: unable to read {id}"
UNABLE_TO_READ_TREE = "fatal: unable to read tree ({id})"
COULD_NOT_READ = "error: Could not read {id}"
INVALID_OBJECT = "error: invalid object 100644 {id} for 'a.txt'"
NOT_A_TREE = "fatal: not a tree object: {id}"
SHA1_FILE_OF = "error: unable to read sha1 file of {path} ({id})"
RESUME_MARK = "resume the flow"
ANY_OBJECT = "0123456789abcdef0123456789abcdef01234567"
ABSENT_OBJECT = "1234567890" * 4

DIFF = ("diff", "HEAD~1", "HEAD")
LOG_WITH_PATCHES = ("log", "-p")
SHOW = ("show", "HEAD~1")
ARCHIVE = ("archive", "HEAD~1")
DETACH_TO_OLDER = ("checkout", "-q", "--detach", "HEAD~1")
RESET = ("reset", "-q", "--hard", "HEAD~1")
MERGE = ("merge", "-q", "-m", "merged", "side")
COMMIT = ("commit", "-q", "-m", "x")
PUSH = ("push", "-q", "{remote}", "main")


@pytest.fixture(autouse=True)
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    return recorded_waits(monkeypatch)


@dataclass(frozen=True)
class Cell:
    deleted: str
    arguments: tuple[str, ...]
    wording: str
    exit_code: int
    named: str = ""

    def __str__(self) -> str:
        return f"{self.deleted} deleted, {self.arguments[0]} {self.exit_code}"


_CELLS_NAMING_AN_OBJECT = [
    Cell(OLD_BLOB, DIFF, UNABLE_TO_READ, 128),
    Cell(OLD_BLOB, LOG_WITH_PATCHES, UNABLE_TO_READ, 128),
    Cell(OLD_BLOB, SHOW, UNABLE_TO_READ, 128),
    Cell(OLD_BLOB, ARCHIVE, INVALID_OBJECT, 255),
    Cell(OLD_BLOB, RESET, SHA1_FILE_OF.format(path="a.txt", id="{id}"), 128),
    Cell(OLD_BLOB, PUSH, UNABLE_TO_READ, 1),
    Cell(SIDE_BLOB, MERGE, SHA1_FILE_OF.format(path="b.txt", id="{id}"), 2),
    Cell(TIP_BLOB, COMMIT, INVALID_OBJECT, 1),
    Cell(OLD_TREE, DIFF, UNABLE_TO_READ_TREE, 128),
    Cell(OLD_TREE, LOG_WITH_PATCHES, UNABLE_TO_READ_TREE, 128),
    Cell(OLD_TREE, SHOW, UNABLE_TO_READ_TREE, 128),
    Cell(OLD_TREE, ARCHIVE, NOT_A_TREE, 128, named=OLD_COMMIT),
    Cell(OLD_TREE, DETACH_TO_OLDER, COULD_NOT_READ, 128),
    Cell(OLD_TREE, RESET, UNABLE_TO_READ_TREE, 128, named=OLD_COMMIT),
    Cell(OLD_TREE, PUSH, "fatal: bad tree object {id}", 1),
    Cell(SIDE_TREE, MERGE, COULD_NOT_READ, 2),
    Cell(TIP_TREE, ("checkout", "-q", "--detach"), "fatal: unable to parse commit {id}", 128, named=TIP_COMMIT),
    Cell(TIP_TREE, ("checkout", "-q", "-f", "--detach", "HEAD"), COULD_NOT_READ, 128),
    Cell(OLD_COMMIT, ("log",), COULD_NOT_READ, 128),
    Cell(OLD_COMMIT, ARCHIVE, NOT_A_TREE, 128),
    Cell(OLD_COMMIT, DETACH_TO_OLDER, UNABLE_TO_READ_TREE, 128),
    Cell(OLD_COMMIT, PUSH, COULD_NOT_READ, 1),
    Cell(TIP_COMMIT, ("checkout", "-q", "-f", "--detach", "HEAD"), UNABLE_TO_READ_TREE, 128),
]

_CELLS_LEFT_AS_GIT_PRINTED_THEM = [
    Cell(OLD_BLOB, DETACH_TO_OLDER, INVALID_OBJECT, 0),
    Cell(TIP_TREE, COMMIT, "error: bad tree object HEAD", 128),
    Cell(TIP_COMMIT, COMMIT, "fatal: could not parse HEAD", 128),
    Cell(OLD_COMMIT, DIFF, "fatal: bad object HEAD~1", 128),
    Cell(OLD_COMMIT, SHOW, "fatal: bad object HEAD~1", 128),
    Cell(OLD_COMMIT, RESET, "fatal: Could not parse object 'HEAD~1'.", 128),
    Cell(SIDE_COMMIT, MERGE, "merge: side - not something we can merge", 1),
]


def _repository_with_a_side_branch(path: Path) -> Path:
    repo = plain_repository(path, ("one\n", "two\n"))
    checked_git(repo, "branch", "side", "HEAD~1")
    checked_git(repo, "checkout", "-q", "side")
    commit_file(repo, "b.txt", "side\n", "side")
    checked_git(repo, "checkout", "-q", "main")
    return repo


def _run_in_a_repository_missing_an_object(tmp_path: Path, cell: Cell) -> tuple[subprocess.CompletedProcess[str], str]:
    repo = _repository_with_a_side_branch(tmp_path / "repo")
    remote = tmp_path / "remote.git"
    checked_git(tmp_path, "init", "-q", "--bare", str(remote))
    named = object_id(repo, cell.named or cell.deleted)
    if cell.arguments == COMMIT:
        (repo / "c.txt").write_text("beside\n", encoding="utf-8")
        checked_git(repo, "add", "--", "c.txt")
    delete_loose_object(repo, cell.deleted)
    arguments = [argument.format(remote=remote) for argument in cell.arguments]
    return run_git(arguments, cwd=str(repo), check=False), named


@pytest.mark.parametrize("cell", _CELLS_NAMING_AN_OBJECT, ids=str)
def test_a_failed_command_that_names_a_missing_object_says_how_to_resume(tmp_path: Path, cell: Cell) -> None:
    result, named = _run_in_a_repository_missing_an_object(tmp_path, cell)
    assert cell.wording.format(id=named) in result.stderr.splitlines()
    assert result.returncode == cell.exit_code
    assert result.stderr.splitlines()[0] == missing_object_note(named)
    assert result.stderr.count(RESUME_MARK) == 1


@pytest.mark.parametrize("cell", _CELLS_LEFT_AS_GIT_PRINTED_THEM, ids=str)
def test_a_result_that_names_no_object_id_or_exits_zero_is_left_as_git_printed_it(tmp_path: Path, cell: Cell) -> None:
    result, named = _run_in_a_repository_missing_an_object(tmp_path, cell)
    assert cell.wording.format(id=named) in result.stderr.splitlines()
    assert result.returncode == cell.exit_code
    assert RESUME_MARK not in result.stderr


@pytest.mark.parametrize("deleted", [OLD_BLOB, OLD_TREE, OLD_COMMIT])
def test_a_push_whose_object_is_missing_locally_gets_the_local_note_beside_the_remote_lines(
    tmp_path: Path, deleted: str
) -> None:
    result, named = _run_in_a_repository_missing_an_object(tmp_path, Cell(deleted, PUSH, "", 1))
    assert "error: remote unpack failed" in result.stderr
    assert "[remote rejected]" in result.stderr
    assert result.returncode == 1
    assert result.stderr.splitlines()[0] == missing_object_note(named)


@pytest.mark.parametrize("subcommand", ["fetch", "clone"])
@pytest.mark.parametrize(
    ("deleted", "wording"),
    [
        (OLD_BLOB, "remote: fatal: unable to read {id}"),
        (OLD_TREE, "remote: fatal: bad tree object {id}"),
        (OLD_COMMIT, "error: Could not read {id}"),
        (TIP_COMMIT, "fatal: git upload-pack: not our ref {id}"),
    ],
)
def test_an_object_missing_in_the_remote_repository_is_not_answered_with_fetch_advice(
    tmp_path: Path, subcommand: str, deleted: str, wording: str
) -> None:
    remote = plain_repository(tmp_path / "remote", ("one\n", "two\n"))
    missing = delete_loose_object(remote, deleted)
    local = tmp_path / "local"
    checked_git(tmp_path, "init", "-q", str(local))
    arguments = {
        "fetch": ["fetch", "-q", str(remote), "main"],
        "clone": ["clone", "-q", "--no-local", str(remote), str(tmp_path / "copy")],
    }[subcommand]
    result = run_git(arguments, cwd=str(local), check=False)
    assert wording.format(id=missing) in result.stderr
    assert result.returncode == 128
    note = result.stderr.splitlines()[0]
    assert missing in note
    assert "missing in the remote repository" in note
    assert RESUME_MARK in note
    assert "fetch" not in note
    assert result.stderr.count(RESUME_MARK) == 1


@pytest.mark.parametrize(
    "arguments",
    [
        ["rev-parse", "--verify", "-q", f"{ABSENT_OBJECT}^{{commit}}"],
        ["cat-file", "-e", ABSENT_OBJECT],
        ["show", ABSENT_OBJECT],
    ],
)
def test_an_expected_probe_for_an_object_that_does_not_exist_is_unchanged(tmp_path: Path, arguments: list[str]) -> None:
    repo = plain_repository(tmp_path / "repo")
    told_by_git = subprocess.run(["git", *arguments], cwd=repo, capture_output=True, text=True, check=False)
    result = run_git(arguments, cwd=str(repo), check=False)
    assert told_by_git.returncode != 0
    assert (result.returncode, result.stdout, result.stderr) == (
        told_by_git.returncode,
        told_by_git.stdout,
        told_by_git.stderr,
    )


@pytest.mark.parametrize(
    "line",
    [
        "error: could not parse commit {id}",
        "error: cannot read '{id}'",
        "fatal: remote error: upload-pack: not our ref {id}",
        "remote: error: invalid object 100644 {id} for 'a.txt'",
        "remote: fatal: not a tree object: {id}",
    ],
)
def test_a_wording_real_git_prints_after_another_listed_line_or_for_a_remote_names_the_object_by_itself(
    line: str,
) -> None:
    assert missing_object_id(f"{line.format(id=ANY_OBJECT)}\n") == ANY_OBJECT


@pytest.mark.parametrize(
    "line",
    [
        "warning: unable to read {id}",
        "hint: could not read {id}",
        "unable to read {id}",
        "fatal: bad object {id}",
        "fatal: Not a valid object name {id}",
        "fatal: Could not parse object '{id}'.",
        "merge: {id} - not something we can merge",
        "fatal: git upload-pack: not our ref HEAD",
    ],
)
def test_a_line_that_is_no_error_or_only_echoes_the_typed_revision_names_no_missing_object(line: str) -> None:
    assert missing_object_id(f"{line.format(id=ANY_OBJECT)}\n") is None


@pytest.mark.parametrize("note_of", [missing_object_note, remote_missing_object_note])
def test_a_text_that_already_carries_either_note_gets_no_second_note(note_of: Callable[[str], str]) -> None:
    assert missing_object_id(f"{note_of(ANY_OBJECT)}\nfatal: unable to read {ANY_OBJECT}\n") is None


@pytest.mark.parametrize(
    ("subcommand", "lines", "is_remote"),
    [
        ("clone", ["fatal: unable to read {id}"], True),
        ("fetch", ["remote: fatal: unable to read {id}"], True),
        ("fetch", ["error: Could not read {id}", "fatal: git upload-pack: not our ref {id}"], True),
        ("fetch", ["error: Could not read {id}", "fatal: remote error: upload-pack: not our ref {id}"], True),
        ("pull", ["fatal: unable to read {id}", "fatal: protocol error: bad pack header on the remote side"], True),
        ("push", ["remote: fatal: unable to read {id}"], True),
        ("fetch", ["fatal: unable to read {id}", "fatal: the remote end hung up unexpectedly"], False),
        ("fetch", ["remote: Enumerating objects: 3, done.", "fatal: unable to read {id}"], False),
        (
            "push",
            ["fatal: unable to read {id}", "remote: error: remote unpack failed", "fatal: remote error: x"],
            False,
        ),
        ("show", ["fatal: unable to read {id}"], False),
        (None, ["fatal: unable to read {id}"], False),
    ],
)
def test_the_side_that_misses_the_object_is_told_from_the_subcommand_and_the_remote_lines(
    subcommand: str | None, lines: list[str], is_remote: bool
) -> None:
    error_text = "\n".join(lines).format(id=ANY_OBJECT)
    assert is_missing_on_the_remote_side(subcommand, error_text, ANY_OBJECT) is is_remote
