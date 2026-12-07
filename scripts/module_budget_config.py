from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

CONFIG_KEYS = ("default_max_lines", "exclude", "overrides")
EXCLUDE_KEYS = ("path", "reason")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class ExcludeEntry:
    # why: exclusion is for generated or vendored code only, so every entry must state its reason
    path: str
    reason: str

    def matches(self, module: str) -> bool:
        return module.startswith(self.path) if self.path.endswith("/") else module == self.path


@dataclass(frozen=True)
class BudgetConfig:
    default_max_lines: int
    exclude: tuple[ExcludeEntry, ...]
    overrides: dict[str, int]

    def limit_for(self, module: str) -> int:
        return self.overrides.get(module, self.default_max_lines)

    def is_excluded(self, module: str) -> bool:
        return any(entry.matches(module) for entry in self.exclude)


def _is_relative_path(path: str) -> bool:
    return not path.startswith("/") and ".." not in path.split("/")


def _parse_exclude_entry(index: int, entry: Any) -> ExcludeEntry:
    if not isinstance(entry, dict) or sorted(entry) != sorted(EXCLUDE_KEYS):
        raise ConfigError(f"exclude entry {index} must hold exactly the keys {', '.join(EXCLUDE_KEYS)}")
    path, reason = entry["path"], entry["reason"]
    if not (isinstance(path, str) and bool(path.strip())) or not _is_relative_path(path):
        raise ConfigError(f"exclude entry {index} path must be a repository-relative path")
    if not (isinstance(reason, str) and bool(reason.strip())):
        raise ConfigError(f"exclude entry {index} ({path}) must state a non-blank reason")
    return ExcludeEntry(path, reason)


def _parse_exclude(value: Any) -> tuple[ExcludeEntry, ...]:
    if not isinstance(value, list):
        raise ConfigError("exclude must be a list of {path, reason} objects")
    return tuple(_parse_exclude_entry(index, entry) for index, entry in enumerate(value))


def _parse_overrides(value: Any) -> dict[str, int]:
    if not isinstance(value, dict) or not all(
        isinstance(limit, int) and not isinstance(limit, bool) and limit > 0 for limit in value.values()
    ):
        raise ConfigError("overrides must map repository-relative module paths to positive integers")
    return dict(value)


def parse_config(text: str) -> BudgetConfig:
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ConfigError(f"not valid JSON: {exc}") from exc
    # why: the configuration holds exactly these three keys; anything else is rejected rather than ignored
    if not isinstance(data, dict) or sorted(data) != sorted(CONFIG_KEYS):
        raise ConfigError(f"expected exactly the keys {', '.join(CONFIG_KEYS)}")
    default_max_lines = data["default_max_lines"]
    if not (isinstance(default_max_lines, int) and not isinstance(default_max_lines, bool) and default_max_lines > 0):
        raise ConfigError("default_max_lines must be a positive integer")
    return BudgetConfig(default_max_lines, _parse_exclude(data["exclude"]), _parse_overrides(data["overrides"]))
