from __future__ import annotations

import contextlib
import logging
import os
import shutil
import stat
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass

from sandbox_executor.test_slots import SLOT_DIR_NAME

logger = logging.getLogger(__name__)

LAUNCH_DIR_PREFIX = "holon-git-common-"
CONTAINER_PATH_SUFFIX = "-git-common"
STALE_LAUNCH_DIR_SECONDS = 7 * 24 * 60 * 60

_COMMON_DIR_NAME = "common"
_POINTER_FILE_NAME = "commondir"
_COPIED_CONFIGURATION_FILES = ("config", "config.worktree")
# why: a commit needs logs/ and a test run its slot directory, and neither can be made in the read-only mount
_DIRECTORIES_LINKED_EVEN_WHEN_NEW = ("logs", SLOT_DIR_NAME)
# why: git cannot write the upstream of a new branch into the read-only copy and would end the checkout with exit 1;
# why: the text starts with two line breaks because a last line that ends in a backslash swallows the first one
_NO_AUTOMATIC_UPSTREAM = b"\n\n[branch]\n\tautoSetupMerge = false\n"

_OWNER_ONLY_DIR_MODE = 0o700
_GROUP_AND_OTHER_PERMS_MASK = 0o077
_CONTAINER_READABLE_DIR_MODE = 0o755
_CONTAINER_READABLE_FILE_MODE = 0o644


@dataclass(frozen=True)
class ContainerCommonDir:
    host_path: str
    pointer_file: str
    container_path: str


def _launch_dirs_parent() -> str:
    home = os.path.expanduser("~")
    # why: mkdtemp returns a normalised path, and the removal compares its parent with this one
    return os.path.abspath(os.path.join(home, ".holon", "tmp", "git-common"))


def _ensure_owner_only_dir(path: str) -> None:
    os.makedirs(path, mode=_OWNER_ONLY_DIR_MODE, exist_ok=True)
    if os.stat(path).st_mode & _GROUP_AND_OTHER_PERMS_MASK:
        os.chmod(path, _OWNER_ONLY_DIR_MODE)


def _is_stale_launch_dir(path: str, cutoff: float) -> bool:
    status = os.lstat(path)
    return stat.S_ISDIR(status.st_mode) and status.st_mtime < cutoff


def _sweep_stale_launch_dirs(parent: str) -> None:
    cutoff = time.time() - STALE_LAUNCH_DIR_SECONDS
    for name in os.listdir(parent):
        if not name.startswith(LAUNCH_DIR_PREFIX):
            continue
        path = os.path.join(parent, name)
        try:
            if _is_stale_launch_dir(path, cutoff):
                shutil.rmtree(path)
                logger.debug("Removed stale container git directory %s", path)
        except OSError as exc:
            logger.debug("Could not sweep container git directory %s: %s", path, exc)


def _ensure_linked_directories(common_dir: str) -> None:
    for name in _DIRECTORIES_LINKED_EVEN_WHEN_NEW:
        path = os.path.join(common_dir, name)
        with contextlib.suppress(FileExistsError):
            os.mkdir(path)
            # why: a container user with another uid writes here through the group or ACL access of the repository
            os.chmod(path, stat.S_IMODE(os.stat(common_dir).st_mode))


def _write_container_readable_file(path: str, content: bytes) -> None:
    with open(path, "wb") as handle:
        handle.write(content)
    os.chmod(path, _CONTAINER_READABLE_FILE_MODE)


def _copy_configuration(common_dir: str, copy_dir: str) -> None:
    for name in _COPIED_CONFIGURATION_FILES:
        with open(os.path.join(common_dir, name), "rb") as source:
            content = source.read()
        added = _NO_AUTOMATIC_UPSTREAM if name == "config" else b""
        _write_container_readable_file(os.path.join(copy_dir, name), content + added)


def _link_everything_else(common_dir: str, copy_dir: str) -> None:
    for name in os.listdir(common_dir):
        if name not in _COPIED_CONFIGURATION_FILES:
            os.symlink(os.path.join(common_dir, name), os.path.join(copy_dir, name))


def _make_launch_dir(parent: str, common_dir: str, container_path: str) -> str:
    launch_dir = tempfile.mkdtemp(prefix=LAUNCH_DIR_PREFIX, dir=parent)
    is_complete = False
    try:
        copy_dir = os.path.join(launch_dir, _COMMON_DIR_NAME)
        os.mkdir(copy_dir)
        os.chmod(copy_dir, _CONTAINER_READABLE_DIR_MODE)
        _copy_configuration(common_dir, copy_dir)
        _link_everything_else(common_dir, copy_dir)
        _write_container_readable_file(os.path.join(launch_dir, _POINTER_FILE_NAME), os.fsencode(f"{container_path}\n"))
        is_complete = True
    finally:
        if not is_complete:
            shutil.rmtree(launch_dir, ignore_errors=True)
    return launch_dir


def make_container_common_dir(common_dir: str, mountpoint: str) -> ContainerCommonDir:
    parent = _launch_dirs_parent()
    container_path = f"{mountpoint}{CONTAINER_PATH_SUFFIX}"
    try:
        _ensure_owner_only_dir(parent)
        _sweep_stale_launch_dirs(parent)
        _ensure_linked_directories(common_dir)
        launch_dir = _make_launch_dir(parent, common_dir, container_path)
    except OSError as exc:
        raise RuntimeError(
            f"cannot make the container's own git directory for '{common_dir}': {exc.strerror} "
            f"({exc.filename or parent})"
        ) from exc
    return ContainerCommonDir(
        host_path=os.path.join(launch_dir, _COMMON_DIR_NAME),
        pointer_file=os.path.join(launch_dir, _POINTER_FILE_NAME),
        container_path=container_path,
    )


def _launch_dir_of_source(source: str) -> str | None:
    launch_dir, name = os.path.split(source)
    parent, launch_name = os.path.split(launch_dir)
    is_made_here = (
        name == _COMMON_DIR_NAME and parent == _launch_dirs_parent() and launch_name.startswith(LAUNCH_DIR_PREFIX)
    )
    return launch_dir if is_made_here else None


def launch_dir_in_mounts(mount_args: Sequence[str]) -> str | None:
    for argument in mount_args:
        source, _, target = argument.partition(":")
        if target.endswith(f"{CONTAINER_PATH_SUFFIX}:ro"):
            return _launch_dir_of_source(source)
    return None


def remove_launch_dir(launch_dir: str) -> None:
    try:
        shutil.rmtree(launch_dir)
    except OSError as exc:
        logger.warning("Could not remove the container git directory %s: %s", launch_dir, exc)
