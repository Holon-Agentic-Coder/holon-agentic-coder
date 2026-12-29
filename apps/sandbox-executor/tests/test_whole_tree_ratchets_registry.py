from __future__ import annotations

import copy
import json
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
from sandbox_executor.flow.in_flight import AdmissionUnavailable
from sandbox_executor.flow.whole_tree_ratchets import (
    WHOLE_TREE_RATCHETS_CONFIG,
    WholeTreeRatchets,
    parse_whole_tree_ratchets,
)

from scripts import check_shallow_wrappers

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG_FILE = REPO_ROOT / WHOLE_TREE_RATCHETS_CONFIG
REQUIRED_KEYS = frozenset({"scan_roots", "ratchet_paths"})
OPTIONAL_SCHEMA_VERSION_KEY = "schema_version"
SUPPORTED_SCHEMA_VERSION = 1
RETIRED_KEY = "ratchet_files"


def _load_config() -> dict[str, Any]:
    config = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    assert isinstance(config, dict)
    return config


def _is_relative_posix(path: str) -> bool:
    pure = PurePosixPath(path)
    return bool(path) and not pure.is_absolute() and "\\" not in path and ".." not in pure.parts


def _schema_version_violations(config: dict[str, Any]) -> list[str]:
    if OPTIONAL_SCHEMA_VERSION_KEY not in config:
        return []
    version = config[OPTIONAL_SCHEMA_VERSION_KEY]
    # why: bool is an int subclass, so True would otherwise pass as schema version 1
    if isinstance(version, bool) or not isinstance(version, int) or version != SUPPORTED_SCHEMA_VERSION:
        return [f"unsupported {OPTIONAL_SCHEMA_VERSION_KEY} {version!r}"]
    return []


def _key_violations(config: dict[str, Any]) -> list[str]:
    unexpected = config.keys() - REQUIRED_KEYS - {OPTIONAL_SCHEMA_VERSION_KEY, RETIRED_KEY}
    violations = [f"missing key {key!r}" for key in sorted(REQUIRED_KEYS - config.keys())]
    violations += [f"unexpected key {key!r}" for key in sorted(unexpected)]
    if RETIRED_KEY in config:
        violations.append(f"retired key {RETIRED_KEY!r}")
    return violations + _schema_version_violations(config)


def _string_list(config: dict[str, Any], key: str) -> list[str]:
    items = config.get(key)
    if isinstance(items, list) and items and all(isinstance(item, str) for item in items):
        return items
    return []


def _scan_root_violations(roots: list[str], repo_root: Path) -> list[str]:
    violations: list[str] = []
    for root in roots:
        if not root.endswith("/"):
            violations.append(f"scan root {root!r} must end with '/'")
        if not _is_relative_posix(root):
            violations.append(f"scan root {root!r} must be a relative POSIX path")
        elif not (repo_root / root).is_dir():
            violations.append(f"scan root {root!r} is not an existing directory")
    return violations


def _ratchet_path_violations(paths: list[str], repo_root: Path) -> list[str]:
    violations: list[str] = []
    seen: set[str] = set()
    for path in paths:
        if path.endswith("/"):
            violations.append(f"ratchet path {path!r} must not end with '/'")
        if not _is_relative_posix(path):
            violations.append(f"ratchet path {path!r} must be a relative POSIX path")
        elif not (repo_root / path).is_file():
            violations.append(f"ratchet path {path!r} is not an existing file")
        if path in seen:
            violations.append(f"duplicate ratchet path {path!r}")
        seen.add(path)
    return violations


def _schema_violations(config: dict[str, Any], repo_root: Path) -> list[str]:
    violations = _key_violations(config)
    lists = {key: _string_list(config, key) for key in sorted(REQUIRED_KEYS)}
    violations += [f"{key!r} is an empty or non-string list" for key, items in lists.items() if not items]
    violations += _scan_root_violations(lists["scan_roots"], repo_root)
    return violations + _ratchet_path_violations(lists["ratchet_paths"], repo_root)


def test_config_parses_to_whole_tree_ratchets() -> None:
    config = _load_config()
    parsed = parse_whole_tree_ratchets(CONFIG_FILE.read_text(encoding="utf-8"))
    if isinstance(parsed, AdmissionUnavailable):
        pytest.fail(parsed.reason)
    assert isinstance(parsed, WholeTreeRatchets)
    assert parsed.scan_roots
    assert parsed.ratchet_paths
    assert [entry.path for entry in parsed.scan_roots] == config["scan_roots"]
    assert [entry.path for entry in parsed.ratchet_paths] == config["ratchet_paths"]


def test_config_keys_are_pinned() -> None:
    assert _key_violations(_load_config()) == []


def test_scan_roots_are_existing_directories_with_trailing_slash() -> None:
    assert _scan_root_violations(_string_list(_load_config(), "scan_roots"), REPO_ROOT) == []


def test_ratchet_paths_are_existing_unique_files() -> None:
    assert _ratchet_path_violations(_string_list(_load_config(), "ratchet_paths"), REPO_ROOT) == []


def test_config_has_no_schema_violations() -> None:
    assert _schema_violations(_load_config(), REPO_ROOT) == []


def test_shallow_wrapper_checker_and_its_scan_roots_are_registered() -> None:
    config = _load_config()
    checker = Path(check_shallow_wrappers.__file__).resolve().relative_to(REPO_ROOT).as_posix()
    assert checker in _string_list(config, "ratchet_paths")
    existing = [root for root in check_shallow_wrappers.DEFAULT_SCAN_ROOTS if root.is_dir()]
    assert existing
    registered = tuple(_string_list(config, "scan_roots"))
    unregistered = [
        root for root in existing if not f"{root.relative_to(REPO_ROOT).as_posix()}/".startswith(registered)
    ]
    assert unregistered == []


def _drop_ratchet_paths(config: dict[str, Any]) -> dict[str, Any]:
    del config["ratchet_paths"]
    return config


def _add_ratchet_files(config: dict[str, Any]) -> dict[str, Any]:
    config[RETIRED_KEY] = list(config["ratchet_paths"])
    return config


def _strip_first_scan_root_slash(config: dict[str, Any]) -> dict[str, Any]:
    config["scan_roots"][0] = config["scan_roots"][0].rstrip("/")
    return config


def _duplicate_first_ratchet_path(config: dict[str, Any]) -> dict[str, Any]:
    config["ratchet_paths"].append(config["ratchet_paths"][0])
    return config


@pytest.mark.parametrize(
    ("mutate", "expected_fragment"),
    [
        (_drop_ratchet_paths, "missing key 'ratchet_paths'"),
        (_add_ratchet_files, "retired key 'ratchet_files'"),
        (_strip_first_scan_root_slash, "must end with '/'"),
        (_duplicate_first_ratchet_path, "duplicate ratchet path"),
    ],
    ids=["missing-ratchet-paths", "retired-ratchet-files", "scan-root-without-slash", "duplicate-ratchet-path"],
)
def test_schema_violations_reject_malformed_config(
    mutate: Callable[[dict[str, Any]], dict[str, Any]], expected_fragment: str
) -> None:
    violations = _schema_violations(mutate(copy.deepcopy(_load_config())), REPO_ROOT)
    assert any(expected_fragment in violation for violation in violations), violations
