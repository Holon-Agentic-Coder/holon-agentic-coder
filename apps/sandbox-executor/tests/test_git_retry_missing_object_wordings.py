from __future__ import annotations

import os
import shlex
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest
from sandbox_executor.git import run_git
from sandbox_executor.git_missing_object import (
    BLOB_READ,
    is_missing_on_the_remote_side,
    missing_object_id,
    missing_object_note,
    remote_missing_object_note,
)

from tests.git_retry_repos import commit_file, delete_loose_object, plain_repository
from tests.process_helpers import checked_git

OLD_BLOB, OLD_TREE, OLD_COMMIT = "HEAD~1:a.txt", "HEAD~1^{tree}", "HEAD~1"
TIP_BLOB, TIP_TREE, TIP_COMMIT = "HEAD:a.txt", "HEAD^{tree}", "HEAD"
SIDE_BLOB, SIDE_TREE, SIDE_COMMIT = "side:b.txt", "side^{tree}", "side"
BLOB_CHANGED_ON_THE_SIDE = "side:a.txt"

UNABLE_TO_READ = "fatal: unable to read {id}"
UNABLE_TO_READ_TREE = "fatal: unable to read tree ({id})"
UNABLE_TO_READ_BLOB = "fatal: unable to read blob object {id}"
BAD_OBJECT = "fatal: bad object {id}"
COULD_NOT_READ = "error: Could not read {id}"
INVALID_OBJECT = "error: invalid object 100644 {id} for 'a.txt'"
NOT_A_TREE = "fatal: not a tree object: {id}"
SHA1_FILE_OF = "error: unable to read sha1 file of {path} ({id})"
SERVING_PROCESS_PREFIX = "fatal: git upload-pack: "
RESUME_MARK = "resume the flow"
ANY_OBJECT = "0123456789abcdef0123456789abcdef01234567"
ABSENT_OBJECT = "12345678ab" * 4

DIFF = ("diff", "HEAD~1", "HEAD")
LOG_WITH_PATCHES = ("log", "-p")
SHOW = ("show", "HEAD~1")
ARCHIVE = ("archive", "HEAD~1")
DETACH_TO_OLDER = ("checkout", "-q", "--detach", "HEAD~1")
DETACH_TO_OLDER_MERGING_A_LOCAL_CHANGE = ("checkout", "-q", "-m", "--detach", "HEAD~1")
RESET = ("reset", "-q", "--hard", "HEAD~1")
MERGE = ("merge", "-q", "-m", "merged", "side")
COMMIT = ("commit", "-q", "-m", "x")
PUSH = ("push", "-q", "{remote}", "main")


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
    Cell(OLD_BLOB, MERGE, UNABLE_TO_READ_BLOB, 128),
    Cell(TIP_BLOB, MERGE, UNABLE_TO_READ_BLOB, 128),
    Cell(BLOB_CHANGED_ON_THE_SIDE, MERGE, UNABLE_TO_READ_BLOB, 128),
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
    Cell(TIP_COMMIT, PUSH, BAD_OBJECT, 1),
]

_CELLS_LEFT_AS_GIT_PRINTED_THEM = [
    Cell(OLD_BLOB, DETACH_TO_OLDER, INVALID_OBJECT, 0),
    Cell(TIP_TREE, COMMIT, "error: bad tree object HEAD", 128),
    Cell(TIP_COMMIT, COMMIT, "fatal: could not parse HEAD", 128),
    Cell(OLD_COMMIT, DIFF, "fatal: bad object HEAD~1", 128),
    Cell(OLD_COMMIT, SHOW, "fatal: bad object HEAD~1", 128),
    Cell(SIDE_COMMIT, MERGE, "merge: side - not something we can merge", 1),
]


def _repository_with_a_side_branch(path: Path) -> Path:
    # why: a file changed on both sides makes a merge read its three versions and merge their contents
    repo = plain_repository(path, ("top\nmiddle\nbottom\n", "changed top\nmiddle\nbottom\n"))
    checked_git(repo, "branch", "side", "HEAD~1")
    checked_git(repo, "checkout", "-q", "side")
    (repo / "a.txt").write_text("top\nmiddle\nchanged bottom\n", encoding="utf-8")
    checked_git(repo, "add", "--", "a.txt")
    commit_file(repo, "b.txt", "side\n", "side")
    checked_git(repo, "checkout", "-q", "main")
    return repo


