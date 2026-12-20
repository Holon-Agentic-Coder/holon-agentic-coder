from __future__ import annotations

import os
import random
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

RANDOM_SEED_ENV_VAR = "HOLON_PYTEST_RANDOM_SEED"
ACTIVE_SEED_KEY = pytest.StashKey[str]()
IGNORED_ENV_KEYS = frozenset({"PYTEST_CURRENT_TEST"})
LAYERED_CONFIG_ENV_PREFIXES = ("HOLON_",)
LAYERED_CONFIG_ENV_KEYS = frozenset({"GITHUB_TOKEN"})
_MISSING = object()


@dataclass(frozen=True)
class SharedStateSnapshot:
    cwd: str | None
    env: dict[str, str]
    git_config_path: str | None
    git_config_text: str | None
    attributes: tuple[tuple[object, str, object], ...]


def parse_random_seed(raw: str | None) -> int | str | None:
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        return int(stripped)
    except ValueError:
        return stripped


def shuffle_collected_items(config: pytest.Config, items: list[pytest.Item]) -> int | str | None:
    seed = parse_random_seed(os.environ.get(RANDOM_SEED_ENV_VAR))
    if seed is None:
        return None
    random.Random(seed).shuffle(items)
    config.stash[ACTIVE_SEED_KEY] = str(seed)
    return seed


def _read_optional_text(path: str | None) -> str | None:
    if not path:
        return None
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError:
        return None


def _attribute_label(target: object, name: str) -> str:
    owner = getattr(target, "__name__", type(target).__name__)
    return f"{owner}.{name}"


def _safe_getcwd() -> str | None:
    try:
        return os.getcwd()
    except FileNotFoundError:
        return None


def capture_shared_state(tracked_attributes: Sequence[tuple[object, str]] = ()) -> SharedStateSnapshot:
    git_config_path = os.environ.get("GIT_CONFIG_GLOBAL")
    return SharedStateSnapshot(
        cwd=_safe_getcwd(),
        env={key: value for key, value in os.environ.items() if key not in IGNORED_ENV_KEYS},
        git_config_path=git_config_path,
        git_config_text=_read_optional_text(git_config_path),
        attributes=tuple((target, name, getattr(target, name, _MISSING)) for target, name in tracked_attributes),
    )


def _is_ignored_leak_key(
    key: str,
    ignored_env_keys: frozenset[str],
    ignored_env_prefixes: tuple[str, ...],
) -> bool:
    return key in ignored_env_keys or key.startswith(ignored_env_prefixes)


def _find_env_leaks(
    before: dict[str, str],
    after: dict[str, str],
    ignored_env_keys: frozenset[str] = frozenset(),
    ignored_env_prefixes: tuple[str, ...] = (),
) -> list[str]:
    leaks: list[str] = []
    for key in sorted(after.keys() - before.keys()):
        if not _is_ignored_leak_key(key, ignored_env_keys, ignored_env_prefixes):
            leaks.append(f"env added: {key}")
    for key in sorted(before.keys() - after.keys()):
        if not _is_ignored_leak_key(key, ignored_env_keys, ignored_env_prefixes):
            leaks.append(f"env removed: {key}")
    for key in sorted(before.keys() & after.keys()):
        if before[key] != after[key] and not _is_ignored_leak_key(key, ignored_env_keys, ignored_env_prefixes):
            leaks.append(f"env modified: {key}")
    return leaks


def _find_attribute_leaks(
    before: tuple[tuple[object, str, object], ...],
    after: tuple[tuple[object, str, object], ...],
) -> list[str]:
    leaks: list[str] = []
    after_by_id = {(id(target), name): value for target, name, value in after}
    for target, name, before_value in before:
        after_value = after_by_id.get((id(target), name), _MISSING)
        if before_value is _MISSING and after_value is _MISSING:
            continue
        if before_value is _MISSING or after_value is _MISSING or before_value != after_value:
            leaks.append(f"attribute modified: {_attribute_label(target, name)}")
    return leaks


def find_state_leaks(
    before: SharedStateSnapshot,
    after: SharedStateSnapshot,
    ignored_env_keys: frozenset[str] = frozenset(),
    ignored_env_prefixes: tuple[str, ...] = (),
) -> list[str]:
    leaks: list[str] = []
    if before.cwd != after.cwd:
        leaks.append(f"cwd changed from {before.cwd!r} to {after.cwd!r}")
    leaks.extend(_find_env_leaks(before.env, after.env, ignored_env_keys, ignored_env_prefixes))
    if before.git_config_path is not None and before.git_config_text != after.git_config_text:
        leaks.append(f"git config modified: {before.git_config_path}")
    leaks.extend(_find_attribute_leaks(before.attributes, after.attributes))
    return leaks


def restore_shared_state(snapshot: SharedStateSnapshot) -> None:
    if snapshot.cwd is not None and _safe_getcwd() != snapshot.cwd and os.path.isdir(snapshot.cwd):
        os.chdir(snapshot.cwd)
    for key in list(os.environ):
        if key not in IGNORED_ENV_KEYS and key not in snapshot.env:
            del os.environ[key]
    for key, value in snapshot.env.items():
        if os.environ.get(key) != value:
            os.environ[key] = value
    if (
        snapshot.git_config_path is not None
        and snapshot.git_config_text is not None
        and _read_optional_text(snapshot.git_config_path) != snapshot.git_config_text
    ):
        Path(snapshot.git_config_path).write_text(snapshot.git_config_text, encoding="utf-8")
    for target, name, value in snapshot.attributes:
        if value is _MISSING:
            if hasattr(target, name):
                delattr(target, name)
        else:
            setattr(target, name, value)


def isolate_serial_state(
    tracked_attributes: Sequence[tuple[object, str]] = (),
    ignored_env_keys: frozenset[str] = frozenset(),
    ignored_env_prefixes: tuple[str, ...] = (),
) -> Iterator[None]:
    before = capture_shared_state(tracked_attributes)
    leaks: list[str] = []
    try:
        yield
    finally:
        try:
            after = capture_shared_state(tracked_attributes)
            leaks = find_state_leaks(before, after, ignored_env_keys, ignored_env_prefixes)
        finally:
            restore_shared_state(before)
    if leaks:
        pytest.fail("Test leaked shared state: " + "; ".join(leaks), pytrace=False)


def isolate_conftest_serial_state() -> Iterator[None]:
    # why: isolated_layered_config + monkeypatch.undo() reshuffle HOLON_*/GITHUB_TOKEN; restore still reverts them.
    yield from isolate_serial_state(
        ignored_env_keys=LAYERED_CONFIG_ENV_KEYS,
        ignored_env_prefixes=LAYERED_CONFIG_ENV_PREFIXES,
    )
