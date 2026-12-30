from __future__ import annotations

import errno
import io
import os
import shutil
import stat
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

import pytest
from sandbox_executor import git_container_common_dir, git_flow
from sandbox_executor.budgets import ENV_REPLAN_FEEDBACK_FILE
from sandbox_executor.git_container_common_dir import (
    CONTAINER_PATH_SUFFIX,
    LAUNCH_DIR_PREFIX,
    STALE_LAUNCH_DIR_SECONDS,
    ContainerCommonDir,
    launch_dir_in_mounts,
    make_container_common_dir,
    remove_launch_dir,
)
from sandbox_executor.launcher import containers, run_tracking
from sandbox_executor.test_slots import SLOT_DIR_NAME, SlotSettings, full_suite_slot

from tests.process_helpers import checked_git
from tests.test_host_worktree_sandbox import MOUNT, create_flow_worktree, prepare_sandbox_repo

ADDED_SECTION = b"\n\n[branch]\n\tautoSetupMerge = false\n"
REMOTE_PASSWORD_MARKER = "marker-in-a-remote-address"
ADD_REMOTE_WITH_PASSWORD = ("remote", "add", "private", f"https://user:{REMOTE_PASSWORD_MARKER}@example.com/x.git")
ONE_DAY_SECONDS = 24 * 60 * 60

needs_file_permissions = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")

repo = pytest.fixture(prepare_sandbox_repo)
flow_worktree = pytest.fixture(create_flow_worktree)


@pytest.fixture
def common_dir(repo: Path) -> Path:
    common = repo / ".git"
    (common / "config.worktree").touch()
    return common


def launch_dirs_parent() -> Path:
    return Path.home() / ".holon" / "tmp" / "git-common"


def launch_dirs() -> list[Path]:
    parent = launch_dirs_parent()
    return sorted(parent.iterdir()) if parent.is_dir() else []


def mount_args_of(made: ContainerCommonDir) -> list[str]:
    return ["-v", f"{made.host_path}:{made.container_path}:ro"]


@pytest.fixture
def strict_umask() -> Iterator[None]:
    previous = os.umask(0o077)
    yield
    os.umask(previous)


@pytest.mark.parametrize("ending", [b"", b"\n", b"[demo]\n\tkey = value", b"[demo]\n\tkey = value\\"])
def test_the_copy_is_the_repository_configuration_plus_the_added_section(common_dir: Path, ending: bytes) -> None:
    config = common_dir / "config"
    config.write_bytes(config.read_bytes() + b"[branch]\n\tautoSetupMerge = always\n" + ending)

    made = make_container_common_dir(str(common_dir), MOUNT)

    copy = Path(made.host_path) / "config"
    assert copy.read_bytes() == config.read_bytes() + ADDED_SECTION
    assert checked_git(common_dir, "config", "--file", str(copy), "--get", "branch.autoSetupMerge") == "false"


def test_a_strict_umask_leaves_the_mounted_parts_readable_and_the_rest_owner_only(
    common_dir: Path, strict_umask: None
) -> None:
    made = make_container_common_dir(str(common_dir), MOUNT)

    launch_dir = Path(made.host_path).parent
    common = launch_dir / "common"
    expected_modes = {
        launch_dirs_parent(): 0o700,
        launch_dir: 0o700,
        common: 0o755,
        Path(made.pointer_file): 0o644,
        common / "config": 0o644,
        common / "config.worktree": 0o644,
    }
    assert {path: stat.S_IMODE(path.stat().st_mode) for path in expected_modes} == expected_modes
    for name in ("logs", SLOT_DIR_NAME):
        assert (common_dir / name).stat().st_mode & 0o777 == common_dir.stat().st_mode & 0o777


def test_a_looser_parent_directory_is_tightened(common_dir: Path) -> None:
    launch_dirs_parent().mkdir(parents=True)
    launch_dirs_parent().chmod(0o755)

    make_container_common_dir(str(common_dir), MOUNT)

    assert stat.S_IMODE(launch_dirs_parent().stat().st_mode) == 0o700