def _run_in_a_repository_missing_an_object(tmp_path: Path, cell: Cell) -> tuple[subprocess.CompletedProcess[str], str]:
    repo = _repository_with_a_side_branch(tmp_path / "repo")
    remote = tmp_path / "remote.git"
    checked_git(tmp_path, "init", "-q", "--bare", str(remote))
    named = checked_git(repo, "rev-parse", "--verify", cell.named or cell.deleted)
    if cell.arguments == COMMIT:
        (repo / "c.txt").write_text("beside\n", encoding="utf-8")
        checked_git(repo, "add", "--", "c.txt")
    if cell.arguments == DETACH_TO_OLDER_MERGING_A_LOCAL_CHANGE:
        (repo / "a.txt").write_text("changed top\nlocal middle\nbottom\n", encoding="utf-8")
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


def test_a_reset_to_a_deleted_commit_gets_the_note_only_from_a_git_that_names_the_object(tmp_path: Path) -> None:
    cell = Cell(OLD_COMMIT, RESET, "fatal: Could not parse object 'HEAD~1'.", 128)
    result, named = _run_in_a_repository_missing_an_object(tmp_path, cell)
    lines = result.stderr.splitlines()
    # why: a newer git prints the line with the object id before the line that echoes the typed revision
    git_names_the_object = COULD_NOT_READ.format(id=named) in lines
    assert cell.wording in lines
    assert result.returncode == cell.exit_code
    assert (lines[0] == missing_object_note(named)) is git_names_the_object
    assert result.stderr.count(RESUME_MARK) == int(git_names_the_object)


def test_a_detached_checkout_that_merges_a_local_change_names_the_blob_it_cannot_read(tmp_path: Path) -> None:
    cell = Cell(TIP_BLOB, DETACH_TO_OLDER_MERGING_A_LOCAL_CHANGE, "", 128)
    result, named = _run_in_a_repository_missing_an_object(tmp_path, cell)
    # why: an older git merges the file contents here, a newer git first resets to the commit; both read the blob
    wordings = {UNABLE_TO_READ_BLOB.format(id=named), SHA1_FILE_OF.format(path="a.txt", id=named)}
    assert wordings & set(result.stderr.splitlines())
    assert result.returncode == cell.exit_code
    assert result.stderr.splitlines()[0] == missing_object_note(named)
    assert result.stderr.count(RESUME_MARK) == 1


@pytest.mark.parametrize(
    ("arguments", "wording"),
    [(("archive", TIP_BLOB), NOT_A_TREE), (("diff-tree", TIP_BLOB, "HEAD"), UNABLE_TO_READ_TREE)],
)
def test_an_existing_blob_named_where_git_needs_a_tree_is_not_called_missing(
    tmp_path: Path, arguments: tuple[str, ...], wording: str
) -> None:
    repo = plain_repository(tmp_path / "repo")
    blob = checked_git(repo, "rev-parse", TIP_BLOB)
    result = run_git(list(arguments), cwd=str(repo), check=False)
    assert result.stderr.splitlines() == [wording.format(id=blob)]
    assert result.returncode == 128


@pytest.mark.parametrize("deleted", [OLD_BLOB, OLD_TREE, OLD_COMMIT, TIP_COMMIT])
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


def test_a_local_clone_of_a_repository_missing_its_tip_commit_names_the_commit_in_the_remote_repository(
    tmp_path: Path,
) -> None:
    remote = plain_repository(tmp_path / "remote")
    missing = delete_loose_object(remote, TIP_COMMIT)
    result = run_git(["clone", "-q", str(remote), str(tmp_path / "copy")], cwd=str(tmp_path), check=False)
    assert f"with nonexistent object {missing}" in result.stderr
    assert result.returncode == 128
    assert result.stderr.splitlines()[0] == remote_missing_object_note(missing)
    assert result.stderr.count(RESUME_MARK) == 1


def _lines_of_each_process(error_text: str) -> tuple[list[str], list[str]]:
    # why: the serving and the asking git share one stderr, so only the order inside each process is fixed
    lines = error_text.splitlines(keepends=True)
    serving = [line for line in lines if line.startswith(SERVING_PROCESS_PREFIX)]
    asking = [line for line in lines if not line.startswith(SERVING_PROCESS_PREFIX)]
    return serving, asking


