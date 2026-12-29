from __future__ import annotations

import ast
import os
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path

from sandbox_executor.entrypoint.base_snapshot import _merge_base
from sandbox_executor.entrypoint.contradicting_test_proof import REGULAR_FILE_MODES
from sandbox_executor.entrypoint.weakened_test_rules import (
    COLLECTION_NAMES,
    CONSTANT_RULE,
    DEFINITIONS,
    IMPORTS,
    STRUCTURE_RULE,
    Weakening,
    checking_helpers,
    facts_of,
    helper_bindings,
    is_test_definition,
    names_in,
)
from sandbox_executor.env_resolve import env_value
from sandbox_executor.git import run_git
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.out_of_touch_set_evidence import CONTRADICTING_TEST_REASON
from sandbox_executor.plan_paths import is_row_of_plan, plan_branch_of

_VIOLATION = "weakened_test_violation"
_MAX_NAMED_WEAKENINGS = 5
_MAX_DETAIL_CHARS = 160


class _UncheckableTestError(Exception):
    pass


def _scope_statements(body: Iterable[ast.AST]) -> Iterator[ast.stmt]:
    for node in body:
        if isinstance(node, ast.stmt):
            yield node
        if not isinstance(node, (*DEFINITIONS, ast.Lambda)):
            yield from _scope_statements(ast.iter_child_nodes(node))


def _stored_names(nodes: Iterable[ast.AST]) -> set[str]:
    return {
        inner.id
        for node in nodes
        for inner in ast.walk(node)
        if isinstance(inner, ast.Name) and not isinstance(inner.ctx, ast.Load)
    }


def _changed_names(statement: ast.stmt) -> set[str]:
    if isinstance(statement, DEFINITIONS):
        return {statement.name}
    if isinstance(statement, IMPORTS):
        return {(alias.asname or alias.name).split(".")[0] for alias in statement.names}
    if isinstance(statement, ast.Assign | ast.Delete):
        return names_in(statement.targets)
    if isinstance(statement, ast.AugAssign | ast.AnnAssign):
        return names_in([statement.target])
    if isinstance(statement, ast.Expr):
        return names_in([statement])
    return _stored_names(child for child in ast.iter_child_nodes(statement) if not isinstance(child, ast.stmt))


def _statements_by_name(body: Sequence[ast.stmt]) -> dict[str, list[ast.stmt]]:
    by_name: dict[str, list[ast.stmt]] = {}
    for statement in _scope_statements(body):
        for name in _changed_names(statement):
            by_name.setdefault(name, []).append(statement)
    return by_name


def _constants_among(names: set[str], by_name: dict[str, list[ast.stmt]]) -> set[str]:
    waiting = names - COLLECTION_NAMES
    constants: set[str] = set()
    while waiting:
        name = waiting.pop()
        statements = by_name.get(name, [])
        if not statements or any(isinstance(statement, (*DEFINITIONS, *IMPORTS)) for statement in statements):
            continue
        constants.add(name)
        waiting |= names_in(statements) - constants
    return constants


def _statement_facts(by_name: dict[str, list[ast.stmt]], names: Iterable[str]) -> Counter[Weakening]:
    facts: Counter[Weakening] = Counter()
    for name in names:
        for statement in by_name.get(name, []):
            facts[Weakening("module", CONSTANT_RULE, f"{name}: {ast.unparse(statement)}")] += 1
    return facts


def _test_scopes(tree: ast.Module) -> Iterator[tuple[str, Sequence[ast.stmt]]]:
    yield "", tree.body
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and is_test_definition(node):
            yield f"{node.name}.", node.body


def _definition_counts(tree: ast.Module) -> Counter[str]:
    counts: Counter[str] = Counter()
    for prefix, body in _test_scopes(tree):
        for name, statements in _statements_by_name(body).items():
            if name.startswith(("test", "Test")) or any(is_test_definition(node) for node in statements):
                counts[f"{prefix}{name}"] += len(statements)
    return counts


def _defined_again(on_main: ast.Module, repaired: ast.Module, helpers: frozenset[str]) -> list[Weakening]:
    before, after = _definition_counts(on_main), _definition_counts(repaired)
    tests = [name for name, count in before.items() if after[name] > count]
    bound_before, bound_after = helper_bindings(on_main, helpers), helper_bindings(repaired, helpers)
    # why: a class that only the repair adds may have a method with the name of a helper; it replaces nothing.
    replaced = [name for name in bound_after if name in bound_before or "." not in name]
    rebound = [name for name in replaced if bound_after[name] > bound_before[name]]
    return [Weakening(name, STRUCTURE_RULE, "") for name in (*tests, *rebound)]


def weakenings(on_main: ast.Module, repaired: ast.Module) -> list[Weakening]:
    helpers = checking_helpers(on_main)
    before, after = facts_of(on_main, helpers), facts_of(repaired, helpers)
    names_before, names_after = _statements_by_name(on_main.body), _statements_by_name(repaired.body)
    constants = _constants_among(before.names_read, names_before)
    values_before = _statement_facts(names_before, constants)
    values_after = _statement_facts(names_after, constants)
    found = [
        *(before.kept - after.kept),
        *(after.capped - before.capped),
        *_defined_again(on_main, repaired, helpers),
        *(values_before - values_after),
        *(values_after - values_before),
    ]
    return list(dict.fromkeys(found))


