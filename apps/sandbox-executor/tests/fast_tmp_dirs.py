import os
import threading
from collections.abc import Callable
from pathlib import Path

import _pytest.tmpdir
from _pytest.pathlib import parse_num

MAX_ATTEMPTS = 10

PRIVATE_ROOT_NAME = "isolated"


def next_free_number(names: set[str], prefix: str) -> int:
    suffixes = (name[len(prefix) :] for name in names if name.startswith(prefix))
    return max(map(parse_num, suffixes), default=-1) + 1


class NumberedDirAllocator:
    def __init__(self) -> None:
        self._next: dict[tuple[Path, str], int] = {}
        self._listings: dict[Path, set[str]] = {}
        self._lock = threading.Lock()

    def _rescan(self, root: Path) -> set[str]:
        names = {entry.name for entry in os.scandir(root)}
        self._listings[root] = names
        return names

    def _first_free(self, root: Path, prefix: str) -> int:
        names = self._listings.get(root)
        if names is None:
            names = self._rescan(root)
        number = 0
        while f"{prefix}{number}" in names:
            number += 1
        return number

    def __call__(self, root: Path, prefix: str, mode: int = 0o700) -> Path:
        root = Path(root)
        key = (root, prefix)
        with self._lock:
            number = self._next.get(key)
            if number is None:
                number = self._first_free(root, prefix)
            for _attempt in range(MAX_ATTEMPTS):
                path = root / f"{prefix}{number}"
                try:
                    os.mkdir(path, mode)
                except FileExistsError:
                    number = max(number + 1, next_free_number(self._rescan(root), prefix))
                    continue
                self._next[key] = number + 1
                self._listings[root].add(path.name)
                return path
        raise OSError(f"could not create numbered dir with prefix {prefix} in {root} after {MAX_ATTEMPTS} tries")


def install_fast_numbered_dirs() -> Callable[[], None]:
    # why: pytest 9.2+ removed make_numbered_dir and caches counters in TempPathFactory._make_counted_dir.
    if not hasattr(_pytest.tmpdir, "make_numbered_dir"):
        return lambda: None
    original = _pytest.tmpdir.make_numbered_dir
    _pytest.tmpdir.make_numbered_dir = NumberedDirAllocator()

    def restore() -> None:
        _pytest.tmpdir.make_numbered_dir = original

    return restore


class PrivateTestDirs:
    def __init__(self, allocate: NumberedDirAllocator | None = None) -> None:
        self._allocate = allocate or NumberedDirAllocator()
        self._roots: set[Path] = set()

    def new(self, base_temp: Path) -> Path:
        root = Path(base_temp) / PRIVATE_ROOT_NAME
        if root not in self._roots:
            root.mkdir(mode=0o700, exist_ok=True)
            self._roots.add(root)
        return self._allocate(root, "t")


PRIVATE_TEST_DIRS = PrivateTestDirs()
