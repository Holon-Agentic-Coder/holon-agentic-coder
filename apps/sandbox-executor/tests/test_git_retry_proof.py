from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from sandbox_executor.git_retry_proof import (
    HOOK_COULD_HAVE_RUN,
    NOT_ON_THE_RETRY_LIST,
    OUTPUT_NOT_REWRITTEN,
    READ_IN_ANOTHER_PLACE,
    STANDARD_INPUT_NOT_HELD,
    UNREADABLE_PROOF,
    RetryVerdict,
    decide_retry,
    record_before_first_run,
)
from sandbox_executor.git_retry_record import REPOSITORY_PLACES_READ
from sandbox_executor.git_retry_state import GitProbe, reads_standard_input, subprocess_probe

from tests.flow.helpers import _git
from tests.git_retry_repos import skip_for_root

ADD = ["git", "add", "a.txt"]
COMMIT = ["git", "commit", "-m", "x"]
DETACH = ["git", "checkout", "--detach", "HEAD"]
LATER_NANOSECONDS = 1_900_000_000_000_000_000
RUN_AGAIN = RetryVerdict(True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "one")
    return repo


def _verdict(
    command: list[str], repo: Path, first_run: Callable[[], object] = lambda: None, probe: GitProbe | None = None
) -> RetryVerdict:
    probe = probe or subprocess_probe(str(repo), None)
    before = record_before_first_run(command, probe, input_is_held=False)
    first_run()
    return decide_retry(command, before, probe)


