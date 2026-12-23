#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable
from pathlib import Path

try:
    from scripts.module_budget_config import BudgetConfig, ConfigError, parse_config
    from scripts.module_budget_freeze import (
        ALLOW_CHANGE_ENV,
        NO_BASE,
        describe_change,
        freeze_messages,
        merge_base_copy,
        run_git,
    )
except ImportError:  # why: run as a script file, only scripts/ itself is on sys.path
    from module_budget_config import BudgetConfig, ConfigError, parse_config
    from module_budget_freeze import (
        ALLOW_CHANGE_ENV,
        NO_BASE,
        describe_change,
        freeze_messages,
        merge_base_copy,
        run_git,
    )

__all__ = [
    "ALLOW_CHANGE_ENV",
    "DEFAULT_CONFIG",
    "TEST_MODULE_MAX_LINES",
    "ConfigError",
    "describe_change",
    "main",
    "parse_config",
]

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_ROOT / "holon-config" / "hygiene" / "module_budgets.json"
# why: no package allowlist, so a new package is budgeted from its first commit; tests use TEST_MODULE_MAX_LINES
SOURCE_ROOTS = ("apps/*/src/**/*.py", "scripts/**/*.py")
TEST_ROOTS = ("apps/*/tests/**/*.py",)
TEST_MODULE_MAX_LINES = 900
FILESYSTEM_NOTICE = "git ls-files failed; source modules were discovered by walking the filesystem"


def is_source_module(path: str) -> bool:
    parts = path.split("/")
    if not path.endswith(".py"):
        return False
    return (parts[0] == "scripts" and len(parts) >= 2) or (len(parts) >= 4 and parts[0] == "apps" and parts[2] == "src")


def is_test_module(path: str) -> bool:
    parts = path.split("/")
    return path.endswith(".py") and len(parts) >= 4 and parts[0] == "apps" and parts[2] == "tests"


def _discovered_paths(root: Path) -> tuple[list[str], str | None]:
    listed = run_git(root, "ls-files", "-z")
    if listed is not None and listed.returncode == 0:
        return listed.stdout.split("\0"), None
    patterns = (*SOURCE_ROOTS, *TEST_ROOTS)
    return [path.relative_to(root).as_posix() for pattern in patterns for path in root.glob(pattern)], FILESYSTEM_NOTICE


def tracked_source_and_test_modules(root: Path) -> tuple[list[str], list[str], str | None]:
    paths, notice = _discovered_paths(root)
    sources = sorted({path for path in paths if is_source_module(path) and (root / path).is_file()})
    tests = sorted({path for path in paths if is_test_module(path) and (root / path).is_file()})
    return sources, tests, notice


def tracked_modules(root: Path) -> tuple[list[str], str | None]:
    sources, _, notice = tracked_source_and_test_modules(root)
    return sources, notice


def module_line_counts(root: Path, modules: Iterable[str]) -> tuple[dict[str, int], list[str]]:
    counts: dict[str, int] = {}
    errors = []
    for module in modules:
        try:
            counts[module] = len((root / module).read_text(encoding="utf-8").splitlines())
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"{module}: cannot be read as UTF-8 text ({exc})")
    return counts, errors


def limit_violations(counts: dict[str, int], config: BudgetConfig) -> list[str]:
    violations = []
    for module, lines in counts.items():
        limit = config.overrides.get(module, config.default_max_lines)
        if lines > limit:
            violations.append(
                f"{module}: {lines} lines exceeds its limit of {limit}; split the module into smaller "
                "modules - the budget is frozen and may not be changed"
            )
    return violations


def test_limit_violations(counts: dict[str, int]) -> list[str]:
    return [
        f"{module}: {lines} lines exceeds the test module limit of {TEST_MODULE_MAX_LINES}; "
        "split the test module into smaller modules"
        for module, lines in counts.items()
        if lines > TEST_MODULE_MAX_LINES
    ]


def ratchet_notices(counts: dict[str, int], config: BudgetConfig) -> list[str]:
    # why: overrides only ratchet down, so a module below its override is asked to lower it
    notices = []
    for module, limit in config.overrides.items():
        lines = counts.get(module)
        if lines is None or lines >= limit:
            continue
        if lines <= config.default_max_lines:
            notices.append(f"remove the override of {module} ({limit}): {lines} lines is within the default")
        else:
            notices.append(f"lower the override of {module} from {limit} to {lines}")
    return notices


def _override_warning(module: str, limit: int, counts: dict[str, int], config: BudgetConfig) -> list[str]:
    warnings = []
    if not is_source_module(module):
        warnings.append(f"override {module} is not a discovered source module")
    elif any(entry.matches(module) for entry in config.exclude):
        warnings.append(f"override {module} names an excluded path")
    elif module not in counts:
        warnings.append(f"override {module} names a missing module")
    if limit <= config.default_max_lines:
        warnings.append(f"override {module} ({limit}) is at or below the default of {config.default_max_lines}")
    return warnings


def override_warnings(counts: dict[str, int], config: BudgetConfig, discovered: list[str]) -> list[str]:
    warnings = [
        w for module, limit in config.overrides.items() for w in _override_warning(module, limit, counts, config)
    ]
    if list(config.overrides) != sorted(config.overrides):
        warnings.append("override keys are not sorted by path")
    for entry in config.exclude:
        if not any(entry.matches(module) for module in discovered):
            warnings.append(f"exclude entry {entry.path} matches no tracked module")
    return warnings


def _base_text(args: argparse.Namespace, root: Path, config_path: Path) -> tuple[str | None, str | None]:
    if args.base is None:
        return merge_base_copy(root, config_path)
    if args.base == NO_BASE:
        return None, None
    base_path = Path(args.base)
    if not base_path.is_file():
        return None, f"{base_path} does not exist; the freeze comparison is skipped"
    return base_path.read_text(encoding="utf-8"), None


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Check the per-module line budgets and the budget freeze.")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="Budget configuration JSON file")
    parser.add_argument(
        "--base", default=None, help="File holding the base copy of the configuration, or 'none' (default: git)"
    )
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="Repository root the source modules are under")
    return parser.parse_args(argv)


def _report(kind: str, messages: Iterable[str | None]) -> None:
    for message in messages:
        if message:
            print(f"::{kind}::module budget: {message}")


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        head_text = args.config.read_text(encoding="utf-8")
        config = parse_config(head_text)
    except (OSError, ConfigError) as exc:
        print(f"::error::module budget configuration {args.config}: {exc}")
        return 1
    discovered, discovered_tests, discovery_notice = tracked_source_and_test_modules(args.root)
    excluded = {module for module in discovered if any(entry.matches(module) for entry in config.exclude)}
    counts, read_errors = module_line_counts(args.root, (m for m in discovered if m not in excluded))
    test_counts, test_read_errors = module_line_counts(args.root, discovered_tests)
    base_text, base_notice = _base_text(args, args.root, args.config)
    freeze_errors, freeze_notices = freeze_messages(head_text, base_text, str(args.config))
    _report("warning", override_warnings(counts, config, discovered))
    _report("notice", [discovery_notice, base_notice, *freeze_notices, *ratchet_notices(counts, config)])
    errors = [
        *read_errors,
        *test_read_errors,
        *limit_violations(counts, config),
        *test_limit_violations(test_counts),
        *freeze_errors,
    ]
    _report("error", errors)
    if errors:
        return 1
    print(
        f"Module budgets passed: {len(counts)} modules (default {config.default_max_lines}, "
        f"{len(config.overrides)} overrides, {len(excluded)} excluded)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