def test_every_other_entry_is_a_link_to_the_repository_and_the_pointer_names_the_container_path(
    common_dir: Path,
) -> None:
    shutil.rmtree(common_dir / "logs")

    made = make_container_common_dir(str(common_dir), MOUNT)

    entries = {entry.name: entry for entry in Path(made.host_path).iterdir()}
    copied = {"config", "config.worktree"}
    assert set(entries) == {entry.name for entry in common_dir.iterdir()}
    assert {"logs", SLOT_DIR_NAME, "refs", "objects"} <= set(entries)
    assert not any(entries[name].is_symlink() for name in copied)
    for name in set(entries) - copied:
        assert os.readlink(entries[name]) == str(common_dir / name)
    assert made.container_path == MOUNT + CONTAINER_PATH_SUFFIX
    assert Path(made.pointer_file).read_text(encoding="utf-8") == f"{made.container_path}\n"


def test_two_calls_share_no_directory(common_dir: Path) -> None:
    first = make_container_common_dir(str(common_dir), MOUNT)
    second = make_container_common_dir(str(common_dir), MOUNT)

    assert Path(first.host_path).parent != Path(second.host_path).parent
    assert not os.path.samefile(Path(first.host_path) / "config", Path(second.host_path) / "config")


def test_a_later_call_removes_only_directories_of_launches_older_than_seven_days(
    common_dir: Path, tmp_path: Path
) -> None:
    parent = launch_dirs_parent()
    parent.mkdir(parents=True, mode=0o700)
    now = time.time()
    eight_days_ago, six_days_ago = now - 8 * ONE_DAY_SECONDS, now - 6 * ONE_DAY_SECONDS
    stale, younger, foreign = parent / f"{LAUNCH_DIR_PREFIX}old", parent / f"{LAUNCH_DIR_PREFIX}new", parent / "other"
    for directory, changed in ((stale, eight_days_ago), (younger, six_days_ago), (foreign, eight_days_ago)):
        (directory / "common").mkdir(parents=True)
        (directory / "common" / "refs").symlink_to(common_dir / "refs")
        os.utime(directory, (changed, changed))
    linked_target = tmp_path / "linked-target"
    linked_target.mkdir()
    link = parent / f"{LAUNCH_DIR_PREFIX}link"
    link.symlink_to(linked_target)
    for path in (linked_target, link):
        os.utime(path, (eight_days_ago, eight_days_ago), follow_symlinks=False)

    make_container_common_dir(str(common_dir), MOUNT)

    assert STALE_LAUNCH_DIR_SECONDS == 7 * ONE_DAY_SECONDS
    assert not stale.exists()
    assert younger.is_dir() and foreign.is_dir()
    assert link.is_symlink() and linked_target.is_dir()
    assert (common_dir / "refs" / "heads" / "main").is_file()


def test_a_removal_leaves_the_repository_intact(repo: Path, common_dir: Path) -> None:
    made = make_container_common_dir(str(common_dir), MOUNT)
    launch_dir = launch_dir_in_mounts(["-v", f"{repo}:{MOUNT}", *mount_args_of(made)])
    assert launch_dir == str(Path(made.host_path).parent)

    remove_launch_dir(launch_dir)

    assert launch_dirs() == []
    assert (common_dir / "refs" / "heads" / "main").is_file()
    assert checked_git(repo, "fsck", "--strict") == ""


