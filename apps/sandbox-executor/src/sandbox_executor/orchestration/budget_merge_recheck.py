from __future__ import annotations

import json
import os
import posixpath
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, get_args

from sandbox_executor.git import GitCommandError, net_changed_paths, resolve_ref, run_git
from sandbox_executor.module_budget_guard import MODULE_BUDGET_CONFIG

DEFAULT_HYGIENE_CONFIG_PATHS = (MODULE_BUDGET_CONFIG, "holon-config/hygiene/whole_tree_ratchets.json")
RERUN_FROM_REVIEW = "review"

RecheckStatus = Literal["clean", "stale_budget", "conflict", "error"]

_CONFIG_KEYS = {"default_max_lines", "exclude", "overrides"}
_EXCLUDE_KEYS = {"path", "reason"}
_SOURCE_MODULE = re.compile(r"(?:scripts|apps/[^/]+/src)/.*\.py", re.DOTALL)


class RecheckError(RuntimeError):
    pass


class _MergeConflictError(RuntimeError):
    pass


class _BudgetConfigError(ValueError):
    pass


@dataclass(frozen=True)
class BudgetViolation:
    path: str
    lines: int
    limit: int


@dataclass(frozen=True)
class RecheckResult:
    pr_number: int | None
    head_sha: str | None
    status: RecheckStatus
    violations: tuple[BudgetViolation, ...] = ()
    rerun_from: str | None = None
    detail: str = ""


@dataclass(frozen=True)
class RecheckReport:
    changed_paths: tuple[str, ...]
    results: tuple[RecheckResult, ...]
    summary: str

    @property
    def passed(self) -> bool:
        return all(result.status == "clean" for result in self.results)


@dataclass(frozen=True)
class _ModuleBudgets:
    default_max_lines: int
    overrides: dict[str, int]
    excluded_paths: tuple[str, ...]

    def excludes(self, module: str) -> bool:
        excluded_directories = tuple(path for path in self.excluded_paths if path.endswith("/"))
        return module in self.excluded_paths or module.startswith(excluded_directories)


def _resolve_commit(repo_dir: str, ref: str) -> str:
    commit = resolve_ref(repo_dir, f"{ref.strip()}^{{commit}}")
    # why: a negated ref resolves to '^<commit>', which later git calls would not read as one commit
    if commit is None or commit.startswith("^"):
        raise RecheckError(f"cannot resolve '{ref}' to a commit")
    return commit


def changed_hygiene_paths(
    repo_dir: str,
    old_base: str,
    new_base: str,
    watched_paths: Sequence[str] = DEFAULT_HYGIENE_CONFIG_PATHS,
) -> tuple[str, ...]:
    try:
        old_commit, new_commit = _resolve_commit(repo_dir, old_base), _resolve_commit(repo_dir, new_base)
        changed = net_changed_paths(repo_dir, old_commit, new_commit, exclude=())
    except (GitCommandError, OSError, UnicodeDecodeError) as exc:
        raise RecheckError(f"cannot compare '{old_base}' with '{new_base}': {exc}") from exc
    return tuple(sorted(set(changed) & set(watched_paths)))


def _write_merged_tree(repo_dir: str, base_commit: str, head_commit: str) -> str:
    # why: git translates its merge messages, and the filter below matches the English text
    env = {**os.environ, "LC_ALL": "C"}
    merged = run_git(["merge-tree", "--write-tree", base_commit, head_commit], cwd=repo_dir, check=False, env=env)
    if merged.returncode == 1:
        # why: after an empty line git prints its messages, which also name files that merged cleanly
        printed = merged.stdout.partition("\n\n")[2].splitlines()
        messages = [message for message in printed if not message.startswith("Auto-merging ")]
        raise _MergeConflictError("; ".join(messages) or "the merge has conflicts")
    if merged.returncode != 0:
        raise RecheckError(f"git merge-tree exited with code {merged.returncode}: {merged.stderr.strip()}")
    return merged.stdout.splitlines()[0]


def _read_blob(repo_dir: str, tree: str, path: str) -> str | None:
    shown = run_git(["show", f"{tree}:{path}"], cwd=repo_dir, check=False)
    return shown.stdout if shown.returncode == 0 else None


def _parse_line_limit(name: str, value: Any) -> int:
    if type(value) is not int or value < 1:
        raise _BudgetConfigError(f"{name} must be a positive integer")
    return value


def _parse_excluded_path(entry: Any) -> str:
    if not isinstance(entry, dict) or set(entry) != _EXCLUDE_KEYS:
        raise _BudgetConfigError("each exclude entry must hold exactly the keys path, reason")
    if not all(isinstance(value, str) and value.strip() for value in entry.values()):
        raise _BudgetConfigError("each exclude entry must hold a non-blank path and reason")
    path = entry["path"]
    if path.startswith("/") or ".." in path.split("/"):
        raise _BudgetConfigError(f"exclude path {path} must be repository-relative")
    return path


