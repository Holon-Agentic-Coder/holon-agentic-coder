from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from sandbox_executor.git import is_generated_path, is_metadata_path
from sandbox_executor.intent_payload_rules import scope_path
from sandbox_executor.touch_set import (
    TouchSet,
    TouchSetEntry,
    entry_matches,
    normalise_touch_path,
    parse_touch_set_section,
)

_PLAN_SCOPE_MISMATCH = "plan_intent_scope_mismatch"
PLAN_SCOPE_VIOLATION = "plan_touch_set_out_of_scope"
PLAN_TOUCH_SET_MALFORMED = "plan_touch_set_malformed"
PLAN_TOUCH_SET_MISSING = "plan_touch_set_missing"
_TOUCH_SET_HEADING_RE = re.compile(r"^##\s+touch\s+set\s*$", re.IGNORECASE)
_GLOB_CHARACTERS = frozenset("*?[")
_PROVENANCE_PREFIXES = ("plans/", "executions/", "holon-knowledge/", "intents/")
_EXPANSION_KEYS = ("scope_expansion", "scope_expansions")
_EXPANSION_HEADING_RE = re.compile(r"^##\s+scope\s+expansions?\s*$", re.IGNORECASE)
_NEXT_SECTION_RE = re.compile(r"^#{1,2}\s")
_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_ITEM_RE = re.compile(r"^(?:[-*+]|\d+[.)])\s+(?P<body>.*)$")
_BACKTICK_RE = re.compile(r"`([^`]+)`")
_PLACEHOLDER_WORDS = frozenset({"none", "n/a", "na", "nil", "no", "not"})
_PLACEHOLDER_WRAPPERS = "()[]{}<>\"'`*_~\u2018\u2019\u201c\u201d"
_PLACEHOLDER_PUNCTUATION = ".,;:"


def _is_provenance_path(path: str) -> bool:
    clean = normalise_touch_path(path)
    if not clean:
        return False
    if is_metadata_path(clean) or is_generated_path(clean):
        return True
    return any(clean == prefix.rstrip("/") or clean.startswith(prefix) for prefix in _PROVENANCE_PREFIXES)


def _is_placeholder(text: str) -> bool:
    stripped_words = text.strip(_PLACEHOLDER_WRAPPERS).split()
    if not stripped_words:
        return False
    first_word = stripped_words[0].strip(_PLACEHOLDER_WRAPPERS + _PLACEHOLDER_PUNCTUATION).lower()
    return first_word in _PLACEHOLDER_WORDS


def _iter_item_paths(item: Any) -> Iterable[str]:
    if isinstance(item, str):
        yield item
        return
    if not isinstance(item, Mapping):
        return
    if isinstance(item.get("path"), str):
        yield item["path"]
    paths = item.get("paths")
    if isinstance(paths, list):
        for candidate in paths:
            if isinstance(candidate, str):
                yield candidate


def _normalised_entries(raw_items: Iterable[Any]) -> tuple[TouchSetEntry, ...]:
    entries: list[TouchSetEntry] = []
    seen: set[str] = set()
    for item in raw_items:
        for raw in _iter_item_paths(item):
            if _is_placeholder(raw):
                continue
            clean = normalise_touch_path(scope_path(raw))
            if not clean or clean in seen:
                continue
            seen.add(clean)
            entries.append(TouchSetEntry(clean))
    return tuple(entries)


def _coerce_raw_items(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list | tuple):
        return list(value)
    return [value]


def _scope_drift(current_raw: Any, recorded_raw: Any) -> tuple[frozenset[str], frozenset[str]] | None:
    current = frozenset(entry.path for entry in _normalised_entries(_coerce_raw_items(current_raw)))
    recorded = frozenset(entry.path for entry in _normalised_entries(_coerce_raw_items(recorded_raw)))
    if current == recorded:
        return None
    return current, recorded


def _fenced_line_indices(lines: list[str]) -> set[int]:
    fenced: set[int] = set()
    fence: str | None = None
    for index, line in enumerate(lines):
        match = _FENCE_RE.match(line)
        if fence is None and match:
            fence = match.group(1)
        elif fence is not None and match and match.group(1)[0] == fence[0] and len(match.group(1)) >= len(fence):
            fenced.add(index)
            fence = None
            continue
        if fence is not None:
            fenced.add(index)
    return fenced


def _expansion_path_from_item(body: str) -> str:
    if _is_placeholder(body):
        return ""
    backticked = _BACKTICK_RE.search(body)
    if backticked:
        return backticked.group(1)
    cleaned = scope_path(body)
    return cleaned.partition(" ")[0]