def _assert_a_probe_is_left_as_git_answered_it(repo: Path, arguments: list[str]) -> None:
    told_by_git = subprocess.run(["git", *arguments], cwd=repo, capture_output=True, text=True, check=False)
    result = run_git(arguments, cwd=str(repo), check=False)
    assert told_by_git.returncode != 0
    assert (result.returncode, result.stdout) == (told_by_git.returncode, told_by_git.stdout)
    assert _lines_of_each_process(result.stderr) == _lines_of_each_process(told_by_git.stderr)
    assert RESUME_MARK not in result.stderr
    assert "git could not read object" not in result.stderr


@pytest.mark.parametrize(
    "arguments",
    [
        ["rev-parse", "--verify", "-q", f"{ABSENT_OBJECT}^{{commit}}"],
        ["cat-file", "-e", ABSENT_OBJECT],
        ["show", ABSENT_OBJECT],
        ["show", ABSENT_OBJECT.upper()],
        ["update-ref", "refs/heads/other", ABSENT_OBJECT],
        ["push", "-q", ".", f"{ABSENT_OBJECT}:refs/heads/other"],
        ["fetch", "-q", ".", ABSENT_OBJECT],
        ["fetch", "-q", ".", f"{ABSENT_OBJECT.upper()}:refs/heads/other"],
        ["pull", "-q", ".", ABSENT_OBJECT],
    ],
)
def test_an_expected_probe_for_an_object_that_does_not_exist_is_unchanged(tmp_path: Path, arguments: list[str]) -> None:
    repo = plain_repository(tmp_path / "repo")
    _assert_a_probe_is_left_as_git_answered_it(repo, arguments)


_FETCH_OF_AN_ABSENT_OBJECT = ["fetch", "-q", ".", ABSENT_OBJECT]
_PULL_OF_AN_ABSENT_OBJECT = ["pull", "-q", ".", ABSENT_OBJECT]
_HELPER_LINE = f"fatal: git upload-pack: not our ref {ABSENT_OBJECT}"
_CALLER_LINE = f"fatal: remote error: upload-pack: not our ref {ABSENT_OBJECT}"


def _git_answers_each_fetch_and_pull_with(
    monkeypatch: pytest.MonkeyPatch, directory: Path, *answers: Sequence[str]
) -> None:
    unused_answers = directory / "answers"
    unused_answers.mkdir(parents=True)
    for number, lines in enumerate(answers):
        (unused_answers / str(number)).write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    fake_git = directory / "bin" / "git"
    fake_git.parent.mkdir()
    # why: a git wrapper found first on PATH looks for the real git on PATH itself, so it must not find this fake
    real_git = f"PATH={shlex.quote(os.environ['PATH'])} exec git"
    script = [
        "#!/bin/sh",
        f'case "$1" in fetch|pull) ;; *) {real_git} "$@" ;; esac',
        f'answer=$(ls "{unused_answers}" | head -n 1)',
        f'cat "{unused_answers}/$answer" >&2',
        f'rm "{unused_answers}/$answer"',
        "exit 128",
    ]
    fake_git.write_text("\n".join([*script, ""]), encoding="utf-8")
    fake_git.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_git.parent), prepend=os.pathsep)


@pytest.mark.parametrize("arguments", [_FETCH_OF_AN_ABSENT_OBJECT, _PULL_OF_AN_ABSENT_OBJECT], ids=["fetch", "pull"])
@pytest.mark.parametrize(
    ("first_order", "second_order"),
    [
        ((_HELPER_LINE, _CALLER_LINE), (_CALLER_LINE, _HELPER_LINE)),
        ((_CALLER_LINE, _HELPER_LINE), (_HELPER_LINE, _CALLER_LINE)),
    ],
    ids=["helper-line-first", "caller-line-first"],
)
def test_a_probe_whose_two_lines_git_prints_in_the_other_order_counts_as_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: list[str],
    first_order: Sequence[str],
    second_order: Sequence[str],
) -> None:
    repo = plain_repository(tmp_path / "repo")
    _git_answers_each_fetch_and_pull_with(monkeypatch, tmp_path / "fake", first_order, second_order)
    _assert_a_probe_is_left_as_git_answered_it(repo, arguments)


