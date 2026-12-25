from __future__ import annotations

from pathlib import Path

import pytest

from tests.git_retry_repos import (
    RetriedGit,
    bare_repository,
    clone_with_a_newer_origin,
    commit_file,
    hooks_directory,
    install_hook,
    object_id,
    plain_repository,
    recorded_waits,
    use_the_hooks_of_each_repository,
)
from tests.process_helpers import checked_git

HOOK_STOP = "not run again: a hook could have run and changed something outside the repository"
PROGRAM_STOP = "not run again: a configured program could have run"
FETCH_INTO_A_BRANCH = ("fetch", "-q", "origin", "+refs/heads/main:refs/heads/fetched")

_COMMANDS = {
    "add": ("add", "--", "a.txt"),
    "commit": ("commit", "-q", "-m", "x"),
    "commit --amend": ("commit", "-q", "--amend", "-m", "x"),
    "commit --no-verify": ("commit", "-q", "--no-verify", "-m", "x"),
    "fetch": ("fetch", "-q", "origin"),
    "checkout --detach": ("checkout", "-q", "--detach"),
}
_WRITERS_WITHOUT_A_WORK_TREE_LISTING = ("add", "commit", "fetch")

_DOCUMENTED_HOOKS = [
    "applypatch-msg",
    "pre-applypatch",
    "post-applypatch",
    "pre-commit",
    "pre-merge-commit",
    "prepare-commit-msg",
    "commit-msg",
    "post-commit",
    "pre-rebase",
    "post-checkout",
    "post-merge",
    "pre-push",
    "pre-receive",
    "update",
    "proc-receive",
    "post-receive",
    "post-update",
    "reference-transaction",
    "push-to-checkout",
    "pre-auto-gc",
    "post-rewrite",
    "sendemail-validate",
    "fsmonitor-watchman",
    "p4-changelist",
    "p4-prepare-changelist",
    "p4-post-changelist",
    "p4-pre-submit",
    "post-index-change",
]
_COMMIT_REACH = {"prepare-commit-msg", "post-commit", "reference-transaction", "post-index-change", "pre-auto-gc"}
_REACH = {
    "add": {"post-index-change"},
    "commit": {*_COMMIT_REACH, "pre-commit", "commit-msg"},
    "commit --amend": {*_COMMIT_REACH, "pre-commit", "commit-msg", "post-rewrite"},
    "commit --no-verify": _COMMIT_REACH,
    "fetch": {"reference-transaction", "pre-auto-gc"},
    "checkout --detach": {"post-checkout", "reference-transaction", "post-index-change"},
}

_HOOKS_OUT_OF_REACH = [
    ("pre-push", "add"),
    ("pre-push", "commit"),
    ("pre-push", "fetch"),
    ("pre-push", "checkout --detach"),
    ("post-rewrite", "commit"),
    ("pre-commit", "commit --no-verify"),
    ("commit-msg", "commit --no-verify"),
    ("post-checkout", "add"),
    ("post-index-change", "fetch"),
    ("pre-commit", "checkout --detach"),
]
_HOOKS_IN_REACH = [
    ("pre-commit", "commit"),
    ("post-index-change", "add"),
    ("reference-transaction", "fetch"),
    ("reference-transaction", "commit"),
    ("post-rewrite", "commit --amend"),
    ("prepare-commit-msg", "commit --no-verify"),
    ("post-checkout", "checkout --detach"),
    ("pre-auto-gc", "fetch"),
    ("a-name-git-does-not-document", "add"),
    ("a-name-git-does-not-document", "commit"),
    ("a-name-git-does-not-document", "fetch"),
    ("a-name-git-does-not-document", "checkout --detach"),
]
_PROGRAMS = {
    "clean filter": ("filter.kept.clean", "cat"),
    "process filter": ("filter.kept.process", "cat"),
    "fsmonitor script": ("core.fsmonitor", "{directory}/answers-nothing"),
}


@pytest.fixture(autouse=True)
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    return recorded_waits(monkeypatch)


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    use_the_hooks_of_each_repository(monkeypatch, tmp_path / "config")
    work = clone_with_a_newer_origin(tmp_path)
    (work / "a.txt").write_text("staged\n", encoding="utf-8")
    checked_git(work, "add", "--", "a.txt")
    (work / "a.txt").write_text("not staged\n", encoding="utf-8")
    return work


def _unchanged_first_run(repo: Path, command: str) -> RetriedGit:
    return RetriedGit(repo, _COMMANDS[command], denied_object=object_id(repo))


def _run_twice_with_success(retried: RetriedGit) -> None:
    result = retried.run()
    assert (result.returncode, len(retried.outcomes)) == (0, 2), result.stderr


def _run_once_keeping_the_first_error(retried: RetriedGit, stop: str) -> None:
    result = retried.run()
    assert len(retried.outcomes) == 1
    assert result.returncode == retried.outcomes[0].returncode == 128
    assert result.stderr.splitlines()[0].endswith(stop)


