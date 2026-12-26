from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.git_retry_repos import (
    ObjectModes,
    RetriedGit,
    commit_file,
    head_or_nothing,
    hooks_directory,
    install_hook,
    loose_object,
    repository_with_reflog_setting,
    restored_object_modes,
    skip_for_root,
    skip_unless_denied,
    use_the_hooks_of_each_repository,
)
from tests.process_helpers import checked_git

pytestmark = skip_for_root


@pytest.fixture
def object_modes() -> Iterator[ObjectModes]:
    with restored_object_modes() as modes:
        yield modes


def _deny_blob_lines(repo: Path, object_modes: ObjectModes, revision: str) -> list[str]:
    path = object_modes.remember(loose_object(repo, revision))
    return [f"chmod 000 '{path}'"]


def _assert_kept_with_other_content_note(repo: Path, commit: RetriedGit, what: str) -> None:
    result = commit.run()
    skip_unless_denied(commit.outcomes[0], what)
    new_head = head_or_nothing(repo)
    assert len(commit.outcomes) == 1
    assert result.returncode == commit.outcomes[0].returncode != 0
    first_line = result.stderr.splitlines()[0]
    assert f"not run again: commit {new_head} may have landed with other content" in first_line


@pytest.mark.parametrize("with_reflog", [False, True], ids=["without reflog", "with reflog"])
def test_hook_committing_another_file_while_caller_change_stays_staged_keeps_first_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, object_modes: ObjectModes, with_reflog: bool
) -> None:
    use_the_hooks_of_each_repository(monkeypatch, tmp_path / "config")
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n",), with_reflog=with_reflog)
    commit_file(repo, "b.txt", "other\n", "add b")
    (repo / "a.txt").write_text("caller change\n", encoding="utf-8")
    checked_git(repo, "add", "--", "a.txt")
    denials = _deny_blob_lines(repo, object_modes, "HEAD:a.txt")
    install_hook(
        hooks_directory(repo),
        "pre-commit",
        [
            "printf 'hook change\\n' > b.txt",
            "git commit -q --no-verify -m 'caller msg' -- b.txt",
            *denials,
            "git show HEAD:a.txt >/dev/null",
        ],
    )
    _assert_kept_with_other_content_note(
        repo, RetriedGit(repo, ["commit", "-m", "caller msg"]), "the blob read after committing another file"
    )


@pytest.mark.parametrize("with_reflog", [False, True], ids=["without reflog", "with reflog"])
def test_hook_making_empty_commit_with_same_message_and_parent_keeps_first_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, object_modes: ObjectModes, with_reflog: bool
) -> None:
    use_the_hooks_of_each_repository(monkeypatch, tmp_path / "config")
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n",), with_reflog=with_reflog)
    (repo / "a.txt").write_text("caller change\n", encoding="utf-8")
    checked_git(repo, "add", "--", "a.txt")
    denials = _deny_blob_lines(repo, object_modes, "HEAD:a.txt")
    install_hook(
        hooks_directory(repo),
        "pre-commit",
        [
            'hook_idx="$(git rev-parse --git-dir)/hook-index"',
            'GIT_INDEX_FILE="$hook_idx" git read-tree HEAD',
            "GIT_INDEX_FILE=\"$hook_idx\" git commit -q --no-verify --allow-empty -m 'caller msg'",
            'rm -f "$hook_idx"',
            *denials,
            "git show HEAD:a.txt >/dev/null",
        ],
    )
    _assert_kept_with_other_content_note(
        repo, RetriedGit(repo, ["commit", "-m", "caller msg"]), "the blob read after making an empty commit"
    )


@pytest.mark.parametrize("with_reflog", [False, True], ids=["without reflog", "with reflog"])
def test_hook_committing_only_one_of_two_staged_files_keeps_first_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, object_modes: ObjectModes, with_reflog: bool
) -> None:
    use_the_hooks_of_each_repository(monkeypatch, tmp_path / "config")
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n",), with_reflog=with_reflog)
    commit_file(repo, "b.txt", "initial b\n", "add b")
    (repo / "a.txt").write_text("caller a\n", encoding="utf-8")
    (repo / "b.txt").write_text("caller b\n", encoding="utf-8")
    checked_git(repo, "add", "--", "a.txt", "b.txt")
    denials = _deny_blob_lines(repo, object_modes, "HEAD:b.txt")
    install_hook(
        hooks_directory(repo),
        "pre-commit",
        [
            "git commit -q --no-verify -m 'caller msg' -- a.txt",
            *denials,
            "git show HEAD:b.txt >/dev/null",
        ],
    )
    _assert_kept_with_other_content_note(
        repo, RetriedGit(repo, ["commit", "-m", "caller msg"]), "the blob read after committing one file"
    )


@pytest.mark.parametrize("with_reflog", [False, True], ids=["without reflog", "with reflog"])
def test_hook_committing_partial_content_of_a_single_file_keeps_first_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, object_modes: ObjectModes, with_reflog: bool
) -> None:
    use_the_hooks_of_each_repository(monkeypatch, tmp_path / "config")
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n",), with_reflog=with_reflog)
    (repo / "a.txt").write_text("line 1\nline 2\n", encoding="utf-8")
    checked_git(repo, "add", "--", "a.txt")
    denials = _deny_blob_lines(repo, object_modes, "HEAD:a.txt")
    install_hook(
        hooks_directory(repo),
        "pre-commit",
        [
            "printf 'line 1\\n' > a.txt",
            "git add -- a.txt",
            "git commit -q --no-verify -m 'caller msg'",
            "printf 'line 1\\nline 2\\n' > a.txt",
            *denials,
            "git show HEAD~1:a.txt >/dev/null",
        ],
    )
    _assert_kept_with_other_content_note(
        repo, RetriedGit(repo, ["commit", "-m", "caller msg"]), "the blob read after committing partial content"
    )