def _parse_module_budgets(text: str) -> _ModuleBudgets:
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise _BudgetConfigError(f"not valid JSON: {exc}") from exc
    if not isinstance(data, dict) or set(data) != _CONFIG_KEYS:
        raise _BudgetConfigError(f"expected exactly the keys {', '.join(sorted(_CONFIG_KEYS))}")
    overrides, exclude = data["overrides"], data["exclude"]
    if not isinstance(overrides, dict) or not isinstance(exclude, list):
        raise _BudgetConfigError("overrides must be an object and exclude a list")
    return _ModuleBudgets(
        default_max_lines=_parse_line_limit("default_max_lines", data["default_max_lines"]),
        overrides={module: _parse_line_limit(f"override {module}", limit) for module, limit in overrides.items()},
        excluded_paths=tuple(_parse_excluded_path(entry) for entry in exclude),
    )


def _read_module_budgets(repo_dir: str, tree: str, config_path: str) -> _ModuleBudgets:
    text = _read_blob(repo_dir, tree, config_path)
    if text is None:
        raise RecheckError(f"the merged tree holds no readable {config_path}")
    try:
        return _parse_module_budgets(text)
    except _BudgetConfigError as exc:
        raise RecheckError(f"{config_path} in the merged tree is malformed: {exc}") from exc


def _budgeted_modules(repo_dir: str, tree: str, budgets: _ModuleBudgets) -> list[str]:
    listed = run_git(["ls-tree", "-r", "-z", "--full-tree", "--name-only", tree], cwd=repo_dir, check=False)
    if listed.returncode != 0:
        raise RecheckError(f"cannot list the merged tree: {listed.stderr.strip()}")
    modules = [path for path in listed.stdout.split("\0") if _SOURCE_MODULE.fullmatch(path)]
    return sorted(module for module in modules if not budgets.excludes(module))


def _count_module_lines(repo_dir: str, tree: str, module: str) -> int | None:
    try:
        text = _read_blob(repo_dir, tree, module)
    except UnicodeDecodeError:
        return None
    return None if text is None else len(text.splitlines())


def _measure_tree(
    repo_dir: str, tree: str, budgets: _ModuleBudgets
) -> tuple[tuple[BudgetViolation, ...], tuple[str, ...]]:
    violations: list[BudgetViolation] = []
    unreadable: list[str] = []
    for module in _budgeted_modules(repo_dir, tree, budgets):
        lines = _count_module_lines(repo_dir, tree, module)
        limit = budgets.overrides.get(module, budgets.default_max_lines)
        if lines is None:
            unreadable.append(module)
        elif lines > limit:
            violations.append(BudgetViolation(module, lines, limit))
    return tuple(violations), tuple(unreadable)


def evaluate_merged_budget(
    repo_dir: str,
    base_ref: str,
    pr_head: str,
    config_path: str = MODULE_BUDGET_CONFIG,
    pr_number: int | None = None,
) -> RecheckResult:
    head_commit = None
    try:
        head_commit = _resolve_commit(repo_dir, pr_head)
        tree = _write_merged_tree(repo_dir, _resolve_commit(repo_dir, base_ref), head_commit)
        budgets = _read_module_budgets(repo_dir, tree, config_path)
        violations, unreadable = _measure_tree(repo_dir, tree, budgets)
    except _MergeConflictError as exc:
        return RecheckResult(pr_number, head_commit, "conflict", detail=str(exc))
    except (RecheckError, OSError, UnicodeDecodeError) as exc:
        return RecheckResult(pr_number, head_commit, "error", detail=str(exc))
    detail = f"skipped unreadable modules: {', '.join(unreadable)}" if unreadable else ""
    if violations:
        return RecheckResult(pr_number, head_commit, "stale_budget", violations, RERUN_FROM_REVIEW, detail)
    return RecheckResult(pr_number, head_commit, "clean", detail=detail)


def _summarise(base_ref: str, results: Sequence[RecheckResult]) -> str:
    counts = Counter(result.status for result in results)
    tally = ", ".join(f"{counts[status]} {status}" for status in get_args(RecheckStatus))
    return f"pull requests checked against {base_ref}: {len(results)} ({tally})"


def recheck_open_prs(
    repo_dir: str,
    base_ref: str,
    pr_targets: Sequence[tuple[int, str]],
    old_base: str | None = None,
    config_path: str = MODULE_BUDGET_CONFIG,
) -> RecheckReport:
    # why: git reports changed paths in normalised form, so './custom.json' would never match one
    config_path = posixpath.normpath(config_path)
    changed: tuple[str, ...] = ()
    if old_base is not None:
        changed = changed_hygiene_paths(repo_dir, old_base, base_ref, (*DEFAULT_HYGIENE_CONFIG_PATHS, config_path))
        if not changed:
            unchanged = f"no hygiene configuration changed from {old_base} to {base_ref}; pull requests checked: 0"
            return RecheckReport((), (), unchanged)
    results = tuple(
        evaluate_merged_budget(repo_dir, base_ref, head, config_path, number) for number, head in pr_targets
    )
    return RecheckReport(changed, results, _summarise(base_ref, results))
