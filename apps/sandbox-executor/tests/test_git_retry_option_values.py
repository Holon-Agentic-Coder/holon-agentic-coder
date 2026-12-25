from __future__ import annotations

from pathlib import Path

import pytest
from sandbox_executor.git_hook_reach import hooks_in_reach
from sandbox_executor.git_retry_proof import (
    HOOK_COULD_HAVE_RUN,
    STANDARD_INPUT_NOT_HELD,
    RetryVerdict,
    decide_retry,
    record_before_first_run,
)
from sandbox_executor.git_retry_state import (
    positional_arguments,
    reads_standard_input,
    resolve_long_option,
    split_global_options,
    subprocess_probe,
)

from tests.git_retry_repos import (
    RetriedGit,
    hooks_directory,
    install_hook,
    plain_repository,
    use_the_hooks_of_each_repository,
)
from tests.process_helpers import checked_git


@pytest.mark.parametrize(
    ("subcommand", "prefix", "expected"),
    [
        ("commit", "--mess", "--message"),
        ("commit", "--fil", "--file"),
        ("commit", "--au", "--author"),
        ("commit", "--am", "--amend"),
        ("commit", "--veri", "--verify"),
        ("commit", "--no-no-ver", "--no-no-verify"),
        ("commit", "--pathspec-fr", "--pathspec-from-file"),
        ("commit", "--patc", "--patch"),
        ("commit", "--pat", "--pat"),
        ("commit", "--inter", "--interactive"),
        ("add", "--pathspec-fr", "--pathspec-from-file"),
        ("add", "--patc", "--patch"),
        ("add", "--inter", "--interactive"),
        ("commit", "--no-v", "--no-v"),
    ],
)
def test_unambiguous_long_option_abbreviations_resolve_and_ambiguous_ones_stay_raw(
    subcommand: str, prefix: str, expected: str
) -> None:
    assert resolve_long_option(subcommand, prefix) == expected


@pytest.mark.parametrize(
    ("arguments", "hook", "in_reach"),
    [
        (["--mess", "--no-verify"], "pre-commit", True),
        (["--mess", "-n"], "pre-commit", True),
        (["--mess=--no-verify"], "pre-commit", True),
        (["-am", "--no-verify"], "pre-commit", True),
        (["--au", "--no-verify", "-m", "x"], "pre-commit", True),
        (["--mess=--amend"], "post-rewrite", False),
        (["--mess", "--amend"], "post-rewrite", False),
        (["--mess", "--am"], "post-rewrite", False),
        (["--no-verify", "--mess", "--verify"], "pre-commit", False),
        (["-n", "--mess=--verify"], "pre-commit", False),
        (["--am", "-m", "x"], "post-rewrite", True),
        (["-m", "x", "--", "--no-verify"], "pre-commit", True),
        (["-m", "x", "--", "--amend"], "post-rewrite", False),
    ],
)
def test_option_values_never_alter_commit_hook_reach(arguments: list[str], hook: str, in_reach: bool) -> None:
    split = split_global_options(["git", "commit", *arguments])
    assert split is not None
    assert (hook in hooks_in_reach(split)) is in_reach


@pytest.mark.parametrize(
    ("subcommand", "arguments", "expected"),
    [
        ("commit", ["--fil", "-"], True),
        ("commit", ["--fil=-"], True),
        ("commit", ["--pathspec-fr", "-"], True),
        ("commit", ["--pathspec-fr=-"], True),
        ("commit", ["--patc", "-m", "x"], True),
        ("commit", ["--inter", "-m", "x"], True),
        ("commit", ["-aF-"], True),
        ("add", ["--pathspec-fr", "-"], True),
        ("add", ["--pathspec-fr=-"], True),
        ("add", ["--patc", "a.txt"], True),
        ("add", ["--inter"], True),
        ("commit", ["--mess", "-p"], False),
        ("commit", ["--mess=--patch"], False),
        ("commit", ["--mess=--fil=-"], False),
        ("commit", ["--mess", "--fil", "-"], False),
        ("commit", ["-mF-"], False),
        ("commit", ["--mess", "x", "--", "-p"], False),
        ("add", ["--", "--pat"], False),
    ],
)
def test_standard_input_detection_respects_abbreviations_and_option_values(
    subcommand: str, arguments: list[str], expected: bool
) -> None:
    assert reads_standard_input(subcommand, arguments) is expected


@pytest.mark.parametrize(
    ("subcommand", "arguments", "expected"),
    [
        ("commit", ["--mess", "--no-verify", "a.txt"], ["a.txt"]),
        ("commit", ["--mess=--amend", "--", "-n", "a.txt"], ["-n", "a.txt"]),
        ("commit", ["-am", "msg", "a.txt"], ["a.txt"]),
        ("add", ["--pathspec-fr", "paths.txt"], []),
        ("add", ["--chmod=+x", "a.txt"], ["a.txt"]),
        ("add", ["--", "--all", "a.txt"], ["--all", "a.txt"]),
    ],
)
def test_positional_arguments_skip_options_and_their_values(
    subcommand: str, arguments: list[str], expected: list[str]
) -> None:
    assert positional_arguments(subcommand, arguments) == expected


def test_real_git_commit_with_abbreviated_message_option_keeps_pre_commit_in_reach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_the_hooks_of_each_repository(monkeypatch, tmp_path / "config")
    repo = plain_repository(tmp_path / "repo")
    hook_runs = tmp_path / "hook-runs.txt"
    install_hook(hooks_directory(repo), "pre-commit", [f"echo ran >> '{hook_runs}'"])
    (repo / "a.txt").write_text("changed\n", encoding="utf-8")
    checked_git(repo, "add", "--", "a.txt")
    command = ["git", "commit", "--mess", "--no-verify"]
    probe = subprocess_probe(str(repo), None)
    before = record_before_first_run(command, probe, input_is_held=False)
    assert decide_retry(command, before, probe) == RetryVerdict(False, HOOK_COULD_HAVE_RUN)
    checked_git(repo, "commit", "--mess", "--no-verify")
    assert checked_git(repo, "log", "-1", "--format=%s") == "--no-verify"
    assert hook_runs.read_text(encoding="utf-8").splitlines() == ["ran"]


def test_real_git_commit_with_abbreviated_file_dash_is_not_retried_without_held_input(tmp_path: Path) -> None:
    repo = plain_repository(tmp_path / "repo")
    (repo / "a.txt").write_text("changed\n", encoding="utf-8")
    checked_git(repo, "add", "--", "a.txt")
    commit = RetriedGit(repo, ["commit", "--fil", "-"], first_read_is_denied=True, stdin="from stdin\n")
    result = commit.run(input_is_held=False)
    assert len(commit.outcomes) == 1
    assert result.returncode == 128
    assert STANDARD_INPUT_NOT_HELD in result.stderr.splitlines()[0]
