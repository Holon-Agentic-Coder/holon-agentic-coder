from __future__ import annotations

import ast
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from sandbox_executor.intent_payload_rules import check_intent_payload
from sandbox_executor.intent_scope_graph import (
    MIN_MODULE_HEADROOM,
    TEST_FILE_WARN_LINES,
    build_module_index,
    co_changed,
    import_time_callers,
    imported_modules,
    imported_sources,
    importing_tests,
    is_self_doc_guard_test,
    is_test_path,
    line_count,
    load_module_budgets,
    module_name,
    parse_python_trees,
    private_symbol_importers,
    python_files,
    reexporting_init,
    rule_companions,
)

_NEW_PREFIX_RE = re.compile(r"^new:\s*", re.IGNORECASE)
_NEW_SUFFIX_RE = re.compile(r"\s+\(new\)$", re.IGNORECASE)
MAX_IMPORTING_TEST_PROPOSALS = 10
_REASON_REEXPORT = "package __init__.py re-exports listed module"
_REASON_IMPORT_TIME_CALLER = "module-level import-time caller of listed module"
_REASON_PRIVATE_IMPORTER = "imports private symbol from listed module"
_REASON_LISTED_TEST_IMPORT = "listed test imports this module"
_REASON_TEST_IMPORTS_MODULE = "test imports listed module"
_REASON_COMMENT_GUARD = "repository self-doc comment guard test"
_COMMENT_GUARD_SUFFIXES = frozenset({".yml", ".yaml", ".sh"})
_COMMENT_GUARD_NAME_PREFIXES = ("Makefile", "Dockerfile")


@dataclass(frozen=True)
class ScopeEntry:
    path: str
    marked_new: bool

    @classmethod
    def parse(cls, raw: str) -> ScopeEntry:
        text = raw.strip()
        stripped = _NEW_SUFFIX_RE.sub("", _NEW_PREFIX_RE.sub("", text)).strip()
        return cls(path=stripped.removeprefix("./"), marked_new=stripped != text)


@dataclass(frozen=True)
class DraftIntent:
    scope: list[ScopeEntry]
    acceptance_criteria: list[str]
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Proposal:
    path: str
    reason: str
    source: str


@dataclass(frozen=True)
class IntentScopeReport:
    missing: list[str]
    proposed: list[Proposal]
    warnings: list[str]
    violations: list[str] = field(default_factory=list)

    @property
    def has_proposals(self) -> bool:
        return bool(self.proposed)


def load_intent(path: str) -> DraftIntent:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read intent file {path}: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("scope"), list):
        raise ValueError(f"intent file {path} has no 'scope' list")
    criteria = payload.get("acceptance_criteria") or []
    if not isinstance(criteria, list):
        raise ValueError(f"intent file {path} has an 'acceptance_criteria' value that is not a list")
    scope = [ScopeEntry.parse(str(entry)) for entry in payload["scope"] if str(entry).strip()]
    return DraftIntent(scope=scope, acceptance_criteria=[str(item) for item in criteria], payload=payload)


def _exists(worktree: str, path: str) -> bool:
    return not PurePosixPath(path).is_absolute() and Path(worktree, path).exists()


def _test_proposals(worktree: str, test_path: str, index: dict[str, str]) -> list[Proposal]:
    sources = imported_sources(index, imported_modules(worktree, test_path))
    return [Proposal(source, _REASON_LISTED_TEST_IMPORT, test_path) for source in sources]


def _source_proposals(
    worktree: str,
    path: str,
    test_imports: dict[str, set[str]],
    source_trees: dict[str, ast.Module],
) -> list[Proposal]:
    module = module_name(path)
    if module is None:
        return []
    proposals: list[Proposal] = []
    init = reexporting_init(worktree, path)
    if init:
        proposals.append(Proposal(init, _REASON_REEXPORT, path))
    proposals += [
        Proposal(caller, _REASON_IMPORT_TIME_CALLER, path) for caller in import_time_callers(source_trees, module, path)
    ]
    proposals += [
        Proposal(importer, _REASON_PRIVATE_IMPORTER, path)
        for importer in private_symbol_importers(source_trees, module, path)
    ]
    proposals += [Proposal(test, _REASON_TEST_IMPORTS_MODULE, path) for test in importing_tests(test_imports, module)]
    return proposals


def _import_proposals(worktree: str, existing: list[str]) -> list[Proposal]:
    listed_python = [path for path in existing if path.endswith(".py")]
    if not listed_python:
        return []
    files = python_files(worktree)
    index = build_module_index(files)
    test_imports = {path: imported_modules(worktree, path) for path in files if is_test_path(path)}
    has_listed_source = any(not is_test_path(path) for path in listed_python)
    source_trees = (
        parse_python_trees(worktree, [path for path in files if not is_test_path(path)]) if has_listed_source else {}
    )
    proposals: list[Proposal] = []
    for path in listed_python:
        if is_test_path(path):
            proposals += _test_proposals(worktree, path, index)
        else:
            proposals += _source_proposals(worktree, path, test_imports, source_trees)
    return proposals


def _rule_proposals(worktree: str, listed: list[str]) -> list[Proposal]:
    proposals: list[Proposal] = []
    for path in listed:
        for companion, reason in rule_companions(path):
            if _exists(worktree, companion):
                proposals.append(Proposal(companion, reason, path))
    return proposals


def _triggers_comment_guard(path: str) -> bool:
    pure = PurePosixPath(path)
    suffix = pure.suffix.lower()
    if suffix in _COMMENT_GUARD_SUFFIXES or pure.name.startswith(_COMMENT_GUARD_NAME_PREFIXES):
        return True
    return suffix == ".py" and "scripts" in pure.parts[:-1]


