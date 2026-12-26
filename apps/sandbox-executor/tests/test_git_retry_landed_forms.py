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


def _assert_landed_once(repo: Path, commit: RetriedGit, old_head: str, what: str) -> None:
    result = commit.run()
    skip_unless_denied(commit.outcomes[0], what)
    assert commit.outcomes[0].returncode != 0
    assert head_or_nothing(repo) not in ("", old_head)
    assert (result.returncode, len(commit.outcomes)) == (0, 1)


@pytest.mark.parametrize("with_reflog", [False, True], ids=["without reflog", "with reflog"])
@pytest.mark.parametrize("named_path", [False, True], ids=["staged", "named relative path"])
def test_commit_from_subdirectory_succeeds_after_one_run(
    tmp_path: Path, object_modes: ObjectModes, with_reflog: bool, named_path: bool
) -> None:
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n",), with_reflog=with_reflog)
    sub = repo / "sub"
    sub.mkdir()
    (sub / "item.txt").write_text("initial\n", encoding="utf-8")
    checked_git(repo, "add", "--", "sub/item.txt")
    checked_git(repo, "commit", "-q", "-m", "add sub item")
    old_head = head_or_nothing(repo)
    (sub / "item.txt").write_text("updated\n", encoding="utf-8")
    if not named_path:
        checked_git(repo, "add", "--", "sub/item.txt")
    object_modes.remember(loose_object(repo, "HEAD:sub/item.txt")).chmod(0o000)
    args = ["commit", "-m", "from sub", "--", "item.txt"] if named_path else ["commit", "-m", "from sub"]
    _assert_landed_once(repo, RetriedGit(sub, args), old_head, "the prior blob read by commit summary")


@pytest.mark.parametrize("with_reflog", [False, True], ids=["without reflog", "with reflog"])
def test_commit_with_index_version_4_succeeds_after_one_run(
    tmp_path: Path, object_modes: ObjectModes, with_reflog: bool
) -> None:
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n",), with_reflog=with_reflog)
    (repo / "dir").mkdir()
    (repo / "dir" / "alpha.txt").write_text("a1\n", encoding="utf-8")
    (repo / "dir" / "beta.txt").write_text("b1\n", encoding="utf-8")
    checked_git(repo, "add", "--", "dir/alpha.txt", "dir/beta.txt")
    checked_git(repo, "commit", "-q", "-m", "add dir files")
    checked_git(repo, "update-index", "--index-version", "4")
    old_head = head_or_nothing(repo)
    (repo / "dir" / "beta.txt").write_text("b2\n", encoding="utf-8")
    checked_git(repo, "add", "--", "dir/beta.txt")
    object_modes.remember(loose_object(repo, "HEAD:dir/beta.txt")).chmod(0o000)
    _assert_landed_once(repo, RetriedGit(repo, ["commit", "-m", "v4"]), old_head, "the prior blob in v4 index")


@pytest.mark.parametrize("with_reflog", [False, True], ids=["without reflog", "with reflog"])
def test_commit_with_split_index_succeeds_after_one_run(
    tmp_path: Path, object_modes: ObjectModes, with_reflog: bool
) -> None:
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n",), with_reflog=with_reflog)
    commit_file(repo, "b.txt", "b1\n", "add b")
    checked_git(repo, "update-index", "--split-index")
    old_head = head_or_nothing(repo)
    (repo / "a.txt").write_text("a2\n", encoding="utf-8")
    (repo / "c.txt").write_text("c1\n", encoding="utf-8")
    checked_git(repo, "add", "--", "a.txt", "c.txt")
    object_modes.remember(loose_object(repo, "HEAD:a.txt")).chmod(0o000)
    _assert_landed_once(repo, RetriedGit(repo, ["commit", "-m", "split"]), old_head, "the prior blob in split index")


