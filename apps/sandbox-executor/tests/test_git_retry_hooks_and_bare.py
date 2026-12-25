from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from sandbox_executor.git_hook_reach import (
    CONFIGURED_PROGRAMS_READ,
    DOCUMENTED_HOOKS,
    ConfiguredPrograms,
    configured_programs,
    hooks_in_reach,
)
from sandbox_executor.git_retry_state import split_global_options

from tests.git_retry_repos import (
    RetriedGit,
    bare_repository,
    clone_with_a_newer_origin,
    commit_file,
    hooks_directory,
    install_hook,
    plain_repository,
    skip_for_root,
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
    "commit --no-verify --no-no-verify": ("commit", "-q", "--no-verify", "--no-no-verify", "-m", "x"),
    "commit -n --no-no-ver": ("commit", "-q", "-n", "--no-no-ver", "-m", "x"),
    "fetch": ("fetch", "-q", "origin"),
    "checkout --detach": ("checkout", "-q", "--detach"),
}
_WRITERS_WITHOUT_A_WORK_TREE_LISTING = ("add", "commit", "fetch")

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
    ("pre-commit", "commit --no-verify --no-no-verify"),
    ("pre-commit", "commit -n --no-no-ver"),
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


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    use_the_hooks_of_each_repository(monkeypatch, tmp_path / "config")
    work = clone_with_a_newer_origin(tmp_path)
    (work / "a.txt").write_text("staged\n", encoding="utf-8")
    checked_git(work, "add", "--", "a.txt")
    (work / "a.txt").write_text("not staged\n", encoding="utf-8")
    return work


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
    _run_twice_with_success(RetriedGit(work, _COMMANDS[command], first_read_is_denied=True))


@pytest.mark.parametrize(("hook", "command"), _HOOKS_IN_REACH)
def test_an_executable_hook_the_command_can_run_keeps_the_first_error(work: Path, hook: str, command: str) -> None:
    install_hook(hooks_directory(work), hook)
    _run_once_keeping_the_first_error(RetriedGit(work, _COMMANDS[command], first_read_is_denied=True), HOOK_STOP)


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
    _run_twice_with_success(RetriedGit(work, _COMMANDS[command], first_read_is_denied=True))


@pytest.mark.parametrize("command", _COMMANDS)
def test_the_installed_git_runs_no_documented_hook_outside_the_reach_of_its_command(
    work: Path, tmp_path: Path, command: str
) -> None:
    hooks_run = tmp_path / "hooks-run.txt"
    for name in sorted(DOCUMENTED_HOOKS):
        install_hook(hooks_directory(work), name, [f"echo {name} >> '{hooks_run}'"])
    checked_git(work, *_COMMANDS[command])
    split = split_global_options(["git", *_COMMANDS[command]])
    assert split is not None
    hooks_that_ran = set(hooks_run.read_text(encoding="utf-8").split()) if hooks_run.exists() else set()
    assert hooks_that_ran <= hooks_in_reach(split)


@skip_for_root
def test_a_hooks_directory_that_cannot_be_listed_keeps_the_first_error(work: Path) -> None:
    hooks = hooks_directory(work)
    hooks.chmod(0o300)
    try:
        _run_once_keeping_the_first_error(RetriedGit(work, _COMMANDS["add"], first_read_is_denied=True), HOOK_STOP)
    finally:
        hooks.chmod(0o755)


def _configure(work: Path, program: str) -> None:
    key, value = _PROGRAMS[program]
    install_hook(work.parent, "answers-nothing", ["exit 1"])
    checked_git(work, "config", key, value.format(directory=work.parent))


@pytest.mark.parametrize("command", _WRITERS_WITHOUT_A_WORK_TREE_LISTING)
def test_a_configured_fsmonitor_keeps_the_first_error_of_a_command_without_a_work_tree_listing(
    work: Path, command: str
) -> None:
    _configure(work, "fsmonitor script")
    _run_once_keeping_the_first_error(RetriedGit(work, _COMMANDS[command], first_read_is_denied=True), PROGRAM_STOP)


@pytest.mark.parametrize("command", ("add", "commit"))
@pytest.mark.parametrize("program", ("clean filter", "process filter"))
def test_an_assigned_filter_keeps_the_first_error_of_add_and_commit(
    work: Path, program: str, command: str
) -> None:
    _configure(work, program)
    (work / ".gitattributes").write_text("a.txt filter=kept\n", encoding="utf-8")
    _run_once_keeping_the_first_error(RetriedGit(work, _COMMANDS[command], first_read_is_denied=True), PROGRAM_STOP)


@pytest.mark.parametrize("program", _PROGRAMS)
def test_a_detached_checkout_whose_work_tree_listing_is_unchanged_is_run_again_beside_a_configured_program(
    work: Path, program: str
) -> None:
    _configure(work, program)
    _run_twice_with_success(RetriedGit(work, _COMMANDS["checkout --detach"], first_read_is_denied=True))


@pytest.mark.parametrize("command", _WRITERS_WITHOUT_A_WORK_TREE_LISTING)
def test_a_switched_off_fsmonitor_is_no_configured_program(work: Path, command: str) -> None:
    checked_git(work, "config", "core.fsmonitor", "false")
    _run_twice_with_success(RetriedGit(work, _COMMANDS[command], first_read_is_denied=True))