@pytest.mark.parametrize("arguments", [_FETCH_OF_AN_ABSENT_OBJECT, _PULL_OF_AN_ABSENT_OBJECT], ids=["fetch", "pull"])
@pytest.mark.parametrize(
    "second_lines",
    [
        (_CALLER_LINE,),
        (_CALLER_LINE, _HELPER_LINE, "warning: one more line"),
        (_CALLER_LINE, _HELPER_LINE, _HELPER_LINE),
        (_CALLER_LINE, _HELPER_LINE.replace("not our ref", "no ref of ours")),
    ],
    ids=["missing", "added", "doubled", "changed"],
)
def test_a_probe_with_a_missing_added_or_changed_line_counts_as_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: list[str], second_lines: Sequence[str]
) -> None:
    repo = plain_repository(tmp_path / "repo")
    first_lines = (_HELPER_LINE, _CALLER_LINE)
    _git_answers_each_fetch_and_pull_with(monkeypatch, tmp_path / "fake", first_lines, second_lines)
    with pytest.raises(AssertionError, match=r"^assert \(\[.*'fatal: "):
        _assert_a_probe_is_left_as_git_answered_it(repo, arguments)


@pytest.mark.parametrize(
    "line",
    [
        "error: could not parse commit {id}",
        "error: cannot read '{id}'",
        "remote: error: invalid object 100644 {id} for 'a.txt'",
        "remote: fatal: unable to read tree ({id})",
        "fatal: not a tree object: {id}",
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
        "fatal: trying to write ref 'refs/heads/main' with nonexistent object {id}",
        "fatal: git upload-pack: not our ref {id}",
        "fatal: remote error: upload-pack: not our ref {id}",
        "remote: fatal: not a tree object: {id}",
        "fatal: Not a valid object name {id}",
        "fatal: Could not parse object '{id}'.",
        "merge: {id} - not something we can merge",
        "fatal: git upload-pack: not our ref HEAD",
    ],
)
def test_a_line_that_is_no_error_or_only_echoes_the_typed_revision_names_no_missing_object(line: str) -> None:
    assert missing_object_id(f"{line.format(id=ANY_OBJECT)}\n") is None


_ID_ECHOING_LINES = [
    "fatal: bad object {id}",
    "remote: fatal: bad object {id}",
    "fatal: trying to write ref 'refs/remotes/origin/main' with nonexistent object {id}",
    "fatal: update_ref failed for ref 'HEAD': cannot update ref 'refs/heads/main': "
    "trying to write ref 'refs/heads/main' with nonexistent object {id}",
    "fatal: git upload-pack: not our ref {id}",
    "fatal: remote error: upload-pack: not our ref {id}",
]


@pytest.mark.parametrize("line", _ID_ECHOING_LINES)
@pytest.mark.parametrize(
    ("typed", "names_the_object"),
    [
        (["git", "push", "-q", "origin", "main"], True),
        (["git", "show", ANY_OBJECT], False),
        (["git", "show", ANY_OBJECT.upper()], False),
        (["git", "push", "origin", f"{ANY_OBJECT}:refs/heads/main"], False),
        (["git", "fetch", "origin", ANY_OBJECT], False),
        (["git", "update-ref", "--stdin", f"update refs/heads/main {ANY_OBJECT}\n"], False),
        (None, False),
    ],
)
def test_a_line_that_may_echo_a_typed_id_names_a_missing_object_only_when_the_caller_typed_no_such_id(
    line: str, typed: list[str] | None, names_the_object: bool
) -> None:
    named = missing_object_id(line.format(id=ANY_OBJECT), typed)
    assert named == (ANY_OBJECT if names_the_object else None)


@pytest.mark.parametrize("line", ["fatal: not a tree object: {id}", "fatal: unable to read tree ({id})"])
@pytest.mark.parametrize(
    ("exit_code_of_the_blob_read", "names_the_object"), [(0, False), (1, True), (128, True), (None, True)]
)
def test_a_line_git_also_prints_for_an_existing_blob_names_a_missing_object_unless_one_read_finds_the_blob(
    line: str, exit_code_of_the_blob_read: int | None, names_the_object: bool
) -> None:
    reads: list[list[str]] = []

    def read(arguments: Sequence[str]) -> subprocess.CompletedProcess[str] | None:
        reads.append(list(arguments))
        if exit_code_of_the_blob_read is None:
            return None
        return subprocess.CompletedProcess(list(arguments), exit_code_of_the_blob_read, "", "")

    named = missing_object_id(line.format(id=ANY_OBJECT), read=read)
    assert named == (ANY_OBJECT if names_the_object else None)
    assert reads == [[*BLOB_READ, f"{ANY_OBJECT}^{{blob}}"]]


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
