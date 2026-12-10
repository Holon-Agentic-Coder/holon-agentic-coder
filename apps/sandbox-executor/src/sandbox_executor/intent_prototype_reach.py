from __future__ import annotations

import re
from collections.abc import Iterable

from sandbox_executor.intent_prototype_callers import caller_findings
from sandbox_executor.intent_prototype_findings import (
    CALLERS,
    PRIVATE_NAMES,
    TYPE_CHECKER_DODGES,
    Finding,
    added_line_findings,
)
from sandbox_executor.intent_prototype_imports import module_index
from sandbox_executor.intent_prototype_patch import PatchRefusal, build_prototype_tree
from sandbox_executor.intent_scope_check import DraftIntent

_REASONS = {
    PRIVATE_NAMES: "the change uses its private names",
    TYPE_CHECKER_DODGES: "the change works around the type checker on its names",
    CALLERS: "it calls helpers whose behaviour the change alters",
}


def _assumption_statements(intent: DraftIntent) -> list[str]:
    assumptions = intent.payload.get("assumptions")
    statements: list[str] = []
    for item in assumptions if isinstance(assumptions, list) else []:
        if isinstance(item, dict):
            statements.append(str(item.get("statement", "")))
        elif isinstance(item, str):
            statements.append(item)
    return statements


def _names_path(statement: str, path: str) -> bool:
    return re.search(rf"(?:^|(?<=[\s`'\"(])){re.escape(path)}(?![\w/-]|\.\w)", statement) is not None


def _names_word(statement: str, word: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(word)}(?!\w)", statement) is not None


def _names_changed_helper(statement: str, finding: Finding) -> bool:
    helper = finding.name.rpartition(".")[2]
    return finding.check == CALLERS and _names_path(statement, finding.changed_path) and _names_word(statement, helper)


def _waived(finding: Finding, statements: list[str]) -> bool:
    for statement in statements:
        if _names_path(statement, finding.module_path) or _names_changed_helper(statement, finding):
            return True
    return False


def _refusal_line(check: str, module_path: str, findings: list[Finding]) -> str:
    names = ", ".join(sorted({finding.name for finding in findings}))
    first = min(findings, key=lambda finding: (finding.path, finding.line))
    return (
        f"Refused (prototype {check}): {module_path} is out of scope, but {_REASONS[check]}: {names} "
        f"(at {first.location}). Scope it in, or name {module_path} in an intent assumption with the reason it is "
        "unaffected."
    )


def _grouped_refusal_lines(findings: Iterable[Finding]) -> list[str]:
    groups: dict[tuple[str, str], list[Finding]] = {}
    for finding in findings:
        groups.setdefault((finding.check, finding.module_path), []).append(finding)
    return [_refusal_line(check, module_path, groups[(check, module_path)]) for check, module_path in sorted(groups)]


def _patch_refusal_line(refusal: PatchRefusal) -> str:
    return (
        f"Refused (prototype patch): {refusal.path} cannot be read at --base: {refusal.reason} "
        f"(at {refusal.path}:{refusal.line}). Fix the prototype diff so it applies at --base."
    )


def prototype_reach_refusals(worktree: str, base: str, patch_text: str, intent: DraftIntent) -> list[str]:
    tree = build_prototype_tree(worktree, base, patch_text)
    index = module_index(worktree, tree.base_sha, tree.files)
    findings = [*added_line_findings(tree, index), *caller_findings(worktree, tree, index)]
    scope_paths = {entry.path for entry in intent.scope}
    statements = _assumption_statements(intent)
    unwaived = [
        finding for finding in findings if finding.module_path not in scope_paths and not _waived(finding, statements)
    ]
    return [*(_patch_refusal_line(refusal) for refusal in tree.refusals), *_grouped_refusal_lines(unwaived)]
