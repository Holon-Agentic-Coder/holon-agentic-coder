import contextlib
import os
import shutil
import tempfile
from collections.abc import Iterator

MEMORY_ROOT = "/dev/shm"
MOUNT_TABLE = "/proc/self/mounts"
MIN_FREE_BYTES = 16 * 1024 * 1024


def memory_backed(root: str, mounts: str = MOUNT_TABLE) -> bool:
    try:
        with open(mounts, encoding="utf-8") as handle:
            entries = [line.split() for line in handle]
        free = os.statvfs(root)
    except OSError:
        return False
    is_tmpfs = any(len(fields) >= 3 and fields[1] == root and fields[2] == "tmpfs" for fields in entries)
    return is_tmpfs and os.access(root, os.W_OK) and free.f_bavail * free.f_frsize >= MIN_FREE_BYTES


@contextlib.contextmanager
def fast_home(fallback: str | None = None, root: str = MEMORY_ROOT, mounts: str = MOUNT_TABLE) -> Iterator[str]:
    parent = root if memory_backed(root, mounts) else fallback
    home = tempfile.mkdtemp(prefix="holon-test-home-", dir=parent)
    try:
        yield home
    finally:
        shutil.rmtree(home, ignore_errors=True)