@pytest.mark.parametrize("with_reflog", [False, True], ids=["without reflog", "with reflog"])
def test_commit_with_sparse_index_succeeds_after_one_run(
    tmp_path: Path, object_modes: ObjectModes, with_reflog: bool
) -> None:
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n",), with_reflog=with_reflog)
    for folder in ("kept", "collapsed"):
        (repo / folder).mkdir()
        (repo / folder / "file.txt").write_text(f"{folder}-1\n", encoding="utf-8")
    checked_git(repo, "add", "--", "kept/file.txt", "collapsed/file.txt")
    checked_git(repo, "commit", "-q", "-m", "add folders")
    checked_git(repo, "sparse-checkout", "init", "--cone", "--sparse-index")
    checked_git(repo, "sparse-checkout", "set", "kept")
    old_head = head_or_nothing(repo)
    (repo / "kept" / "file.txt").write_text("kept-2\n", encoding="utf-8")
    checked_git(repo, "add", "--", "kept/file.txt")
    object_modes.remember(loose_object(repo, "HEAD:kept/file.txt")).chmod(0o000)
    _assert_landed_once(repo, RetriedGit(repo, ["commit", "-m", "sparse"]), old_head, "the prior blob in sparse index")


@pytest.mark.parametrize("with_reflog", [False, True], ids=["without reflog", "with reflog"])
def test_commit_with_intent_to_add_entry_succeeds_after_one_run(
    tmp_path: Path, object_modes: ObjectModes, with_reflog: bool
) -> None:
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n",), with_reflog=with_reflog)
    old_head = head_or_nothing(repo)
    (repo / "a.txt").write_text("changed\n", encoding="utf-8")
    checked_git(repo, "add", "--", "a.txt")
    (repo / "untracked.txt").write_text("not staged yet\n", encoding="utf-8")
    checked_git(repo, "add", "-N", "--", "untracked.txt")
    object_modes.remember(loose_object(repo, "HEAD:a.txt")).chmod(0o000)
    _assert_landed_once(repo, RetriedGit(repo, ["commit", "-m", "with ita"]), old_head, "the prior blob with ita")


@pytest.mark.parametrize("with_reflog", [False, True], ids=["without reflog", "with reflog"])
@pytest.mark.parametrize("hook_name", ["prepare-commit-msg", "commit-msg"])
def test_commit_with_hook_editing_message_succeeds_after_one_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, object_modes: ObjectModes, with_reflog: bool, hook_name: str
) -> None:
    use_the_hooks_of_each_repository(monkeypatch, tmp_path / "config")
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n",), with_reflog=with_reflog)
    install_hook(hooks_directory(repo), hook_name, ['printf "hook edited message\\n" > "$1"'])
    old_head = head_or_nothing(repo)
    (repo / "a.txt").write_text("changed\n", encoding="utf-8")
    checked_git(repo, "add", "--", "a.txt")
    object_modes.remember(loose_object(repo, "HEAD:a.txt")).chmod(0o000)
    _assert_landed_once(repo, RetriedGit(repo, ["commit", "-m", "original"]), old_head, "the prior blob with msg hook")
    assert checked_git(repo, "log", "-1", "--format=%s") == "hook edited message"


@pytest.mark.parametrize("with_reflog", [False, True], ids=["without reflog", "with reflog"])
def test_commit_with_cleanup_strip_succeeds_after_one_run(
    tmp_path: Path, object_modes: ObjectModes, with_reflog: bool
) -> None:
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n",), with_reflog=with_reflog)
    checked_git(repo, "config", "commit.cleanup", "strip")
    old_head = head_or_nothing(repo)
    (repo / "a.txt").write_text("changed\n", encoding="utf-8")
    checked_git(repo, "add", "--", "a.txt")
    object_modes.remember(loose_object(repo, "HEAD:a.txt")).chmod(0o000)
    commit = RetriedGit(repo, ["commit", "-m", "subject\n# comment line\n"])
    _assert_landed_once(repo, commit, old_head, "the prior blob with cleanup=strip")
    assert checked_git(repo, "log", "-1", "--format=%B").strip() == "subject"


@pytest.mark.parametrize("with_reflog", [False, True], ids=["without reflog", "with reflog"])
@pytest.mark.parametrize("use_nul", [False, True], ids=["newline", "nul"])
def test_commit_with_pathspec_from_file_succeeds_after_one_run(
    tmp_path: Path, object_modes: ObjectModes, with_reflog: bool, use_nul: bool
) -> None:
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n",), with_reflog=with_reflog)
    commit_file(repo, "b.txt", "b1\n", "add b")
    old_head = head_or_nothing(repo)
    (repo / "a.txt").write_text("a2\n", encoding="utf-8")
    (repo / "b.txt").write_text("b2\n", encoding="utf-8")
    spec_file = tmp_path / "paths.spec"
    spec_file.write_bytes(b"a.txt\0" if use_nul else b"a.txt\n")
    object_modes.remember(loose_object(repo, "HEAD:a.txt")).chmod(0o000)
    args = ["commit", "-m", "from spec", f"--pathspec-from-file={spec_file}"]
    if use_nul:
        args.append("--pathspec-file-nul")
    _assert_landed_once(repo, RetriedGit(repo, args), old_head, "the prior blob with pathspec-from-file")


