from __future__ import annotations

import ast
import json
from dataclasses import dataclass
from pathlib import Path

from sandbox_executor.intent_scope_check import ScopeEntry
from sandbox_executor.intent_scope_graph import load_module_budgets

DEFAULT_MODULE_MAX_LINES = 350
# why: mirrors the test module limit of scripts/check_module_budgets.py so launch-check admits what CI admits
TEST_MODULE_MAX_LINES = 900
MAX_SLUG_LENGTH = 32
_MINIMUM_GOAL_LENGTH = 8
_LINE_BUDGET_HEADROOM_RATIO = 0.9


@dataclass(frozen=True)
class StaticLaunchReport:
    intent_path: str
    ok: bool
    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    overlapping_files: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "intent_path": self.intent_path,
            "ok": self.ok,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "overlapping_files": list(self.overlapping_files),
        }


def _load_intent_object(intent_path: Path) -> tuple[object | None, str | None]:
    try:
        raw = intent_path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"cannot read intent file: {exc}"
    try:
        return json.loads(raw), None
    except json.JSONDecodeError as exc:
        return None, f"intent file is not valid JSON: {exc}"


def _validate_intent_schema(intent: dict[str, object]) -> list[str]:
    errors: list[str] = []
    slug = intent.get("slug")
    if not isinstance(slug, str) or not slug:
        errors.append("intent must carry a non-empty 'slug' string")
    elif len(slug) > MAX_SLUG_LENGTH:
        errors.append(f"slug exceeds {MAX_SLUG_LENGTH} characters: {len(slug)}")
    scope = intent.get("scope")
    if not isinstance(scope, list) or not scope or not all(isinstance(item, str) and item for item in scope):
        errors.append("intent 'scope' must be a non-empty list of file paths")
    if not _is_self_explaining_code_goal(intent.get("goal")):
        errors.append(f"'goal' must be a self-explaining code goal of at least {_MINIMUM_GOAL_LENGTH} characters")
    return errors


def _is_self_explaining_code_goal(goal: object) -> bool:
    return isinstance(goal, str) and len(goal.strip()) >= _MINIMUM_GOAL_LENGTH


def _resolve_relative_import_target(source_path: Path, level: int, module: str | None) -> Path:
    base = source_path.parent
    for _ in range(level - 1):
        base = base.parent
    if module:
        base = base / Path(*module.split("."))
    return base


def _relative_import_targets_missing(source_path: Path, tree: ast.Module) -> list[str]:
    missing: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or not node.level:
            continue
        target = _resolve_relative_import_target(source_path, node.level, node.module)
        if not target.with_suffix(".py").exists() and not (target / "__init__.py").exists():
            missing.append(f"{source_path}: line {node.lineno} imports missing module '{node.module or '.'}'")
    return missing


def _check_python_file(source_path: Path, max_module_lines: int) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    try:
        source = source_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [f"{source_path}: cannot read source: {exc}"], warnings
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [f"{source_path}: syntax error: {exc}"], warnings
    errors.extend(_relative_import_targets_missing(source_path, tree))
    line_count = len(source.splitlines())
    if line_count > max_module_lines:
        errors.append(f"{source_path}: {line_count} lines exceeds the {max_module_lines}-line module budget")
    elif line_count >= max_module_lines * _LINE_BUDGET_HEADROOM_RATIO:
        warnings.append(f"{source_path}: only {max_module_lines - line_count} lines of headroom under the budget")
    return errors, warnings


def _scoped_python_files(scope: list[str], repo_dir: Path) -> list[tuple[str, Path]]:
    scoped: list[tuple[str, Path]] = []
    for entry in sorted(scope):
        if not entry.endswith(".py"):
            continue
        source_path = repo_dir / entry
        if source_path.is_file():
            scoped.append((entry, source_path))
    return scoped


def _normalise_path(entry: str) -> str:
    # why: './pkg/a.py' and 'pkg/a.py' name the same file, so overlap detection must compare normalised forms
    return Path(entry).as_posix()


def is_test_module(entry: str) -> bool:
    path = _normalise_path(entry)
    parts = path.split("/")
    return path.endswith(".py") and len(parts) >= 4 and parts[0] == "apps" and parts[2] == "tests"


def _line_limit_from_budgets(entry: str, budgets: tuple[int, dict[str, int]] | None) -> int:
    source_default, overrides = budgets if budgets is not None else (DEFAULT_MODULE_MAX_LINES, {})
    fallback = TEST_MODULE_MAX_LINES if is_test_module(entry) else source_default
    return overrides.get(_normalise_path(entry), fallback)


def already_applied_new_files(scope: list[str], repo_dir: str | Path) -> tuple[str, ...]:
    repository = Path(repo_dir)
    return tuple(
        sorted(
            entry.path
            for entry in map(ScopeEntry.parse, scope)
            if entry.marked_new and (repository / entry.path).is_file()
        )
    )


def _already_applied_error(scope: list[str], repo_dir: Path) -> str | None:
    entries = [ScopeEntry.parse(entry) for entry in scope]
    if not entries or not all(entry.marked_new for entry in entries):
        return None
    existing_new = frozenset(already_applied_new_files(scope, repo_dir))
    if any(entry.path not in existing_new for entry in entries):
        return None
    return f"already_applied: {', '.join(sorted(entry.path for entry in entries))}"


def _overlapping_files(scope: list[str], open_pr_files: list[str] | None) -> tuple[str, ...]:
    if not open_pr_files:
        return ()
    open_pr_set = {_normalise_path(entry) for entry in open_pr_files}
    return tuple(sorted(entry for entry in map(_normalise_path, scope) if entry in open_pr_set))


def run_static_launch_check(
    intent_path: str | Path,
    repo_dir: str | Path,
    *,
    open_pr_files: list[str] | None = None,
    max_module_lines: int | None = None,
) -> StaticLaunchReport:
    intent_file = Path(intent_path)
    repository = Path(repo_dir)
    intent, load_error = _load_intent_object(intent_file)
    if load_error is not None:
        return StaticLaunchReport(str(intent_file), False, (load_error,), (), ())
    if not isinstance(intent, dict):
        return StaticLaunchReport(str(intent_file), False, ("intent JSON must be an object",), (), ())
    raw_scope = intent.get("scope")
    scope = [entry for entry in raw_scope if isinstance(entry, str)] if isinstance(raw_scope, list) else []
    overlap = _overlapping_files(scope, open_pr_files)
    errors = _validate_intent_schema(intent)
    if overlap:
        errors.append(f"scope files overlap open PRs: {', '.join(overlap)}")
    refusal = _already_applied_error(scope, repository)
    if refusal is not None:
        errors.append(refusal)
    warnings: list[str] = []
    budgets = load_module_budgets(str(repository)) if max_module_lines is None else None
    for entry, source_path in _scoped_python_files(scope, repository):
        limit = max_module_lines if max_module_lines is not None else _line_limit_from_budgets(entry, budgets)
        file_errors, file_warnings = _check_python_file(source_path, limit)
        errors.extend(file_errors)
        warnings.extend(file_warnings)
    return StaticLaunchReport(str(intent_file), not errors, tuple(errors), tuple(warnings), overlap)
