from __future__ import annotations

import ast
import os
from pathlib import Path

from sandbox_executor.entrypoint.base_snapshot import _merge_base
from sandbox_executor.entrypoint.contradicting_test_proof import REGULAR_FILE_MODES
from sandbox_executor.entrypoint.weakened_test_rules import Weakening, weakenings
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
        "removes, renames or redefines a test function or class; changes a `parametrize` list, a decorator of a test "
        "or a constant that a check reads; adds `skip`, `skipif`, `xfail`, `importorskip` or an early `return`; or "
        "deletes or renames the file. If a check itself is wrong for this change, leave the file alone and record the "
        "finding as `open` with that check in its `evidence`.\n"
    )