def _install_executable(directory: Path, name: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text("#!/bin/sh\n", encoding="utf-8")
    (directory / name).chmod(0o755)


@pytest.mark.parametrize("command", [ADD, COMMIT, ["git", "fetch", "origin"], DETACH])
def test_an_eligible_writer_that_changed_nothing_is_run_again(command: list[str], repo: Path) -> None:
    assert _verdict(command, repo) == RUN_AGAIN


@pytest.mark.parametrize("second_content", ["second\n", "a longer second write\n"])
def test_a_second_write_to_an_already_modified_file_is_seen(second_content: str, repo: Path) -> None:
    modified = repo / "a.txt"
    modified.write_text("first!\n", encoding="utf-8")
    first_write = modified.stat()

    def write_again() -> None:
        modified.write_text(second_content, encoding="utf-8")
        modified_nanoseconds = (
            LATER_NANOSECONDS if modified.stat().st_size == first_write.st_size else first_write.st_mtime_ns
        )
        os.utime(modified, ns=(modified_nanoseconds, modified_nanoseconds))

    assert _verdict(DETACH, repo, write_again) == RetryVerdict(False, "the first run changed the work tree")


def test_a_deleted_file_and_a_new_untracked_file_are_seen(repo: Path) -> None:
    assert _verdict(DETACH, repo, (repo / "a.txt").unlink) == RetryVerdict(False, "the first run changed the work tree")
    assert _verdict(DETACH, repo, lambda: (repo / "new.txt").write_text("new\n", encoding="utf-8")) == RetryVerdict(
        False, "the first run changed the work tree"
    )


def test_an_ignored_file_is_not_part_of_the_work_tree_proof(repo: Path) -> None:
    (repo / ".git" / "info" / "exclude").write_text("ignored.txt\n", encoding="utf-8")
    assert _verdict(DETACH, repo, lambda: (repo / "ignored.txt").write_text("x\n", encoding="utf-8")) == RUN_AGAIN


def test_a_staged_path_is_seen_from_a_subdirectory(repo: Path) -> None:
    subdirectory = repo / "sub"
    subdirectory.mkdir()
    (subdirectory / "untracked.txt").write_text("staged later\n", encoding="utf-8")
    probe = subprocess_probe(str(subdirectory), None)
    staged = _verdict(DETACH, repo, lambda: _git(repo, "add", "sub/untracked.txt"), probe)
    assert staged == RetryVerdict(False, "the first run changed the index, the work tree")
    removed_outside_the_subdirectory = _verdict(
        DETACH, repo, lambda: _git(repo, "rm", "-q", "--cached", "a.txt"), probe
    )
    assert removed_outside_the_subdirectory == RetryVerdict(False, "the first run changed the index, the work tree")


@pytest.mark.parametrize("literal_pathspecs", [["--literal-pathspecs"], []])
def test_the_whole_tree_is_proven_from_a_subdirectory_also_with_literal_pathspecs(
    literal_pathspecs: list[str], repo: Path
) -> None:
    subdirectory = repo / "sub"
    subdirectory.mkdir()
    probe = subprocess_probe(str(subdirectory), None)
    command = ["git", *literal_pathspecs, *DETACH[1:]]
    untracked = _verdict(command, repo, lambda: (repo / "new.txt").write_text("new\n", encoding="utf-8"), probe)
    assert untracked == RetryVerdict(False, "the first run changed the work tree")
    assert _verdict(command, repo, lambda: _git(repo, "add", "new.txt"), probe) == RetryVerdict(
        False, "the first run changed the index, the work tree"
    )


INDEX_CHANGED = RetryVerdict(False, "the first run changed the index")


@pytest.mark.parametrize(
    ("rewrites_the_index", "expected"),
    [
        (["update-index", "--refresh"], RUN_AGAIN),
        (["update-index", "--chmod=+x", "a.txt"], INDEX_CHANGED),
        (["update-index", "--skip-worktree", "a.txt"], INDEX_CHANGED),
        (["update-index", "--index-version", "4"], INDEX_CHANGED),
        (["update-index", "--split-index"], INDEX_CHANGED),
    ],
)
def test_an_index_file_rewritten_with_the_same_entries_is_unchanged_and_any_other_rewrite_is_seen(
    rewrites_the_index: list[str], expected: RetryVerdict, repo: Path
) -> None:
    index = repo / ".git" / "index"

    def first_run() -> None:
        os.utime(repo / "a.txt", ns=(LATER_NANOSECONDS, LATER_NANOSECONDS))
        index_before = index.read_bytes()
        _git(repo, *rewrites_the_index)
        assert index.read_bytes() != index_before

    assert _verdict(ADD, repo, first_run) == expected


def test_a_moved_ref_and_a_moved_head_are_seen(repo: Path) -> None:
    assert _verdict(ADD, repo, lambda: _git(repo, "update-ref", "refs/heads/other", "HEAD")) == RetryVerdict(
        False, "the first run changed a ref"
    )
    assert _verdict(ADD, repo, lambda: _git(repo, "commit", "-q", "--allow-empty", "-m", "two")) == RetryVerdict(
        False, "the first run changed HEAD, a ref"
    )


def _packed_ref_moved(repo: Path) -> None:
    _git(repo, "update-ref", "refs/heads/other", "HEAD")
    _git(repo, "pack-refs", "--all")


@pytest.mark.parametrize(
    ("linked", "first_run", "changed"),
    [
        ("refs", ["update-ref", "refs/heads/other", "HEAD"], "a ref"),
        ("packed-refs", _packed_ref_moved, "a ref"),
        ("config", ["config", "user.name", "another"], "the configuration"),
    ],
    ids=["refs directory", "packed refs", "configuration"],
)
def test_a_change_behind_a_link_in_the_git_directory_is_seen(
    linked: str, first_run: list[str] | Callable[[Path], object], changed: str, repo: Path, tmp_path: Path
) -> None:
    _git(repo, "pack-refs", "--all")
    behind_the_link = tmp_path / f"linked-{linked}"
    (repo / ".git" / linked).rename(behind_the_link)
    (repo / ".git" / linked).symlink_to(behind_the_link)
    changing = (lambda: _git(repo, *first_run)) if isinstance(first_run, list) else (lambda: first_run(repo))
    assert _verdict(ADD, repo) == RUN_AGAIN
    assert _verdict(ADD, repo, changing) == RetryVerdict(False, f"the first run changed {changed}")
    assert (repo / ".git" / linked).is_symlink()


def test_a_link_in_the_ref_storage_that_leads_back_to_itself_still_gives_a_record(repo: Path) -> None:
    (repo / ".git" / "refs" / "back").symlink_to(repo / ".git" / "refs")
    (repo / ".git" / "refs" / "nowhere").symlink_to(repo / ".git" / "refs" / "nowhere")
    assert _verdict(ADD, repo) == RUN_AGAIN
    assert _verdict(ADD, repo, lambda: _git(repo, "update-ref", "refs/heads/other", "HEAD")) == RetryVerdict(
        False, "the first run changed a ref"
    )


def test_a_git_that_echoes_the_ref_format_option_it_does_not_know_gives_a_readable_record(repo: Path) -> None:
    real_read = subprocess_probe(str(repo), None).read
    ref_format_line = REPOSITORY_PLACES_READ.index("--show-ref-format") - 1

    def read_by_a_git_before_2_44(command: list[str]) -> subprocess.CompletedProcess[str] | None:
        answer = real_read(command)
        if answer is None or tuple(command[1:]) != REPOSITORY_PLACES_READ:
            return answer
        lines = answer.stdout.split("\n")
        lines[ref_format_line] = "--show-ref-format"
        return subprocess.CompletedProcess(command, answer.returncode, "\n".join(lines), answer.stderr)

    probe = GitProbe(read_by_a_git_before_2_44, str(repo))
    assert _verdict(ADD, repo, probe=probe) == RUN_AGAIN
    assert _verdict(ADD, repo, lambda: _git(repo, "update-ref", "refs/heads/other", "HEAD"), probe) == RetryVerdict(
        False, "the first run changed a ref"
    )


def test_a_commit_that_landed_is_done_and_so_is_an_amended_one(repo: Path) -> None:
    landed = _verdict(
        ["git", "commit", "--allow-empty", "-m", "two"],
        repo,
        lambda: _git(repo, "commit", "-q", "--allow-empty", "-m", "two"),
    )
    assert landed == RetryVerdict(False, commit_landed=True)
    amended = _verdict(
        ["git", "commit", "--allow-empty", "--amend", "-m", "three"],
        repo,
        lambda: _git(repo, "commit", "-q", "--allow-empty", "--amend", "-m", "three"),
    )
    assert amended == RetryVerdict(False, commit_landed=True)
    moved_back = _verdict(COMMIT, repo, lambda: _git(repo, "reset", "-q", "--soft", "HEAD~1"))
    assert moved_back == RetryVerdict(False, "the first run changed HEAD, a ref")


def test_a_commit_whose_input_is_not_held_is_done_when_it_landed_and_keeps_its_refusal_when_it_did_not(
    repo: Path,
) -> None:
    from_input = ["git", "commit", "--allow-empty", "-F", "-"]
    assert _verdict(from_input, repo) == RetryVerdict(False, STANDARD_INPUT_NOT_HELD)
    landed = _verdict(from_input, repo, lambda: _git(repo, "commit", "-q", "--allow-empty", "-m", "two"))
    assert landed == RetryVerdict(False, commit_landed=True)
    switched = _verdict(from_input, repo, lambda: _git(repo, "checkout", "-q", "-b", "other"))
    assert switched == RetryVerdict(False, STANDARD_INPUT_NOT_HELD)


@pytest.fixture
def default_hooks_directory(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # why: the hermetic global configuration sets core.hooksPath; the default directory is only used without it
    plain_configuration = tmp_path / "gitconfig-without-hooks-path"
    plain_configuration.write_text("[user]\n\tname = Holon Test\n\temail = test@holon.invalid\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(plain_configuration))
    return repo / ".git" / "hooks"


def test_an_executable_hook_in_the_default_hooks_directory_prevents_a_rerun(
    repo: Path, default_hooks_directory: Path
) -> None:
    _install_executable(default_hooks_directory, "pre-commit.sample")
    (default_hooks_directory / "post-index-change").write_text("#!/bin/sh\n", encoding="utf-8")
    (default_hooks_directory / "post-index-change").chmod(0o644)
    assert _verdict(ADD, repo) == RUN_AGAIN
    _install_executable(default_hooks_directory, "post-index-change")
    assert _verdict(ADD, repo) == RetryVerdict(False, HOOK_COULD_HAVE_RUN)


def test_an_executable_hook_in_the_configured_hooks_path_prevents_a_rerun(repo: Path, tmp_path: Path) -> None:
    _install_executable(tmp_path / "configured-hooks", "post-index-change")
    assert _verdict(ADD, repo) == RUN_AGAIN
    _git(repo, "config", "core.hooksPath", str(tmp_path / "configured-hooks"))
    assert _verdict(ADD, repo) == RetryVerdict(False, HOOK_COULD_HAVE_RUN)


def test_an_executable_hook_in_a_hooks_path_given_on_the_command_prevents_a_rerun(repo: Path, tmp_path: Path) -> None:
    _install_executable(tmp_path / "command-hooks", "post-commit")
    hooks_path_option = ["-c", f"core.hooksPath={tmp_path / 'command-hooks'}"]
    assert _verdict(["git", *hooks_path_option, "commit", "-m", "x"], repo) == RetryVerdict(False, HOOK_COULD_HAVE_RUN)
    assert _verdict(COMMIT, repo) == RUN_AGAIN


def test_a_hooks_path_that_is_not_a_directory_holds_no_hook(repo: Path) -> None:
    assert _verdict(["git", "-c", "core.hooksPath=/dev/null", "commit", "-m", "x"], repo) == RUN_AGAIN


@pytest.fixture
def probe_outside_the_work_tree(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GitProbe:
    outside = tmp_path / "outside"
    outside.mkdir()
    _git(repo, "config", "core.hooksPath", "relative-hooks")
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))
    return subprocess_probe(str(outside), None)


@pytest.mark.parametrize(
    ("command", "hooks_under", "hook"),
    [
        (COMMIT, "repo", "pre-commit"),
        (ADD, "repo", "post-index-change"),
        (["git", "fetch", "origin"], "outside", "reference-transaction"),
    ],
)
def test_a_relative_hooks_path_is_searched_where_git_runs_the_command_from_outside_the_work_tree(
    command: list[str], hooks_under: str, hook: str, tmp_path: Path, probe_outside_the_work_tree: GitProbe
) -> None:
    repo = tmp_path / "repo"
    assert _verdict(command, repo, probe=probe_outside_the_work_tree) == RUN_AGAIN
    _install_executable(tmp_path / hooks_under / "relative-hooks", hook)
    assert _verdict(command, repo, probe=probe_outside_the_work_tree) == RetryVerdict(False, HOOK_COULD_HAVE_RUN)


def test_a_relative_hooks_path_is_searched_only_under_the_work_tree_top_from_a_subdirectory(repo: Path) -> None:
    subdirectory = repo / "sub"
    subdirectory.mkdir()
    _git(repo, "config", "core.hooksPath", "../relative-hooks")
    probe = subprocess_probe(str(subdirectory), None)
    _install_executable(repo / "relative-hooks", "pre-commit")
    assert _verdict(COMMIT, repo, probe=probe) == RUN_AGAIN
    _install_executable(repo.parent / "relative-hooks", "pre-commit")
    assert _verdict(COMMIT, repo, probe=probe) == RetryVerdict(False, HOOK_COULD_HAVE_RUN)


@pytest.mark.parametrize(
    ("hook", "arguments", "expected"),
    [
        ("pre-commit", ["--no-verify", "-m", "x"], RUN_AGAIN),
        ("commit-msg", ["-n", "-m", "x"], RUN_AGAIN),
        ("pre-commit", ["-m", "x"], RetryVerdict(False, HOOK_COULD_HAVE_RUN)),
        ("pre-commit", ["-m", "-n"], RetryVerdict(False, HOOK_COULD_HAVE_RUN)),
        ("pre-commit", ["-m", "x", "--", "-n"], RetryVerdict(False, HOOK_COULD_HAVE_RUN)),
        ("pre-commit", ["-m", "x", "--", "--no-verify"], RetryVerdict(False, HOOK_COULD_HAVE_RUN)),
        ("pre-commit", ["-am", "-n"], RetryVerdict(False, HOOK_COULD_HAVE_RUN)),
        ("pre-commit", ["-n", "-m", "--", "--verify"], RetryVerdict(False, HOOK_COULD_HAVE_RUN)),
        ("pre-commit", ["-n", "-am", "x"], RUN_AGAIN),
        ("pre-commit", ["--no-verify", "--verify", "-m", "x"], RetryVerdict(False, HOOK_COULD_HAVE_RUN)),
        ("pre-commit", ["--no-verify", "--veri", "-m", "x"], RetryVerdict(False, HOOK_COULD_HAVE_RUN)),
        ("pre-commit", ["--no-verify", "--no-no-verify", "-m", "x"], RetryVerdict(False, HOOK_COULD_HAVE_RUN)),
        ("pre-commit", ["-n", "--no-no-ver", "-m", "x"], RetryVerdict(False, HOOK_COULD_HAVE_RUN)),
        ("pre-commit", ["--no-no-verify", "-n", "-m", "x"], RUN_AGAIN),
        ("post-commit", ["--no-verify", "-m", "x"], RetryVerdict(False, HOOK_COULD_HAVE_RUN)),
        ("post-rewrite", ["-m", "x"], RUN_AGAIN),
        ("post-rewrite", ["-m", "--amend"], RUN_AGAIN),
        ("post-rewrite", ["--amend", "-m", "x"], RetryVerdict(False, HOOK_COULD_HAVE_RUN)),
        ("post-rewrite", ["--am", "-m", "x"], RetryVerdict(False, HOOK_COULD_HAVE_RUN)),
        ("pre-push", ["-m", "x"], RUN_AGAIN),
    ],
)
def test_a_commit_only_skips_the_hooks_that_no_verify_skips(
    hook: str, arguments: list[str], expected: RetryVerdict, repo: Path, tmp_path: Path
) -> None:
    _install_executable(tmp_path / "configured-hooks", hook)
    _git(repo, "config", "core.hooksPath", str(tmp_path / "configured-hooks"))
    assert _verdict(["git", "commit", *arguments], repo) == expected


@pytest.mark.parametrize(
    "arguments",
    [
        ["cat-file", "--batch"],
        ["cat-file", "--batch-check"],
        ["cat-file", "--batch-check=%(objectname)"],
        ["cat-file", "--batch-command"],
        ["rev-list", "--stdin"],
        ["commit", "-F", "-"],
        ["commit", "-F-"],
        ["commit", "--file=-"],
        ["commit", "--file", "-"],
        ["add", "--pathspec-from-file=-"],
        ["add", "--pathspec-from-file", "-"],
        ["commit", "-aF", "-"],
        ["commit", "-aF-"],
        ["commit", "-qF-"],
        ["add", "-p"],
        ["add", "--patch"],
        ["add", "-i"],
        ["add", "--interactive"],
        ["add", "-vp", "a.txt"],
        ["commit", "-p"],
        ["commit", "--patch"],
        ["commit", "--interactive"],
        ["commit", "-ap", "-m", "x"],
        ["commit", "-m", "--", "-p"],
    ],
)
def test_arguments_that_read_standard_input_are_not_run_again_without_held_input(arguments: list[str]) -> None:
    command = ["git", *arguments]
    assert reads_standard_input(arguments[0], arguments[1:])
    not_held = record_before_first_run(command, None, input_is_held=False)
    assert decide_retry(command, not_held, None) == RetryVerdict(False, STANDARD_INPUT_NOT_HELD)
    assert record_before_first_run(command, None, input_is_held=True).refusal != STANDARD_INPUT_NOT_HELD


@pytest.mark.parametrize(
    "arguments",
    [
        ["checkout", "-"],
        ["commit", "-F", "message.txt"],
        ["commit", "-aF", "message.txt"],
        ["diff", "--", "--stdin"],
        ["log", "-1"],
        ["diff-tree", "-p", "HEAD"],
        ["log", "-p", "-1"],
        ["commit", "-i", "a.txt", "-m", "x"],
        ["commit", "-mp"],
        ["commit", "-m", "- fix parser"],
        ["commit", "-m", "-p"],
        ["commit", "--author", "-p"],
        ["commit", "-am", "- fix parser"],
        ["add", "--", "-p"],
    ],
)
def test_arguments_that_do_not_read_standard_input(arguments: list[str]) -> None:
    assert not reads_standard_input(arguments[0], arguments[1:])


def test_a_reader_with_held_standard_input_is_run_again() -> None:
    command = ["git", "cat-file", "--batch-check"]
    assert decide_retry(command, record_before_first_run(command, None, input_is_held=True), None) == RUN_AGAIN


@pytest.mark.parametrize(
    "arguments",
    [
        ["archive", "--format=tar", "-o", "base.tar", "HEAD"],
        ["archive", "--output=base.tar", "HEAD"],
        ["archive", "--output", "base.tar", "HEAD"],
        ["archive", "-obase.tar", "HEAD"],
        ["diff", "--output=changes.diff", "HEAD"],
        ["diff-tree", "--output", "changes.diff", "-p", "HEAD"],
        ["log", "--output=history.txt", "-1"],
        ["show", "--output=shown.txt", "HEAD"],
        ["ls-files", "-o"],
        ["diff", "HEAD", "--", "--output=a", "--output=b"],
    ],
)
def test_a_reader_that_rewrites_at_most_one_told_file_is_run_again_without_a_proof(arguments: list[str]) -> None:
    command = ["git", *arguments]
    assert decide_retry(command, record_before_first_run(command, None, input_is_held=False), None) == RUN_AGAIN


@pytest.mark.parametrize(
    "arguments",
    [
        ["diff", "--output=first.diff", "--output=second.diff"],
        ["archive", "-o", "first.tar", "--output=second.tar", "HEAD"],
        ["ls-files", "--output=listing.txt"],
        ["status", "--output", "status.txt"],
        ["log", "--output-directory=patches"],
    ],
)
def test_a_reader_with_any_other_output_option_is_not_a_read(arguments: list[str]) -> None:
    command = ["git", *arguments]
    expected = RetryVerdict(False, OUTPUT_NOT_REWRITTEN.format(subcommand=arguments[0]))
    assert decide_retry(command, record_before_first_run(command, None, input_is_held=False), None) == expected


@pytest.mark.parametrize(
    ("command", "subcommand"),
    [
        (["git", "merge", "main"], "merge"),
        (["git", "checkout", "main"], "checkout"),
        (["git", "push", "origin"], "push"),
        (["git", "--unknown-option", "status"], "command"),
        (["status"], "command"),
    ],
)
def test_a_writer_outside_the_eligible_set_is_not_run_again(command: list[str], subcommand: str, repo: Path) -> None:
    assert _verdict(command, repo) == RetryVerdict(False, NOT_ON_THE_RETRY_LIST.format(subcommand=subcommand))


@skip_for_root
@pytest.mark.parametrize("unreadable_file", [None, "refs/heads/other", "index"], ids=["the one read", "ref", "index"])
@pytest.mark.parametrize("readable_reads_before_the_failure", [0, 1])
def test_an_unreadable_part_prevents_a_rerun(
    unreadable_file: str | None, readable_reads_before_the_failure: int, repo: Path
) -> None:
    _git(repo, "update-ref", "refs/heads/other", "HEAD")
    real_read = subprocess_probe(str(repo), None).read
    record_reads: list[list[str]] = []

    def read(command: list[str]) -> subprocess.CompletedProcess[str] | None:
        record_reads.append(command)
        if len(record_reads) <= readable_reads_before_the_failure:
            return real_read(command)
        if unreadable_file is None:
            return subprocess.CompletedProcess(command, 128, "", "fatal: unreadable")
        (repo / ".git" / unreadable_file).chmod(0o000)
        return real_read(command)

    try:
        verdict = _verdict(ADD, repo, probe=GitProbe(read, str(repo)))
    finally:
        for name in filter(None, [unreadable_file]):
            (repo / ".git" / name).chmod(0o644)
    assert verdict == RetryVerdict(False, UNREADABLE_PROOF)
    assert [tuple(command[1:]) for command in record_reads] == [REPOSITORY_PLACES_READ] * (
        readable_reads_before_the_failure + 1
    )


def test_a_record_whose_head_file_disagrees_with_the_answer_of_git_is_unreadable(repo: Path, tmp_path: Path) -> None:
    on_another_filesystem = tmp_path / "another-filesystem"
    shutil.copytree(repo, on_another_filesystem)
    _git(on_another_filesystem, "commit", "-q", "--allow-empty", "-m", "two")
    real_read = subprocess_probe(str(repo), None).read

    def read(command: list[str]) -> subprocess.CompletedProcess[str] | None:
        answer = real_read(command)
        assert answer is not None
        places_elsewhere = answer.stdout.replace(str(repo), str(on_another_filesystem))
        return subprocess.CompletedProcess(command, answer.returncode, places_elsewhere, "")

    assert _verdict(ADD, repo, probe=GitProbe(read, str(repo))) == RetryVerdict(False, UNREADABLE_PROOF)


@pytest.mark.parametrize(
    ("variable", "place"),
    [
        ("GIT_DIR", ".git"),
        ("GIT_WORK_TREE", ""),
        ("GIT_INDEX_FILE", ".git/index"),
        ("GIT_OBJECT_DIRECTORY", ".git/objects"),
    ],
)
def test_a_proof_read_under_a_redirecting_variable_only_after_the_failure_prevents_a_rerun(
    variable: str, place: str, repo: Path, tmp_path: Path
) -> None:
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(repo), str(other)], check=True)
    read = subprocess_probe(str(repo), None).read
    probe = GitProbe(read, str(repo), lambda command: read(["env", f"{variable}={other / place}", *command]))
    assert _verdict(ADD, repo, probe=probe) == RetryVerdict(False, READ_IN_ANOTHER_PLACE)


def test_a_writer_without_a_probe_is_not_run_again_and_one_in_a_bare_repository_is(tmp_path: Path) -> None:
    bare = tmp_path / "bare.git"
    _git(tmp_path, "init", "-q", "--bare", str(bare))
    assert _verdict(["git", "fetch", "origin"], bare) == RUN_AGAIN
    without_probe = record_before_first_run(ADD, None, input_is_held=False)
    assert decide_retry(ADD, without_probe, None) == RetryVerdict(False, UNREADABLE_PROOF)