@pytest.mark.parametrize("with_reflog", [False, True], ids=["without reflog", "with reflog"])
def test_commit_with_wildcard_pathspec_succeeds_after_one_run(
    tmp_path: Path, object_modes: ObjectModes, with_reflog: bool
) -> None:
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n",), with_reflog=with_reflog)
    commit_file(repo, "other.md", "md1\n", "add md")
    old_head = head_or_nothing(repo)
    (repo / "a.txt").write_text("two\n", encoding="utf-8")
    (repo / "other.md").write_text("md2\n", encoding="utf-8")
    object_modes.remember(loose_object(repo, "HEAD:a.txt")).chmod(0o000)
    _assert_landed_once(repo, RetriedGit(repo, ["commit", "-m", "glob", "--", "*.txt"]), old_head, "the prior blob")


@pytest.mark.parametrize("with_reflog", [False, True], ids=["without reflog", "with reflog"])
def test_merge_keeping_ours_succeeds_after_one_run(tmp_path: Path, with_reflog: bool) -> None:
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n",), with_reflog=with_reflog)
    checked_git(repo, "checkout", "-q", "-b", "side")
    commit_file(repo, "a.txt", "side change\n", "side")
    checked_git(repo, "checkout", "-q", "main")
    checked_git(repo, "merge", "--no-commit", "-s", "ours", "side")
    old_head = head_or_nothing(repo)
    commit = RetriedGit(repo, ["commit", "-m", "merge ours"], first_read_is_denied=True, first_run_is_made=True)
    result = commit.run()
    assert head_or_nothing(repo) not in ("", old_head)
    assert (result.returncode, len(commit.outcomes)) == (0, 1)
    assert len(checked_git(repo, "rev-parse", "HEAD^@").split()) == 2


@pytest.mark.parametrize("with_reflog", [False, True], ids=["without reflog", "with reflog"])
def test_post_commit_hook_editing_tracked_file_succeeds_after_one_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, object_modes: ObjectModes, with_reflog: bool
) -> None:
    use_the_hooks_of_each_repository(monkeypatch, tmp_path / "config")
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n",), with_reflog=with_reflog)
    install_hook(hooks_directory(repo), "post-commit", ['printf "post-commit edit\\n" > a.txt'])
    old_head = head_or_nothing(repo)
    (repo / "a.txt").write_text("committed\n", encoding="utf-8")
    checked_git(repo, "add", "--", "a.txt")
    object_modes.remember(loose_object(repo, "HEAD:a.txt")).chmod(0o000)
    _assert_landed_once(repo, RetriedGit(repo, ["commit", "-m", "with post-commit"]), old_head, "the prior blob")
    assert (repo / "a.txt").read_text(encoding="utf-8") == "post-commit edit\n"


@pytest.mark.parametrize("with_reflog", [False, True], ids=["without reflog", "with reflog"])
def test_commit_all_with_absent_skip_worktree_entry_succeeds_after_one_run(
    tmp_path: Path, object_modes: ObjectModes, with_reflog: bool
) -> None:
    repo = repository_with_reflog_setting(tmp_path / "repo", ("one\n",), with_reflog=with_reflog)
    commit_file(repo, "skipped.txt", "kept in tree\n", "add skipped")
    checked_git(repo, "update-index", "--skip-worktree", "--", "skipped.txt")
    (repo / "skipped.txt").unlink()
    old_head = head_or_nothing(repo)
    (repo / "a.txt").write_text("two\n", encoding="utf-8")
    object_modes.remember(loose_object(repo, "HEAD:a.txt")).chmod(0o000)
    _assert_landed_once(repo, RetriedGit(repo, ["commit", "-a", "-m", "all with skip"]), old_head, "the prior blob")