def widened_test_files(repo_dir: str, head_branch: str, commit: str = "HEAD") -> tuple[str, ...]:
    if not head_branch or not os.path.isdir(repo_dir):
        return ()
    plan_branch = plan_branch_of(head_branch)
    # why: rows are read at a commit, so an edit the agent makes to the plan rows in the worktree cannot hide a file.
    rows = read_merged_rows_at_ref(repo_dir, commit, "plans.jsonl")
    entries = [
        entry
        for row in rows
        if is_row_of_plan(row, plan_branch) and isinstance(row.get("scope_widening"), list)
        for entry in row["scope_widening"]
        if isinstance(entry, dict) and str(entry.get("reason") or "").endswith(CONTRADICTING_TEST_REASON)
    ]
    return tuple(dict.fromkeys(str(entry["path"]) for entry in entries if entry.get("path")))


def _source_on_main(repo_dir: str, merge_base: str, path: str) -> str | None:
    listed = run_git(["ls-tree", merge_base, "--", path], cwd=repo_dir, check=False)
    if listed.returncode != 0:
        raise _UncheckableTestError("the file on main cannot be read")
    if not listed.stdout.strip():
        return None
    shown = run_git(["show", f"{merge_base}:{path}"], cwd=repo_dir, check=False)
    if shown.returncode != 0 or not listed.stdout.startswith(REGULAR_FILE_MODES):
        raise _UncheckableTestError("the file on main cannot be read")
    return shown.stdout


def _repaired_source(repo_dir: str, path: str) -> str:
    root = Path(repo_dir).resolve()
    target = root / path
    if not os.path.lexists(target):
        raise _UncheckableTestError("the file is deleted or renamed")
    if target.resolve() != target or not target.is_file():
        raise _UncheckableTestError("the file is no longer a regular file")
    try:
        return target.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise _UncheckableTestError("the file cannot be read") from exc


def _parsed(source: str) -> ast.Module:
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError, RecursionError) as exc:
        raise _UncheckableTestError("the file cannot be parsed") from exc


def _named(weakening: Weakening) -> str:
    first_line = weakening.detail.partition("\n")[0][:_MAX_DETAIL_CHARS]
    return f"{weakening.test}: {weakening.rule}" + (f" ({first_line})" if first_line else "")


def _refusal_of_file(repo_dir: str, merge_base: str, path: str) -> str | None:
    try:
        on_main = _source_on_main(repo_dir, merge_base, path)
        if on_main is None:
            return None
        found = weakenings(_parsed(on_main), _parsed(_repaired_source(repo_dir, path)))
    except _UncheckableTestError as exc:
        return f"{path}: {exc}"
    if not found:
        return None
    more = len(found) - _MAX_NAMED_WEAKENINGS
    named = "; ".join(_named(weakening) for weakening in found[:_MAX_NAMED_WEAKENINGS])
    return f"{path}: {named}" + (f"; and {more} more" if more > 0 else "")


def weakened_test_refusal(repo_dir: str, head_branch: str, commit: str) -> str | None:
    guarded = widened_test_files(repo_dir, head_branch, commit)
    if not guarded:
        return None
    merge_base = _merge_base(repo_dir, env_value("HOLON_TARGET_BRANCH") or "main")
    if merge_base is None:
        return f"{_VIOLATION}: no merge base with main to compare {', '.join(guarded)} with"
    refusals = [refusal for path in guarded if (refusal := _refusal_of_file(repo_dir, merge_base, path))]
    if not refusals:
        return None
    return f"{_VIOLATION}: resolver weakened {len(refusals)} test file(s) compared with main: {' | '.join(refusals)}"


def widened_test_prompt_section(repo_dir: str, head_branch: str) -> str:
    guarded = widened_test_files(repo_dir, head_branch)
    if not guarded:
        return ""
    listed = "\n".join(f"- `{path}`" for path in guarded)
    return (
        "\n## Tests From Main You May Repair\n"
        f"The engine added these files to the Touch Set for one reason: {CONTRADICTING_TEST_REASON}.\n"
        f"{listed}\n"
        "Repair only their set-up, so the same checks hold for this change: fixtures, input data, imports and helper "
        "arguments. The pre-commit guard compares each file with main and refuses the whole commit when a repair "
        "removes or changes an `assert`, `raises`, `warns` or `assert...` call or the condition or loop around it; "
        "removes, renames or redefines a test function or class; removes a call of a helper that checks, or redefines "
        "that helper; changes a `parametrize` list, a decorator of a test or a constant that a check reads; adds "
        "`skip`, `skipif`, `xfail`, `importorskip` or an early `return`, or changes the condition of one; or deletes "
        "or renames the file. If a check itself is wrong for this change, leave the file alone and record the finding "
        "as `open` with that check in its `evidence`.\n"
    )