def _comment_guard_proposals(worktree: str, listed: list[str]) -> list[Proposal]:
    triggers = [path for path in listed if _triggers_comment_guard(path)]
    if not triggers:
        return []
    guards = [path for path in python_files(worktree) if is_self_doc_guard_test(path)]
    return [Proposal(guard, _REASON_COMMENT_GUARD, triggers[0]) for guard in guards]


def _co_change_proposals(worktree: str, listed: list[str]) -> list[Proposal]:
    partners = co_changed(worktree, listed)
    return [Proposal(path, f"co-changed {count}x with {source}", source) for path, (count, source) in partners.items()]


def _proposal_tier(proposal: Proposal) -> int:
    reason = proposal.reason
    if reason in {_REASON_IMPORT_TIME_CALLER, _REASON_PRIVATE_IMPORTER}:
        return 1
    if reason == _REASON_LISTED_TEST_IMPORT or reason.startswith("co-changed "):
        return 2
    if reason == _REASON_TEST_IMPORTS_MODULE:
        return 3
    return 0


def _rank_and_cap(proposals: Iterable[Proposal], in_scope: set[str]) -> tuple[list[Proposal], list[str]]:
    unique: dict[str, Proposal] = {}
    for proposal in proposals:
        if proposal.path not in in_scope:
            unique.setdefault(proposal.path, proposal)
    ranked = sorted(unique.values(), key=lambda item: (_proposal_tier(item), item.path))
    high_signal = [item for item in ranked if item.reason != _REASON_TEST_IMPORTS_MODULE]
    low_signal = [item for item in ranked if item.reason == _REASON_TEST_IMPORTS_MODULE]
    if len(low_signal) <= MAX_IMPORTING_TEST_PROPOSALS:
        return high_signal + low_signal, []
    omitted = len(low_signal) - MAX_IMPORTING_TEST_PROPOSALS
    warning = (
        f"truncated {omitted} additional '{_REASON_TEST_IMPORTS_MODULE}' proposal(s) "
        f"beyond cap of {MAX_IMPORTING_TEST_PROPOSALS} "
        f"(showing {MAX_IMPORTING_TEST_PROPOSALS} of {len(low_signal)})"
    )
    return high_signal + low_signal[:MAX_IMPORTING_TEST_PROPOSALS], [warning]


def _mentions(text: str, path: str) -> bool:
    pure = PurePosixPath(path)
    names = {path, pure.name, pure.stem, module_name(path) or ""} - {""}
    return any(re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text) for name in names)


def _criteria_warnings(intent: DraftIntent) -> list[str]:
    text = "\n".join(intent.acceptance_criteria)
    return [
        f"{entry.path}: no acceptance criterion names it by path, file name or module name"
        for entry in intent.scope
        if not _mentions(text, entry.path)
    ]


def _headroom_warnings(worktree: str, existing: list[str]) -> list[str]:
    budgets = load_module_budgets(worktree)
    warnings: list[str] = []
    for path in sorted({entry for entry in existing if entry.endswith(".py")}):
        lines = line_count(worktree, path)
        if lines is None:
            continue
        if is_test_path(path):
            if lines >= TEST_FILE_WARN_LINES:
                warnings.append(
                    f"{path}: {lines} lines (near the 1,000-line test cap); "
                    "consider splitting cohesive test helpers or modules upfront"
                )
        elif budgets is not None:
            default_max_lines, overrides = budgets
            cap = overrides.get(path, default_max_lines)
            headroom = cap - lines
            if headroom < MIN_MODULE_HEADROOM:
                warnings.append(
                    f"{path}: {lines}/{cap} lines ({headroom} lines headroom, < {MIN_MODULE_HEADROOM}); "
                    "consider declaring cohesive (new) sibling helper modules upfront"
                )
    return warnings


def check_intent_scope(intent: DraftIntent, worktree: str) -> IntentScopeReport:
    listed = [entry.path for entry in intent.scope]
    existing = [path for path in listed if _exists(worktree, path)]
    missing = sorted({entry.path for entry in intent.scope if not entry.marked_new and entry.path not in existing})
    candidates = [
        *_rule_proposals(worktree, listed),
        *_comment_guard_proposals(worktree, listed),
        *_import_proposals(worktree, existing),
        *_co_change_proposals(worktree, listed),
    ]
    proposed, cap_warnings = _rank_and_cap(candidates, set(listed))
    payload = intent.payload or {"scope": listed, "acceptance_criteria": intent.acceptance_criteria}
    findings = check_intent_payload(payload, worktree)
    return IntentScopeReport(
        missing=missing,
        proposed=proposed,
        warnings=[
            *_criteria_warnings(intent),
            *findings.warnings,
            *_headroom_warnings(worktree, existing),
            *cap_warnings,
        ],
        violations=findings.violations,
    )


def _section(title: str, lines: list[str]) -> list[str]:
    return [f"{title}:", *(f"  - {line}" for line in lines or ["none"])]


def render_text(report: IntentScopeReport) -> str:
    proposed = [f"{item.path} ({item.reason}; from {item.source})" for item in report.proposed]
    lines = [
        *(_section("Violations", report.violations) if report.violations else []),
        *_section("Missing", report.missing),
        *_section("Proposed companions", proposed),
        *_section("Warnings", report.warnings),
        f"{len(report.proposed)} proposal(s).",
    ]
    return "\n".join(lines)


def to_json(report: IntentScopeReport) -> dict[str, Any]:
    data: dict[str, Any] = {
        "missing": list(report.missing),
        "proposed": [{"path": item.path, "reason": item.reason, "source": item.source} for item in report.proposed],
        "warnings": list(report.warnings),
    }
    if report.violations:
        data["violations"] = list(report.violations)
    return data