def _markdown_scope_expansions(plan_content: str) -> list[str]:
    lines = plan_content.splitlines()
    fenced = _fenced_line_indices(lines)
    start = next(
        (i for i, line in enumerate(lines) if i not in fenced and _EXPANSION_HEADING_RE.match(line.strip())),
        None,
    )
    if start is None:
        return []
    raw_paths: list[str] = []
    for index, line in enumerate(lines[start + 1 :], start + 1):
        if index in fenced:
            continue
        if _NEXT_SECTION_RE.match(line):
            break
        match = _ITEM_RE.match(line)
        if not match:
            continue
        candidate = _expansion_path_from_item(match.group("body").strip())
        if candidate:
            raw_paths.append(candidate)
    return raw_paths


def _scope_expansion_entries(
    intent_data: Mapping[str, Any],
    plan_content: str,
    plan_row: Mapping[str, Any],
) -> tuple[TouchSetEntry, ...]:
    raw_items: list[Any] = []
    for source in (intent_data, plan_row):
        for key in _EXPANSION_KEYS:
            raw_items.extend(_coerce_raw_items(source.get(key)))
    raw_items.extend(_markdown_scope_expansions(plan_content))
    return _normalised_entries(raw_items)


def _plan_touch_set_paths(plan_content: str, plan_row: Mapping[str, Any]) -> list[str]:
    candidates: list[TouchSetEntry] = []
    parsed = parse_touch_set_section(plan_content)
    if parsed is not None:
        candidates.extend(parsed.entries)
    from_row = TouchSet.from_row(plan_row.get("touch_set"))
    if from_row is not None:
        candidates.extend(from_row.entries)
    paths: list[str] = []
    seen: set[str] = set()
    for entry in candidates:
        clean = normalise_touch_path(entry.path)
        if not clean or clean in seen or _is_provenance_path(clean):
            continue
        seen.add(clean)
        paths.append(clean)
    return paths


def _out_of_scope_touch_set_paths(
    intent_data: Mapping[str, Any] | None,
    plan_content: str,
    plan_row: Mapping[str, Any] | None = None,
    base_files: Collection[str] = (),
) -> list[str]:
    intent = intent_data or {}
    scope_entries = _normalised_entries(_coerce_raw_items(intent.get("scope")))
    if not scope_entries:
        return []
    expansion_entries = _scope_expansion_entries(intent, plan_content, plan_row or {})
    allowed = (*scope_entries, *expansion_entries)
    return [
        path
        for path in _plan_touch_set_paths(plan_content, plan_row or {})
        if not any(entry_matches(entry, path) for entry in allowed)
        and not (_is_plain_directory_entry(path) and _directory_fully_in_scope(path, base_files, allowed))
    ]


def _missing_touch_set_reason(plan_content: str, plan_row: Mapping[str, Any] | None = None) -> str | None:
    missing: list[str] = []
    if parse_touch_set_section(plan_content) is None:
        missing.append("lacks a '## Touch Set' section in plan markdown")
    if plan_row and TouchSet.from_row(plan_row.get("touch_set")) is None:
        missing.append("records a null or missing touch_set in plans.jsonl")
    return " and ".join(missing) if missing else None


def _missing_touch_set_failure_message(plan_branch: str, reason: str) -> str:
    return (
        f"Plan stage failed: plan {plan_branch} {reason}. "
        "Declare an explicit '## Touch Set' section listing each changed file (or '- none' when changing no files "
        "outside plans/) so plans.jsonl records a non-null touch_set."
    )


def _plan_scope_failure_message(plan_branch: str, out_of_scope: list[str]) -> str:
    joined = ", ".join(out_of_scope)
    return (
        f"Plan stage failed: plan {plan_branch} lists ## Touch Set path(s) outside intent.scope without a recorded "
        f"scope expansion: {joined}. Remove them from ## Touch Set or record an explicit scope expansion on the plan "
        "or intent."
    )


@dataclass(frozen=True)
class _TouchSetBullet:
    line: int
    body: str
    text: str


def _touch_set_heading_index(lines: list[str], fenced: set[int]) -> int | None:
    return next(
        (
            index
            for index, line in enumerate(lines)
            if index not in fenced and _TOUCH_SET_HEADING_RE.match(line.strip())
        ),
        None,
    )


