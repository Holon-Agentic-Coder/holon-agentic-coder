import logging
import os
import stat
import sys
import tempfile
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

_OWNER_ONLY_DIR_MODE = 0o700
_OWNER_ONLY_FILE_MODE = 0o600


def _make_private_dirs(directory: str) -> None:
    missing: list[str] = []
    current = directory
    while current and not os.path.lexists(current):
        missing.append(current)
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    for path in reversed(missing):
        try:
            os.mkdir(path, _OWNER_ONLY_DIR_MODE)
        except FileExistsError:
            continue
        os.chmod(path, _OWNER_ONLY_DIR_MODE)


def _write_private_file(path: str, content: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, _OWNER_ONLY_FILE_MODE)
    try:
        os.fchmod(fd, _OWNER_ONLY_FILE_MODE)
        handle = os.fdopen(fd, "w")
    except BaseException:
        os.close(fd)
        raise
    with handle:
        handle.write(content)


ALLOWED_PARENTS = {
    "/home",
    "/Users",
    "/tmp",
    "/var/tmp",
    "/private/var/folders",
    "/var/folders",
    os.path.expanduser("~/.holon-sandbox"),
    os.path.expanduser("~/.holon"),
}

_temp = tempfile.gettempdir()
if _temp != "/":
    ALLOWED_PARENTS.add(_temp)

ALLOWED_EXACT = {
    "/workspace",
    "/repo",
}

ALLOWED_PARENT_RESOLVED = {os.path.abspath(p) for p in ALLOWED_PARENTS} | {os.path.realpath(p) for p in ALLOWED_PARENTS}
ALLOWED_EXACT_RESOLVED = {os.path.abspath(e) for e in ALLOWED_EXACT} | {os.path.realpath(e) for e in ALLOWED_EXACT}


def _check_forbidden_root(path: str) -> None:
    abs_path = os.path.abspath(path)
    real_path = os.path.realpath(path)

    for p in (abs_path, real_path):
        if p == "/":
            raise RuntimeError(f"Refusing to perform operation on system root-level directory: {path}")

        p_allowed = False
        if p in ALLOWED_EXACT_RESOLVED:
            p_allowed = True
        else:
            for parent_p in ALLOWED_PARENT_RESOLVED:
                if p.startswith(parent_p.rstrip("/") + "/"):
                    p_allowed = True
                    break
        if not p_allowed:
            msg = f"Refusing to perform operation on system root-level directory: {path}"
            raise RuntimeError(msg)


def _handle_remove_readonly(func: Callable, path: str, *_args: Any) -> None:
    try:
        if os.path.isdir(path):
            os.chmod(path, stat.S_IWUSR | stat.S_IRUSR | stat.S_IXUSR, follow_symlinks=False)
        else:
            os.chmod(path, stat.S_IWUSR | stat.S_IRUSR, follow_symlinks=False)
    except (OSError, NotImplementedError) as err:
        logger.debug("Failed to set write permissions on %s: %s", path, err)
    func(path)


def _rmtree(path: str) -> None:
    import shutil

    shutil.rmtree(path, onexc=_handle_remove_readonly)


def _remove_dir_entry(item_path: str) -> None:
    if not os.path.islink(item_path) and os.path.isdir(item_path):
        _rmtree(item_path)
        return
    try:
        os.unlink(item_path)
    except PermissionError:
        if not os.path.islink(item_path):
            os.chmod(item_path, stat.S_IWUSR | stat.S_IRUSR)
        os.unlink(item_path)


def _list_clearable_entries(path: str, raise_on_error: bool) -> list[str] | None:
    if not os.path.isdir(path):
        return None
    try:
        _check_forbidden_root(path)
    except RuntimeError as e:
        if raise_on_error:
            raise
        print(f"Warning: {e}", file=sys.stderr)
        return None
    try:
        return os.listdir(path)
    except PermissionError as e:
        if raise_on_error:
            raise
        print(f"Warning: Failed to list directory {path}: {e}", file=sys.stderr)
        return None


def _clear_dir_contents(path: str, raise_on_error: bool = False) -> None:
    items = _list_clearable_entries(path, raise_on_error)
    if items is None:
        return
    for item in items:
        item_path = os.path.join(path, item)
        try:
            _remove_dir_entry(item_path)
        except Exception as e:
            if raise_on_error:
                raise
            print(f"Warning: Failed to remove {item_path}: {e}", file=sys.stderr)


def cleanup_target_worktree(target_worktree: str, raise_on_error: bool = False) -> None:
    if not os.path.lexists(target_worktree):
        return
    try:
        _check_forbidden_root(target_worktree)
        if os.path.ismount(target_worktree):
            _clear_dir_contents(target_worktree, raise_on_error=raise_on_error)
        elif os.path.islink(target_worktree):
            os.unlink(target_worktree)
        elif os.path.isdir(target_worktree):
            _rmtree(target_worktree)
        else:
            os.remove(target_worktree)
    except Exception as e:
        if raise_on_error:
            raise RuntimeError(f"Failed to clean up existing target worktree {target_worktree}: {e}") from e
        print(f"Warning: Failed to clean up target worktree {target_worktree}: {e}", file=sys.stderr)


cleanup_repo_dir = cleanup_target_worktree
