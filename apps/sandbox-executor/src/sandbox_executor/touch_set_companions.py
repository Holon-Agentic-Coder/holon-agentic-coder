from __future__ import annotations

from collections.abc import Sequence
from pathlib import PurePosixPath
from typing import Protocol

_GLOB_CHARS = ("*", "?", "[")
_TEST_COMPANION_NAMES = ("conftest.py", "helpers.py")


class _TouchSetEntryLike(Protocol):
    @property
    def path(self) -> str: ...


class _TouchSetLike(Protocol):
    @property
    def entries(self) -> Sequence[_TouchSetEntryLike]: ...


def _normalise_path(path: str) -> str:
    clean = path.strip().strip("`").strip().replace("\\", "/")
    while "//" in clean:
        clean = clean.replace("//", "/")
    while clean.startswith("./"):
        clean = clean[2:]
    return clean.lstrip("/")


def _is_literal_path(path: str) -> bool:
    return bool(path) and not path.endswith("/") and not any(char in path for char in _GLOB_CHARS)


def _package_companions(parts: tuple[str, ...]) -> list[str]:
    parents = parts[:-1]
    if "src" not in parents or not parts[-1].endswith(".py"):
        return []
    src_idx = len(parents) - 1 - parents[::-1].index("src")
    companions = [f"{'/'.join(parts[:end])}/__init__.py" for end in range(len(parts) - 1, src_idx + 1, -1)]
    if parts[0] == "apps" and len(parts) >= 3:
        companions.append(f"{parts[0]}/{parts[1]}/README.md")
    return companions


def _test_companions(parts: tuple[str, ...]) -> list[str]:
    parents = parts[:-1]
    if "tests" not in parents or not parts[-1].endswith(".py"):
        return []
    tests_idx = len(parents) - 1 - parents[::-1].index("tests")
    # why: root tests/conftest.py is suite-wide and must be listed explicitly rather than allowed implicitly
    if len(parents) - 1 <= tests_idx:
        return []
    directory = "/".join(parents)
    return [f"{directory}/{name}" for name in _TEST_COMPANION_NAMES]


def companion_paths_for(entry_path: str) -> tuple[str, ...]:
    normalised = _normalise_path(entry_path)
    if not _is_literal_path(normalised):
        return ()
    parts = PurePosixPath(normalised).parts
    if len(parts) < 2:
        return ()
    combined = [*_package_companions(parts), *_test_companions(parts)]
    return tuple(dict.fromkeys(path for path in combined if path != normalised))


def is_companion_of_touch_set(touch_set: _TouchSetLike, changed_path: str) -> bool:
    normalised_changed = _normalise_path(changed_path)
    if not normalised_changed:
        return False
    return any(normalised_changed in companion_paths_for(entry.path) for entry in touch_set.entries)