def _touch_set_bullets(plan_content: str) -> list[_TouchSetBullet]:
    lines = plan_content.splitlines()
    fenced = _fenced_line_indices(lines)
    start = _touch_set_heading_index(lines, fenced)
    if start is None:
        return []
    bullets: list[_TouchSetBullet] = []
    in_top_item = False
    for index, line in enumerate(lines[start + 1 :], start + 1):
        if index in fenced:
            in_top_item = False
            continue
        if _NEXT_SECTION_RE.match(line):
            break
        match = _ITEM_RE.match(line)
        if match:
            bullets.append(_TouchSetBullet(index + 1, match.group("body").strip(), line.strip()))
        in_top_item = bool(match) or (in_top_item and line.startswith("  ") and not _ITEM_RE.match(line.strip()))
        if in_top_item and not match:
            continuation = line.strip()
            bullet = bullets[-1]
            bullets[-1] = replace(bullet, body=f"{bullet.body} {continuation}", text=f"{bullet.text} {continuation}")
    return bullets


def _is_well_formed_bullet(body: str) -> bool:
    if _is_placeholder(body) or _BACKTICK_RE.match(body):
        return True
    return len(body.split()) == 1 and "`" not in body


def _malformed_touch_set_bullets(plan_content: str) -> list[tuple[int, str]]:
    return [
        (bullet.line, bullet.text)
        for bullet in _touch_set_bullets(plan_content)
        if not _is_well_formed_bullet(bullet.body)
    ]


def _bullet_path(body: str) -> str:
    backticked = _BACKTICK_RE.search(body)
    return normalise_touch_path(backticked.group(1) if backticked else body.partition(" ")[0])


def _abbreviated_base_files(path: str, base_files: Collection[str]) -> list[str]:
    # why: a folder or glob entry is never a repository file name, so it cannot abbreviate one
    if path in base_files or path.endswith("/") or _GLOB_CHARACTERS.intersection(path):
        return []
    suffix = f"/{path}"
    return sorted(base_file for base_file in base_files if base_file.endswith(suffix))


def _is_plain_directory_entry(path: str) -> bool:
    return path.endswith("/") and not _GLOB_CHARACTERS.intersection(path)


def _base_files_under(path: str, base_files: Collection[str]) -> list[str]:
    return sorted(base_file for base_file in base_files if base_file.startswith(path))


def _directory_fully_in_scope(path: str, base_files: Collection[str], allowed: tuple[TouchSetEntry, ...]) -> bool:
    under_entry = _base_files_under(path, base_files)
    # why: an empty base listing proves nothing about what sits under the entry, so the refusal stands
    return bool(under_entry) and all(
        any(entry_matches(entry, base_file) for entry in allowed) for base_file in under_entry
    )


def _short_touch_set_paths(
    plan_content: str, out_of_scope: Iterable[str], base_files: Collection[str]
) -> list[tuple[int | None, str, list[str]]]:
    bullet_lines: dict[str, int] = {}
    for bullet in _touch_set_bullets(plan_content):
        bullet_lines.setdefault(_bullet_path(bullet.body), bullet.line)
    short_paths: list[tuple[int | None, str, list[str]]] = []
    for path in out_of_scope:
        if full_paths := _abbreviated_base_files(path, base_files):
            short_paths.append((bullet_lines.get(path), path, full_paths))
    return short_paths


def _malformed_touch_set_payload(
    malformed: list[tuple[int, str]], short_paths: list[tuple[int | None, str, list[str]]]
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = [{"line": line, "text": text} for line, text in malformed]
    entries.extend({"line": line, "text": path, "full_paths": full_paths} for line, path, full_paths in short_paths)
    return entries


def _short_path_entry(line: int | None, path: str, full_paths: list[str]) -> str:
    location = f"line {line}" if line is not None else "plan row touch_set"
    return f"{location}: {path} (full repository-relative path: {', '.join(full_paths)})"


def _touch_set_format_failure_message(
    plan_branch: str, malformed: list[tuple[int, str]], short_paths: list[tuple[int | None, str, list[str]]]
) -> str:
    entries = [f"line {line}: {text}" for line, text in malformed]
    entries.extend(_short_path_entry(*short_path) for short_path in short_paths)
    return (
        f"Plan stage failed: plan {plan_branch} has malformed ## Touch Set bullet(s): {'; '.join(entries)}. "
        "## Touch Set holds only top-level bullets that start with a backticked full repository-relative path of a "
        "file the plan changes; prose such as files checked but left unchanged belongs in step text, and changed files "
        "outside intent.scope are recorded as a scope expansion under the ## Scope Expansion section."
    )
