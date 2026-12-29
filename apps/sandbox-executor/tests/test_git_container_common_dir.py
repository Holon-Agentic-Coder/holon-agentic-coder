from __future__ import annotations

import errno
import os
import shutil
import stat
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from sandbox_executor import git_container_common_dir
from sandbox_executor.git_container_common_dir import (
    CONTAINER_PATH_SUFFIX,
    LAUNCH_DIR_PREFIX,
    STALE_LAUNCH_DIR_SECONDS,
    ContainerCommonDir,
    launch_dir_in_mounts,
    make_container_common_dir,
    remove_launch_dir,
)
from sandbox_executor.test_slots import SLOT_DIR_NAME

from tests.process_helpers import checked_git
from tests.test_host_worktree_sandbox import MOUNT, create_flow_worktree, prepare_sandbox_repo

ADDED_SECTION = b"\n\n[branch]\n\tautoSetupMerge = false\n"
REMOTE_PASSWORD_MARKER = "marker-in-a-remote-address"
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


def mode_of(path: Path | str) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def mount_args_of(made: ContainerCommonDir) -> list[str]:
    return ["-v", f"{made.host_path}:{made.container_path}:ro"]


def plant_remote_with_password(repo: Path) -> None:
    checked_git(repo, "remote", "add", "private", f"https://user:{REMOTE_PASSWORD_MARKER}@example.com/x.git")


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
    assert mode_of(launch_dirs_parent()) == 0o700
    assert mode_of(launch_dir) == 0o700
    assert mode_of(made.host_path) == 0o755
    for file in (made.pointer_file, launch_dir / "common" / "config", launch_dir / "common" / "config.worktree"):
        assert mode_of(file) == 0o644
    for name in ("logs", SLOT_DIR_NAME):
        assert mode_of(common_dir / name) & 0o777 == mode_of(common_dir) & 0o777


def test_a_looser_parent_directory_is_tightened(common_dir: Path) -> None:
    launch_dirs_parent().mkdir(parents=True)
    launch_dirs_parent().chmod(0o755)

    make_container_common_dir(str(common_dir), MOUNT)

    assert mode_of(launch_dirs_parent()) == 0o700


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
    plant_remote_with_password(repo)
    launch_dirs_parent().mkdir(parents=True, mode=0o700)
    blocked, mode = {
        "parent-not-writable": (launch_dirs_parent(), 0o500),
        "config-unreadable": (common_dir / "config", 0o000),
    }[cause]
    usual_mode = mode_of(blocked)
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
    plant_remote_with_password(repo)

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
