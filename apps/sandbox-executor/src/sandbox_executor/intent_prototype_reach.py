from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from sandbox_executor.intent_prototype_callers import caller_findings
from sandbox_executor.intent_prototype_findings import (
    CALLERS,
    PRIVATE_NAMES,
    TYPE_CHECKER_DODGES,
    Finding,
    added_line_findings,
)
from sandbox_executor.intent_prototype_imports import module_index
from sandbox_executor.intent_prototype_moved import MOVED_NAMES, moved_name_findings, re_exported_names
from sandbox_executor.intent_prototype_patch import PatchRefusal, PrototypeTree, build_prototype_tree
from sandbox_executor.intent_scope_check import DraftIntent

_REASONS = {
    PRIVATE_NAMES: "the change uses its private names",
    TYPE_CHECKER_DODGES: "the change works around the type checker on its names",
    CALLERS: "it calls helpers whose behaviour the change alters",
    MOVED_NAMES: "it references names the change moves out of their module through a re-export",
}


@dataclass(frozen=True)
class PrototypeReach:
    refusals: tuple[str, ...]
    warnings: tuple[str, ...]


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


def _moved_refusal_line(finding: Finding) -> str:
    return (
        f"Refused (prototype moved-names): {finding.path} is out of scope, but it references names the change "
        f"removes from their module with no re-export: {finding.name} from {finding.changed_path} "
        f"(at {finding.location}). Scope {finding.path} in; an assumption cannot waive a reference to a name "
        "its module no longer defines."
    )


def _moved_warning_line(finding: Finding) -> str:
    return (
        f"Waived (prototype moved-names): {finding.location} references {finding.name} through "
        f"{finding.changed_path}, which the change moves and keeps there only as a re-export; an assumption "
        f"names {finding.path}, so check that the reference still reaches the moved definition."
    )


def _names_referencing_file(statements: list[str], finding: Finding) -> bool:
    return any(_names_path(statement, finding.path) for statement in statements)


def _moved_pipeline(
    moved: list[Finding], tree: PrototypeTree, statements: list[str], scope_paths: set[str]
) -> tuple[list[str], list[str], list[Finding]]:
    reexports = {path: re_exported_names(patched) for path, patched in tree.files.items()}
    refused: list[str] = []
    warnings: list[str] = []
    unwaived: list[Finding] = []
    for finding in moved:
        if finding.path in scope_paths:
            continue
        if finding.name not in reexports.get(finding.changed_path, frozenset()):
            refused.append(_moved_refusal_line(finding))
        elif _names_referencing_file(statements, finding):
            warnings.append(_moved_warning_line(finding))
        else:
            unwaived.append(finding)
    return refused, warnings, unwaived


def prototype_reach(worktree: str, base: str, patch_text: str, intent: DraftIntent) -> PrototypeReach:
    tree = build_prototype_tree(worktree, base, patch_text)
    index = module_index(worktree, tree.base_sha, tree.files)
    findings = [
        *added_line_findings(tree, index),
        *caller_findings(worktree, tree, index),
        *moved_name_findings(worktree, tree, index),
    ]
    scope_paths = {entry.path for entry in intent.scope}
    statements = _assumption_statements(intent)
    moved = [finding for finding in findings if finding.check == MOVED_NAMES]
    refused_moved, moved_warnings, unwaived_moved = _moved_pipeline(moved, tree, statements, scope_paths)
    unwaived = [
        finding
        for finding in findings
        if finding.check != MOVED_NAMES and finding.module_path not in scope_paths and not _waived(finding, statements)
    ]
    return PrototypeReach(
        refusals=(
            *(_patch_refusal_line(refusal) for refusal in tree.refusals),
            *refused_moved,
            *_grouped_refusal_lines([*unwaived, *unwaived_moved]),
        ),
        warnings=tuple(moved_warnings),
    )