@pytest.mark.parametrize(("hook", "command"), _HOOKS_OUT_OF_REACH)
def test_an_executable_hook_the_command_cannot_run_does_not_stop_the_retry(work: Path, hook: str, command: str) -> None:
    install_hook(hooks_directory(work), hook)
    _run_twice_with_success(_unchanged_first_run(work, command))


@pytest.mark.parametrize(("hook", "command"), _HOOKS_IN_REACH)
def test_an_executable_hook_the_command_can_run_keeps_the_first_error(work: Path, hook: str, command: str) -> None:
    install_hook(hooks_directory(work), hook)
    _run_once_keeping_the_first_error(_unchanged_first_run(work, command), HOOK_STOP)


@pytest.mark.parametrize(
    ("hook", "command"),
    [
        ("post-index-change", "add"),
        ("pre-commit", "commit"),
        ("reference-transaction", "fetch"),
        ("post-checkout", "checkout --detach"),
    ],
)
def test_a_hook_file_without_the_executable_bit_does_not_stop_the_retry(work: Path, hook: str, command: str) -> None:
    install_hook(hooks_directory(work), hook, executable=False)
    _run_twice_with_success(_unchanged_first_run(work, command))


@pytest.mark.parametrize("command", _COMMANDS)
def test_the_installed_git_runs_no_documented_hook_outside_the_reach_of_its_command(
    work: Path, tmp_path: Path, command: str
) -> None:
    hooks_run = tmp_path / "hooks-run.txt"
    for name in _DOCUMENTED_HOOKS:
        install_hook(hooks_directory(work), name, [f"echo {name} >> '{hooks_run}'"])
    checked_git(work, *_COMMANDS[command])
    assert set(hooks_run.read_text(encoding="utf-8").split()) <= _REACH[command]


def _configure(work: Path, program: str) -> None:
    key, value = _PROGRAMS[program]
    install_hook(work.parent, "answers-nothing", ["exit 1"])
    checked_git(work, "config", key, value.format(directory=work.parent))


@pytest.mark.parametrize("command", _WRITERS_WITHOUT_A_WORK_TREE_LISTING)
@pytest.mark.parametrize("program", _PROGRAMS)
def test_a_configured_program_keeps_the_first_error_of_a_command_without_a_work_tree_listing(
    work: Path, program: str, command: str
) -> None:
    _configure(work, program)
    _run_once_keeping_the_first_error(_unchanged_first_run(work, command), PROGRAM_STOP)


@pytest.mark.parametrize("program", _PROGRAMS)
def test_a_detached_checkout_whose_work_tree_listing_is_unchanged_is_run_again_beside_a_configured_program(
    work: Path, program: str
) -> None:
    _configure(work, program)
    _run_twice_with_success(_unchanged_first_run(work, "checkout --detach"))


@pytest.mark.parametrize("command", _WRITERS_WITHOUT_A_WORK_TREE_LISTING)
def test_a_switched_off_fsmonitor_is_no_configured_program(work: Path, command: str) -> None:
    checked_git(work, "config", "core.fsmonitor", "false")
    _run_twice_with_success(_unchanged_first_run(work, command))


@pytest.fixture
def bare_behind_its_origin(tmp_path: Path) -> tuple[Path, str]:
    origin = plain_repository(tmp_path / "origin")
    bare = bare_repository(tmp_path / "bare.git", origin)
    return bare, commit_file(origin, "a.txt", "newer\n")


def test_an_unchanged_fetch_in_a_bare_repository_is_run_again_and_succeeds(
    bare_behind_its_origin: tuple[Path, str],
) -> None:
    bare, newer_commit = bare_behind_its_origin
    _run_twice_with_success(RetriedGit(bare, FETCH_INTO_A_BRANCH, denied_object=object_id(bare)))
    assert object_id(bare, "refs/heads/fetched") == newer_commit


def test_a_fetch_that_moved_a_ref_in_a_bare_repository_is_not_run_again(
    bare_behind_its_origin: tuple[Path, str],
) -> None:
    bare, newer_commit = bare_behind_its_origin
    fetch = RetriedGit(bare, FETCH_INTO_A_BRANCH, denied_object=object_id(bare), first_run_is_made=True)
    _run_once_keeping_the_first_error(fetch, "not run again: the first run changed a ref")
    assert object_id(bare, "refs/heads/fetched") == newer_commit


def test_a_fetch_inside_the_git_directory_of_a_work_tree_whose_first_run_changed_the_index_is_not_run_again(
    work: Path,
) -> None:
    (work / "b.txt").write_text("beside\n", encoding="utf-8")
    fetch = RetriedGit(
        work / ".git",
        _COMMANDS["fetch"],
        denied_object=object_id(work),
        beside_first_run=lambda: checked_git(work, "add", "--", "b.txt"),
    )
    assert checked_git(work / ".git", "rev-parse", "--is-bare-repository") == "false"
    _run_once_keeping_the_first_error(fetch, "not run again: the first run changed the index")
