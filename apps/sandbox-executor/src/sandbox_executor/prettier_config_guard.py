from __future__ import annotations

import json
import re
from collections.abc import Iterable
from pathlib import Path

PRETTIER_CONFIG_FILE_NAMES: frozenset[str] = frozenset(
    {
        ".prettierrc",
        ".prettierrc.json",
        ".prettierrc.yaml",
        ".prettierrc.yml",
        ".prettierrc.json5",
        ".prettierrc.js",
        ".prettierrc.cjs",
        ".prettierrc.mjs",
        ".prettierrc.ts",
        ".prettierrc.cts",
        ".prettierrc.mts",
        ".prettierrc.toml",
        "prettier.config.js",
        "prettier.config.cjs",
        "prettier.config.mjs",
        "prettier.config.ts",
        "prettier.config.cts",
        "prettier.config.mts",
    }
)
EDITORCONFIG_FILE_NAME = ".editorconfig"
NO_CONFIG_FLAG = "--no-config"
NO_EDITORCONFIG_FLAG = "--no-editorconfig"
_PACKAGE_YAML_PRETTIER_KEY = re.compile(r"^prettier\s*:", re.MULTILINE)


def _directories_up_to_root(repo_root: str | Path, file_path: str | Path) -> list[Path]:
    root = Path(repo_root).resolve()
    candidate = Path(file_path)
    resolved_file = (candidate if candidate.is_absolute() else root / candidate).resolve()
    if not resolved_file.is_relative_to(root):
        return []
    directories = [resolved_file.parent]
    while directories[-1] != root:
        directories.append(directories[-1].parent)
    return directories


def _package_json_declares_prettier(directory: Path) -> bool:
    try:
        manifest = json.loads((directory / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(manifest, dict) and "prettier" in manifest


def _package_yaml_declares_prettier(directory: Path) -> bool:
    try:
        manifest = (directory / "package.yaml").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return False
    return _PACKAGE_YAML_PRETTIER_KEY.search(manifest) is not None


def _directory_holds_prettier_config(directory: Path) -> bool:
    if any((directory / name).is_file() for name in PRETTIER_CONFIG_FILE_NAMES):
        return True
    return _package_json_declares_prettier(directory) or _package_yaml_declares_prettier(directory)


def has_own_prettier_config(repo_root: str | Path, file_path: str | Path) -> bool:
    return any(
        _directory_holds_prettier_config(directory) for directory in _directories_up_to_root(repo_root, file_path)
    )


def has_own_editorconfig(repo_root: str | Path, file_path: str | Path) -> bool:
    return any(
        (directory / EDITORCONFIG_FILE_NAME).is_file() for directory in _directories_up_to_root(repo_root, file_path)
    )


def config_isolation_flags(repo_root: str | Path, file_path: str | Path) -> tuple[str, ...]:
    flags: list[str] = []
    if not has_own_prettier_config(repo_root, file_path):
        flags.append(NO_CONFIG_FLAG)
    if not has_own_editorconfig(repo_root, file_path):
        flags.append(NO_EDITORCONFIG_FLAG)
    return tuple(flags)


# why: Prettier applies --no-config and --no-editorconfig to a whole invocation, so files needing different flags
# why: cannot share one call.
def group_files_by_isolation_flags(repo_root: str | Path, files: Iterable[str]) -> dict[tuple[str, ...], list[str]]:
    groups: dict[tuple[str, ...], list[str]] = {}
    for file_path in files:
        groups.setdefault(config_isolation_flags(repo_root, file_path), []).append(file_path)
    return groups