def test_a_home_with_a_doubled_slash_still_names_the_directory_to_remove(
    common_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = Path.home()
    monkeypatch.setenv("HOME", f"{home.parent}//{home.name}")

    made = make_container_common_dir(str(common_dir), MOUNT)

    assert launch_dir_in_mounts(mount_args_of(made)) == str(Path(made.host_path).parent)


def test_mounts_without_a_directory_made_here_name_nothing_to_remove(common_dir: Path, tmp_path: Path) -> None:
    made = make_container_common_dir(str(common_dir), MOUNT)
    name = Path(made.host_path).parent.name
    sources = (tmp_path / "foreign" / "common", tmp_path / name / "common", launch_dirs_parent() / "other" / "common")

    assert launch_dir_in_mounts([]) is None
    assert launch_dir_in_mounts(["-v", f"{common_dir}:{common_dir}", "-v", f"{made.host_path}:{MOUNT}"]) is None
    for source in sources:
        assert launch_dir_in_mounts(["-v", f"{source}:{made.container_path}:ro"]) is None


@needs_file_permissions
def test_a_failed_removal_is_a_warning_with_path_and_reason(common_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
    made = make_container_common_dir(str(common_dir), MOUNT)
    Path(made.host_path).chmod(0o500)

    remove_launch_dir(str(Path(made.host_path).parent))

    Path(made.host_path).chmod(0o700)
    assert "Permission denied" in caplog.text and made.host_path in caplog.text


@needs_file_permissions
@pytest.mark.parametrize("cause", ["parent-not-writable", "config-unreadable"])
def test_a_directory_that_cannot_be_made_names_the_reason_and_leaves_nothing(
    repo: Path, common_dir: Path, cause: str
) -> None:
    checked_git(repo, *ADD_REMOTE_WITH_PASSWORD)
    launch_dirs_parent().mkdir(parents=True, mode=0o700)
    blocked, mode = {
        "parent-not-writable": (launch_dirs_parent(), 0o500),
        "config-unreadable": (common_dir / "config", 0o000),
    }[cause]
    usual_mode = stat.S_IMODE(blocked.stat().st_mode)
    blocked.chmod(mode)

    with pytest.raises(RuntimeError, match="Permission denied") as raised:
        make_container_common_dir(str(common_dir), MOUNT)

    blocked.chmod(usual_mode)
    assert str(blocked) in str(raised.value)
    assert REMOTE_PASSWORD_MARKER not in str(raised.value)
    assert launch_dirs() == []


def test_a_full_disk_during_the_copy_leaves_no_half_made_directory(
    repo: Path, common_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checked_git(repo, *ADD_REMOTE_WITH_PASSWORD)

    def refuse_to_write(path: str, content: bytes) -> None:
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr(git_container_common_dir, "_write_container_readable_file", refuse_to_write)

    with pytest.raises(RuntimeError, match="No space left on device") as raised:
        make_container_common_dir(str(common_dir), MOUNT)

    assert REMOTE_PASSWORD_MARKER not in str(raised.value)
    assert launch_dirs() == []


def test_an_interrupt_during_the_copy_leaves_no_half_made_directory(
    common_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupt(path: str, content: bytes) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(git_container_common_dir, "_write_container_readable_file", interrupt)

    with pytest.raises(KeyboardInterrupt):
        make_container_common_dir(str(common_dir), MOUNT)

    assert launch_dirs() == []


READS_OF_THE_CONTAINER = (
    ("rev-parse", "HEAD"),
    ("status", "--porcelain"),
    ("symbolic-ref", "HEAD"),
    ("remote", "get-url", "origin"),
)


@pytest.fixture
def container_env_of() -> Iterator[Callable[[Path], dict[str, str]]]:
    made: list[Path] = []

    def enter(worktree: Path) -> dict[str, str]:
        launch_dir = launch_dir_in_mounts(git_flow.sandbox_worktree_mounts(str(worktree), MOUNT))
        assert launch_dir is not None
        common = Path(launch_dir) / "common"
        # why: the container sees this directory through a read-only mount
        common.chmod(0o555)
        made.append(common)
        # why: only a git call that gets this environment is redirected, the host commands of a test are not
        return {**os.environ, "GIT_COMMON_DIR": str(common)}

    yield enter
    for common in made:
        common.chmod(0o755)


def test_the_container_reads_like_the_host_also_when_the_repository_configuration_is_gone(
    repo: Path, flow_worktree: Path, container_env_of: Callable[[Path], dict[str, str]]
) -> None:
    pointer = repo / ".git" / "worktrees" / "flow-demo" / "commondir"
    pointer_before = pointer.read_bytes()
    answers_of_the_host = [checked_git(flow_worktree, *read) for read in READS_OF_THE_CONTAINER]

    container_env = container_env_of(flow_worktree)

    assert [
        checked_git(flow_worktree, *read, env=container_env) for read in READS_OF_THE_CONTAINER
    ] == answers_of_the_host
    (repo / ".git" / "config").unlink()
    (repo / ".git" / "config").mkdir()
    assert [
        checked_git(flow_worktree, *read, env=container_env) for read in READS_OF_THE_CONTAINER
    ] == answers_of_the_host
    assert pointer.read_bytes() == pointer_before


def test_no_write_of_the_host_reaches_the_copy_and_the_next_launch_sees_it(
    repo: Path, flow_worktree: Path, container_env_of: Callable[[Path], dict[str, str]]
) -> None:
    checked_git(repo, "branch", "--track", "doomed", "origin/main")
    copy = Path(container_env_of(flow_worktree)["GIT_COMMON_DIR"]) / "config"
    before, inode = copy.read_bytes(), copy.stat().st_ino

    checked_git(repo, "config", "demo.key", "changed-by-the-host")
    checked_git(repo, "branch", "-D", "doomed")
    checked_git(flow_worktree, "push", "-q", "-u", "origin", "flow-demo")

    assert (copy.read_bytes(), copy.stat().st_ino) == (before, inode)
    assert b"doomed" in before
    next_env = container_env_of(flow_worktree)
    assert checked_git(flow_worktree, "config", "demo.key", env=next_env) == "changed-by-the-host"
    assert checked_git(flow_worktree, "config", "branch.flow-demo.merge", env=next_env) == "refs/heads/flow-demo"
    assert b"doomed" not in (Path(next_env["GIT_COMMON_DIR"]) / "config").read_bytes()


def test_a_commit_of_the_container_is_on_the_branch_of_the_host_with_its_reflog_entry(
    flow_worktree: Path, container_env_of: Callable[[Path], dict[str, str]]
) -> None:
    checked_git(
        flow_worktree, "commit", "-q", "--allow-empty", "-m", "from the container", env=container_env_of(flow_worktree)
    )

    assert checked_git(flow_worktree, "log", "-1", "--format=%s", "flow-demo") == "from the container"
    assert "from the container" in checked_git(flow_worktree, "reflog", "show", "-1", "flow-demo")


def test_a_commit_succeeds_in_a_worktree_of_a_bare_clone_without_a_logs_directory(
    repo: Path, tmp_path: Path, container_env_of: Callable[[Path], dict[str, str]]
) -> None:
    bare, worktree = tmp_path / "bare.git", tmp_path / "bare-flow"
    checked_git(tmp_path, "clone", "-q", "--bare", str(tmp_path / "remote.git"), str(bare))
    checked_git(bare, "worktree", "add", "-q", "-b", "bare-flow", str(worktree))
    shutil.rmtree(bare / "logs", ignore_errors=True)

    checked_git(worktree, "commit", "-q", "--allow-empty", "-m", "from the container", env=container_env_of(worktree))

    assert checked_git(bare, "log", "-1", "--format=%s", "bare-flow") == "from the container"
    assert "from the container" in checked_git(worktree, "reflog", "show", "-1", "bare-flow")


def test_refs_that_the_host_fetches_or_packs_after_the_launch_resolve_in_the_container(
    repo: Path, flow_worktree: Path, container_env_of: Callable[[Path], dict[str, str]]
) -> None:
    container_env = container_env_of(flow_worktree)
    head = checked_git(repo, "rev-parse", "HEAD")
    checked_git(repo.parent / "remote.git", "branch", "later", "main")

    checked_git(repo, "fetch", "-q", "origin")
    assert checked_git(flow_worktree, "rev-parse", "refs/remotes/origin/later", env=container_env) == head
    checked_git(repo, "pack-refs", "--all")
    assert not (repo / ".git" / "refs" / "remotes" / "origin" / "later").exists()
    assert checked_git(flow_worktree, "rev-parse", "refs/remotes/origin/later", env=container_env) == head


def test_a_test_run_of_the_container_takes_its_slot_in_the_directory_of_the_repository(
    repo: Path, flow_worktree: Path, container_env_of: Callable[[Path], dict[str, str]]
) -> None:
    slots = repo / ".git" / SLOT_DIR_NAME
    assert not slots.exists()
    container_env = container_env_of(flow_worktree)
    # why: the slot code reads the pointer file, which the container sees overlaid, and not GIT_COMMON_DIR
    pointer = repo / ".git" / "worktrees" / "flow-demo" / "commondir"
    pointer.write_text(f"{container_env['GIT_COMMON_DIR']}\n", encoding="utf-8")

    with full_suite_slot(str(flow_worktree), settings=SlotSettings(stream=io.StringIO())) as slot:
        assert slot is not None
        assert os.path.realpath(slot) == str(slots / "slot-0")
        assert (slots / "slot-0" / "owner.json").is_file()


def test_a_relative_include_beside_the_configuration_is_read(
    repo: Path, flow_worktree: Path, container_env_of: Callable[[Path], dict[str, str]]
) -> None:
    (repo / ".git" / "extra.conf").write_text("[demo]\n\tkey = included\n", encoding="utf-8")
    checked_git(repo, "config", "include.path", "extra.conf")

    assert checked_git(flow_worktree, "config", "demo.key", env=container_env_of(flow_worktree)) == "included"


@needs_file_permissions
@pytest.mark.parametrize("setting", [None, "always"])
def test_a_checkout_of_a_remote_only_branch_ends_on_that_branch(
    repo: Path, flow_worktree: Path, container_env_of: Callable[[Path], dict[str, str]], setting: str | None
) -> None:
    checked_git(repo.parent / "remote.git", "branch", "only-remote", "main")
    checked_git(repo, "fetch", "-q", "origin")
    if setting is not None:
        checked_git(repo, "config", "branch.autoSetupMerge", setting)

    checked_git(flow_worktree, "checkout", "-q", "only-remote", env=container_env_of(flow_worktree))

    assert checked_git(flow_worktree, "symbolic-ref", "HEAD") == "refs/heads/only-remote"


@needs_file_permissions
@pytest.mark.parametrize("mode", [0o000, 0o444])
def test_mounts_of_an_unusable_configuration_name_the_file_and_the_reason(
    repo: Path, flow_worktree: Path, mode: int
) -> None:
    checked_git(repo, *ADD_REMOTE_WITH_PASSWORD)
    config = repo / ".git" / "config"
    config.chmod(mode)

    with pytest.raises(RuntimeError, match="Permission denied") as raised:
        git_flow.sandbox_worktree_mounts(str(flow_worktree), MOUNT)

    config.chmod(0o644)
    assert str(config) in str(raised.value)
    assert REMOTE_PASSWORD_MARKER not in str(raised.value)
    assert launch_dirs() == []


def test_a_git_timeout_while_the_git_directory_is_prepared_is_named_as_the_cause(
    flow_worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def time_out(common_dir: str, git_dir: str) -> list[str]:
        raise TimeoutError("Git command timed out after 30s: git config")

    monkeypatch.setattr(git_flow, "_common_dir_read_only_overlays", time_out)

    with pytest.raises(RuntimeError, match=r"for a container: Git command timed out after 30s: git config$"):
        git_flow.sandbox_worktree_mounts(str(flow_worktree), MOUNT)

    assert launch_dirs() == []


@dataclass
class DockerRuns:
    exit_code: int = 0
    launch_dirs_seen: list[list[Path]] = field(default_factory=list)
    configuration_was_mounted: bool = False

    def __call__(self, command: list[str], env: dict[str, str] | None = None) -> int:
        launch_dir = launch_dir_in_mounts(command)
        self.configuration_was_mounted = launch_dir is not None and (Path(launch_dir) / "common" / "config").is_file()
        self.launch_dirs_seen.append(launch_dirs())
        return self.exit_code


@pytest.fixture
def docker_runs(monkeypatch: pytest.MonkeyPatch) -> DockerRuns:
    for name in [name for name in os.environ if name.startswith("HOLON_")]:
        monkeypatch.delenv(name)
    real_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else real_which(name))
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    runs = DockerRuns()
    monkeypatch.setattr(run_tracking, "run_tracked", runs)
    return runs


launch_executor = partial(
    containers.run_docker_container, "executor", "holon/agent-claude", ["branch"], agent_id="claude"
)


@pytest.mark.parametrize("exit_code", [0, 7])
def test_the_directory_exists_while_the_container_runs_and_is_gone_afterwards(
    flow_worktree: Path, docker_runs: DockerRuns, exit_code: int
) -> None:
    docker_runs.exit_code = exit_code

    assert launch_executor(target_worktree=str(flow_worktree)) == exit_code

    assert [len(seen) for seen in docker_runs.launch_dirs_seen] == [1]
    assert docker_runs.configuration_was_mounted
    assert launch_dirs() == []


@pytest.mark.parametrize(
    ("setting", "value"),
    [(containers.ENV_CONTAINER_MEMORY_LIMIT, "not-a-size"), (ENV_REPLAN_FEEDBACK_FILE, "/missing/feedback.txt")],
)
def test_the_directory_is_gone_when_the_launch_stops_before_the_container_starts(
    flow_worktree: Path,
    docker_runs: DockerRuns,
    monkeypatch: pytest.MonkeyPatch,
    setting: str,
    value: str,
) -> None:
    monkeypatch.setenv(setting, value)

    assert launch_executor(target_worktree=str(flow_worktree)) == 1

    assert docker_runs.launch_dirs_seen == []
    assert launch_dirs_parent().is_dir() and launch_dirs() == []


@needs_file_permissions
@pytest.mark.parametrize("cause", ["parent-not-writable", "config-unreadable"])
def test_a_launch_without_its_directory_ends_before_any_docker_command_and_names_the_cause(
    repo: Path, flow_worktree: Path, docker_runs: DockerRuns, capsys: pytest.CaptureFixture[str], cause: str
) -> None:
    checked_git(repo, *ADD_REMOTE_WITH_PASSWORD)
    launch_dirs_parent().mkdir(parents=True, mode=0o700)
    blocked, mode = {
        "parent-not-writable": (launch_dirs_parent(), 0o500),
        "config-unreadable": (repo / ".git" / "config", 0o000),
    }[cause]
    usual_mode = stat.S_IMODE(blocked.stat().st_mode)
    blocked.chmod(mode)

    exit_code = launch_executor(target_worktree=str(flow_worktree))

    blocked.chmod(usual_mode)
    output = "".join(capsys.readouterr())
    assert exit_code == 1
    assert docker_runs.launch_dirs_seen == []
    assert "Permission denied" in output and str(blocked) in output
    assert REMOTE_PASSWORD_MARKER not in output
    assert launch_dirs() == []


def test_a_launch_never_deletes_what_its_mounts_did_not_make(
    flow_worktree: Path, docker_runs: DockerRuns, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    foreign = tmp_path / f"{LAUNCH_DIR_PREFIX}foreign" / "common"
    foreign.mkdir(parents=True)
    foreign_mount = ["-v", f"{foreign}:{MOUNT}{CONTAINER_PATH_SUFFIX}:ro"]
    monkeypatch.setattr(git_flow, "sandbox_worktree_mounts", lambda *_args: foreign_mount)

    assert launch_executor(target_worktree=str(flow_worktree)) == 0

    assert len(docker_runs.launch_dirs_seen) == 1
    assert foreign.is_dir()


def test_the_directory_of_another_running_container_survives_a_launch(
    repo: Path, flow_worktree: Path, docker_runs: DockerRuns, container_env_of: Callable[[Path], dict[str, str]]
) -> None:
    other_env = container_env_of(flow_worktree)

    assert launch_executor(target_worktree=str(flow_worktree)) == 0

    assert [len(seen) for seen in docker_runs.launch_dirs_seen] == [2]
    assert launch_dirs() == [Path(other_env["GIT_COMMON_DIR"]).parent]
    assert checked_git(flow_worktree, "rev-parse", "HEAD", env=other_env) == checked_git(repo, "rev-parse", "HEAD")