@pytest.mark.parametrize("with_reflog", [False, True], ids=["without reflog", "with reflog"])
def test_hook_replacing_caller_content_keeps_first_error_and_names_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, object_modes: ObjectModes, with_reflog: bool
) -> None:
    use_the_hooks_of_each_repository(monkeypatch, tmp_path / "config")
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n",), with_reflog=with_reflog)
    (repo / "a.txt").write_text("caller content\n", encoding="utf-8")
    checked_git(repo, "add", "--", "a.txt")
    denials = _deny_blob_lines(repo, object_modes, "HEAD:a.txt")
    install_hook(
        hooks_directory(repo),
        "pre-commit",
        [
            "printf 'replaced by hook\\n' > a.txt",
            "git add -- a.txt",
            "git commit -q --no-verify -m 'caller msg'",
            *denials,
            "git show HEAD~1:a.txt >/dev/null",
        ],
    )
    _assert_kept_with_other_content_note(
        repo, RetriedGit(repo, ["commit", "-m", "caller msg"]), "the blob read after replacing content"
    )


@pytest.mark.parametrize("with_reflog", [False, True], ids=["without reflog", "with reflog"])
def test_pre_commit_hook_reformatting_and_restaging_staged_file_keeps_first_error_and_names_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, object_modes: ObjectModes, with_reflog: bool
) -> None:
    use_the_hooks_of_each_repository(monkeypatch, tmp_path / "config")
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n",), with_reflog=with_reflog)
    (repo / "a.txt").write_text("formatted   \n", encoding="utf-8")
    checked_git(repo, "add", "--", "a.txt")
    denials = _deny_blob_lines(repo, object_modes, "HEAD:a.txt")
    install_hook(
        hooks_directory(repo),
        "pre-commit",
        [
            "printf 'formatted\\n' > a.txt",
            "git add -- a.txt",
            *denials,
        ],
    )
    _assert_kept_with_other_content_note(
        repo, RetriedGit(repo, ["commit", "-m", "reformatted"]), "the blob that the commit summary reads"
    )
    assert checked_git(repo, "show", "HEAD:a.txt") == "formatted"


@pytest.mark.parametrize("with_reflog", [False, True], ids=["without reflog", "with reflog"])
@pytest.mark.parametrize(
    "arguments",
    [
        ["commit", "-a", "-m", "caller msg"],
        ["commit", "-m", "caller msg", "--", "a.txt"],
    ],
    ids=["all tracked", "named path"],
)
def test_hook_committing_other_content_for_all_or_named_commit_keeps_first_error_and_names_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    object_modes: ObjectModes,
    with_reflog: bool,
    arguments: list[str],
) -> None:
    use_the_hooks_of_each_repository(monkeypatch, tmp_path / "config")
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n",), with_reflog=with_reflog)
    (repo / "a.txt").write_text("caller worktree\n", encoding="utf-8")
    denials = _deny_blob_lines(repo, object_modes, "HEAD:a.txt")
    install_hook(
        hooks_directory(repo),
        "pre-commit",
        [
            "printf 'other content\\n' > a.txt",
            "git add -- a.txt",
            "git commit -q --no-verify -m 'caller msg'",
            *denials,
            "git show HEAD~1:a.txt >/dev/null",
        ],
    )
    _assert_kept_with_other_content_note(
        repo, RetriedGit(repo, arguments), "the blob read after hook replaced worktree content"
    )


@pytest.mark.parametrize("with_reflog", [False, True], ids=["without reflog", "with reflog"])
@pytest.mark.parametrize(
    "arguments",
    [
        ["commit", "-m", "caller msg", "--", "a.txt", "new.txt"],
        ["commit", "--amend", "-m", "caller msg", "--", "new.txt"],
    ],
    ids=["other named path", "amend"],
)
def test_hook_unstaging_newly_staged_named_path_keeps_first_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    object_modes: ObjectModes,
    with_reflog: bool,
    arguments: list[str],
) -> None:
    use_the_hooks_of_each_repository(monkeypatch, tmp_path / "config")
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n",), with_reflog=with_reflog)
    (repo / "a.txt").write_text("caller a\n", encoding="utf-8")
    (repo / "new.txt").write_text("caller new\n", encoding="utf-8")
    checked_git(repo, "add", "--", "new.txt")
    denials = _deny_blob_lines(repo, object_modes, "HEAD:a.txt")
    install_hook(
        hooks_directory(repo),
        "pre-commit",
        [
            "git rm --cached -q -- new.txt",
            'GIT_INDEX_FILE="$(git rev-parse --git-dir)/index.lock" git rm --cached -q -- new.txt',
            *denials,
        ],
    )
    _assert_kept_with_other_content_note(repo, RetriedGit(repo, arguments), "the blob that the commit summary reads")
    assert checked_git(repo, "ls-tree", "-r", "--name-only", "HEAD") == "a.txt"
    assert checked_git(repo, "ls-files", "--cached") == "a.txt"