NO_PROGRAM = ConfiguredPrograms(holds_a_hook=False, starts_a_file_system_monitor=False, configured_filters=frozenset())
MONITOR_ONLY = ConfiguredPrograms(
    holds_a_hook=False, starts_a_file_system_monitor=True, configured_filters=frozenset()
)
FILTER_ONLY = ConfiguredPrograms(
    holds_a_hook=False, starts_a_file_system_monitor=False, configured_filters=frozenset({"kept"})
)
HOOK_ONLY = ConfiguredPrograms(holds_a_hook=True, starts_a_file_system_monitor=False, configured_filters=frozenset())
HOOK_AND_FILTER = ConfiguredPrograms(
    holds_a_hook=True, starts_a_file_system_monitor=False, configured_filters=frozenset({"kept"})
)
UNREADABLE_CONFIG = ConfiguredPrograms(holds_a_hook=True, starts_a_file_system_monitor=True, configured_filters=None)


@pytest.mark.parametrize(
    ("exit_code", "answer", "expected"),
    [
        (1, "", NO_PROGRAM),
        (0, "core.fsmonitor\nfalse\0", NO_PROGRAM),
        (0, "core.fsmonitor\nOff\0", NO_PROGRAM),
        (0, "core.fsmonitor\n\0", NO_PROGRAM),
        (0, "core.fsmonitor\n/a/script\0core.fsmonitor\n0\0", NO_PROGRAM),
        (0, "core.fsmonitor\0", MONITOR_ONLY),
        (0, "core.fsmonitor\ntrue\0", MONITOR_ONLY),
        (0, "core.fsmonitor\n false\0", MONITOR_ONLY),
        (0, "core.fsmonitor\nfalse\0core.fsmonitor\n/a/script\0", MONITOR_ONLY),
        (0, "core.fsmonitor\nfalse\0filter.kept.smudge\n\0", FILTER_ONLY),
        (0, "hook.named.command\nrun\0", HOOK_ONLY),
        (0, "hook.named.event\npre-push\0core.fsmonitor\nfalse\0", HOOK_ONLY),
        (0, "hook.named.command\nrun\0filter.kept.clean\ncat\0", HOOK_AND_FILTER),
        (0, "", UNREADABLE_CONFIG),
        (1, "filter.kept.clean\ncat\0", UNREADABLE_CONFIG),
        (128, "", UNREADABLE_CONFIG),
        (None, "", UNREADABLE_CONFIG),
    ],
)
def test_a_configuration_answer_names_each_kind_of_program_and_an_unreadable_one_names_both(
    exit_code: int | None, answer: str, expected: ConfiguredPrograms
) -> None:
    def read(command: list[str]) -> subprocess.CompletedProcess[str] | None:
        assert command == ["git", "-c", "a=b", *CONFIGURED_PROGRAMS_READ]
        return None if exit_code is None else subprocess.CompletedProcess(command, exit_code, answer, "")

    assert configured_programs(read, ["-c", "a=b"]) == expected


@pytest.mark.parametrize("command", _COMMANDS)
def test_a_hook_named_in_the_configuration_keeps_the_first_error_of_every_command(work: Path, command: str) -> None:
    checked_git(work, "config", "hook.named.command", "true")
    _run_once_keeping_the_first_error(RetriedGit(work, _COMMANDS[command], first_read_is_denied=True), HOOK_STOP)


def test_a_hook_named_in_the_configuration_keeps_the_first_error_of_a_fetch_in_a_bare_repository(
    bare_behind_its_origin: tuple[Path, str],
) -> None:
    bare, _ = bare_behind_its_origin
    checked_git(bare, "config", "hook.named.command", "true")
    _run_once_keeping_the_first_error(RetriedGit(bare, FETCH_INTO_A_BRANCH, first_read_is_denied=True), HOOK_STOP)


def test_a_configured_program_does_not_stop_a_fetch_in_a_bare_repository(
    bare_behind_its_origin: tuple[Path, str],
) -> None:
    bare, newer_commit = bare_behind_its_origin
    checked_git(bare, "config", "filter.kept.process", "cat")
    _run_twice_with_success(RetriedGit(bare, FETCH_INTO_A_BRANCH, first_read_is_denied=True))
    assert checked_git(bare, "rev-parse", "refs/heads/fetched") == newer_commit


@pytest.fixture
def bare_behind_its_origin(tmp_path: Path) -> tuple[Path, str]:
    origin = plain_repository(tmp_path / "origin")
    bare = bare_repository(tmp_path / "bare.git", origin)
    return bare, commit_file(origin, "a.txt", "newer\n")


def test_an_unchanged_fetch_in_a_bare_repository_is_run_again_and_succeeds(
    bare_behind_its_origin: tuple[Path, str],
) -> None:
    bare, newer_commit = bare_behind_its_origin
    _run_twice_with_success(RetriedGit(bare, FETCH_INTO_A_BRANCH, first_read_is_denied=True))
    assert checked_git(bare, "rev-parse", "refs/heads/fetched") == newer_commit


def test_a_fetch_that_moved_a_ref_in_a_bare_repository_is_not_run_again(
    bare_behind_its_origin: tuple[Path, str],
) -> None:
    bare, newer_commit = bare_behind_its_origin
    fetch = RetriedGit(bare, FETCH_INTO_A_BRANCH, first_read_is_denied=True, first_run_is_made=True)
    _run_once_keeping_the_first_error(fetch, "not run again: the first run changed a ref")
    assert checked_git(bare, "rev-parse", "refs/heads/fetched") == newer_commit


def test_a_fetch_inside_the_git_directory_of_a_work_tree_whose_first_run_changed_the_index_is_not_run_again(
    work: Path,
) -> None:
    (work / "b.txt").write_text("beside\n", encoding="utf-8")
    fetch = RetriedGit(
        work / ".git",
        _COMMANDS["fetch"],
        first_read_is_denied=True,
        beside_first_run=lambda: checked_git(work, "add", "--", "b.txt"),
    )
    assert checked_git(work / ".git", "rev-parse", "--is-bare-repository") == "false"
    _run_once_keeping_the_first_error(fetch, "not run again: the first run changed the index")
