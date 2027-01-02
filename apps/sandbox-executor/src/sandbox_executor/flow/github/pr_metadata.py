from __future__ import annotations

import re
from typing import Any

from sandbox_executor.flow.github.pr_body_limit import FILES_IN_SCOPE_HEADING, file_list_within_body_limit
from sandbox_executor.flow.github.pr_links import PullRequestLinks, link_lines
from sandbox_executor.knowledge.records import validated_work_item

CONVENTIONAL_PREFIXES: dict[str, str] = {
    "feature": "feat",
    "feat": "feat",
    "fix": "fix",
    "bugfix": "fix",
    "bug": "fix",
    "refactor": "refactor",
    "refactoring": "refactor",
    "documentation": "docs",
    "doc": "docs",
    "docs": "docs",
    "chore": "chore",
    "test": "test",
    "tests": "test",
    "testing": "test",
    "build": "build",
    "ci": "ci",
    "perf": "perf",
}

_SCOPE_UNSAFE = re.compile(r"[^a-zA-Z0-9_-]+")
_SLOT_SLUG = re.compile(r"^.+-c\d+$", re.IGNORECASE)
_EXISTING_PREFIX = re.compile(r"^(feat|fix|refactor|docs|chore|test|build|ci|perf)(\([^)]+\))?:\s*", re.IGNORECASE)
_NUMBERED_BULLET = re.compile(r"^\d+[\.\)]")
_NUMBERED_BULLET_MARKER = re.compile(r"^\d+[\.\)]\s*")
_BULLET_STARTS = ("-", "*", "1.", "2.", "3.", "4.", "5.", "6.", "7.", "8.", "9.")
_MAX_TITLE_LENGTH = 72
_ELLIPSIS = "..."
_CUT_TRAILING_CHARACTERS = " ,.;:-"
_DECLARED_FILE_KEYS = ("required_files", "scope")
_NEW_FILE_MARK = re.compile(r"\s*\(new\)\s*$", re.IGNORECASE)
_BOOKKEEPING_NOTE = (
    "Changes under `plans/`, `executions/` and `holon-knowledge/` are the flow's own plan, execution notes and"
    " ledger rows; review the files above first."
)


def _conventional_prefix(intent_data: dict[str, Any]) -> str:
    raw_cat = str(intent_data.get("category") or "feat").strip().lower()
    return CONVENTIONAL_PREFIXES.get(raw_cat, "feat")


def _is_slot_slug(slug: Any) -> bool:
    return bool(_SLOT_SLUG.fullmatch(str(slug or "").strip()))


def _first_non_blank_line(value: Any) -> str:
    if value is None:
        return ""
    stripped = str(value).strip()
    return stripped.splitlines()[0].strip() if stripped else ""


def _scope(intent_data: dict[str, Any]) -> str:
    scope = ""
    labels = intent_data.get("labels")
    if isinstance(labels, list) and labels:
        scope = str(labels[0]).strip().lower()
    elif isinstance(labels, str) and labels.strip():
        scope = labels.split(",")[0].strip().lower()
    if not scope:
        slug = intent_data.get("slug")
        if not _is_slot_slug(slug):
            scope = str(slug or "").strip().split("-")[0].strip().lower()
    return _SCOPE_UNSAFE.sub("", scope or "core") or "core"


def _raw_title(intent_data: dict[str, Any]) -> str:
    for field in ("title", "description", "goal"):
        line = _first_non_blank_line(intent_data.get(field))
        if line:
            cleaned = _EXISTING_PREFIX.sub("", line).strip()
            if cleaned:
                return cleaned
    return "Update components"


def _slug_subject(intent_data: dict[str, Any], scope: str) -> str:
    words = [word for word in str(intent_data.get("slug") or "").strip().split("-") if word]
    if words and words[0].lower() == scope:
        words = words[1:]
    return _EXISTING_PREFIX.sub("", " ".join(words)).strip()


def _title_subject(intent_data: dict[str, Any], scope: str) -> str:
    if _first_non_blank_line(intent_data.get("title")) or _is_slot_slug(intent_data.get("slug")):
        return _raw_title(intent_data)
    return _slug_subject(intent_data, scope) or _raw_title(intent_data)


def _cut_at_word_boundary(full_title: str, head: str) -> str | None:
    window = full_title[: _MAX_TITLE_LENGTH - len(_ELLIPSIS) + 1]
    cut = window.rfind(" ", len(head))
    if cut == -1:
        return None
    kept = full_title[:cut].rstrip(_CUT_TRAILING_CHARACTERS)
    return kept if len(kept) > len(head) else None


def _title(prefix: str, scope: str, subject: str) -> str:
    head = f"{prefix}({scope}): "
    full_title = head + subject
    if len(full_title) <= _MAX_TITLE_LENGTH:
        return full_title
    kept = _cut_at_word_boundary(full_title, head)
    if kept is None:
        kept = full_title[: _MAX_TITLE_LENGTH - len(_ELLIPSIS)].rstrip()
    return kept + _ELLIPSIS


def _summary_lines(desc: Any, goal: Any) -> list[str]:
    lines = ["## Summary"]
    if desc:
        lines.append(str(desc).strip())
    if goal and goal != desc:
        if desc:
            lines.append("")
        lines.append(f"**Goal:**\n{str(goal).strip()}")
    if not desc and not goal:
        lines.append("No description provided.")
    return [*lines, ""]


def _goal_bullets(goal: Any) -> list[str] | None:
    candidates = [
        line.strip().lstrip("-* ").strip()
        for line in str(goal).strip().splitlines()
        if line.strip().startswith(_BULLET_STARTS) or bool(_NUMBERED_BULLET.match(line.strip()))
    ]
    if not candidates:
        return None
    cleaned = (_NUMBERED_BULLET_MARKER.sub("", cand).strip() for cand in candidates)
    return [f"- {clean}" for clean in cleaned if clean]


def _key_change_lines(goal: Any, raw_title: str) -> list[str]:
    bullets = _goal_bullets(goal) if goal else None
    if bullets is None:
        bullets = [f"- Implement {raw_title}"]
    return ["## Key Changes", *bullets, ""]


def _closes_another_issue(links: PullRequestLinks | None, work_item: int) -> bool:
    if links is None or links.closing_issue is None or links.origin_slug is None:
        return False
    # why: GitHub owner and repository names are case-insensitive
    return links.closing_issue.casefold() != f"{links.origin_slug}#{work_item}".casefold()


def _issue_link_line(intent_data: dict[str, Any], links: PullRequestLinks | None = None) -> str | None:
    # why: entrypoints that import PR metadata must never load the host flow.stages package, so the child marker key
    # why: is resolved at call time rather than at import time
    from sandbox_executor.flow.stages.work_item_children import WORK_ITEM_CLOSE_FIELD

    try:
        work_item = validated_work_item(intent_data.get("work_item"))
    except ValueError:
        return None
    if work_item is None:
        return None
    if _closes_another_issue(links, work_item):
        return f"Refs #{work_item}"
    keyword = "Closes" if intent_data.get(WORK_ITEM_CLOSE_FIELD, True) else "Refs"
    return f"{keyword} #{work_item}"


def _closed_work_item(intent_data: dict[str, Any], links: PullRequestLinks | None = None) -> int | None:
    link = _issue_link_line(intent_data, links)
    if link is None or not link.startswith("Closes #"):
        return None
    return int(link.removeprefix("Closes #"))


def _issue_link_lines(intent_data: dict[str, Any], links: PullRequestLinks | None = None) -> list[str]:
    link = _issue_link_line(intent_data, links)
    if link is None:
        return []
    return ["## Linked Issue", "", link, ""]


def _reference_lines(references: Any) -> list[str]:
    reference_list: list[str] = []
    if isinstance(references, list):
        reference_list = [str(r).strip() for r in references if str(r).strip()]
    elif isinstance(references, str):
        reference_list = [r.strip() for r in references.split(",") if r.strip()]
    line = f"References: {', '.join(reference_list)}" if reference_list else "None"
    return ["## References", line, ""]


def _declared_paths(entries: list[Any]) -> list[str]:
    paths = (_NEW_FILE_MARK.sub("", entry.strip()).strip() for entry in entries if isinstance(entry, str))
    return list(dict.fromkeys(path for path in paths if path))


def _intent_declared_paths(intent_data: dict[str, Any]) -> list[str]:
    for key in _DECLARED_FILE_KEYS:
        entries = intent_data.get(key)
        if isinstance(entries, list) and (paths := _declared_paths(entries)):
            return paths
    return []


def _scope_file_lines(intent_data: dict[str, Any]) -> list[str]:
    paths = _intent_declared_paths(intent_data)
    if not paths:
        return []
    return [
        FILES_IN_SCOPE_HEADING,
        *(f"- `{path}`" for path in paths),
        "",
        "<details>",
        "<summary>Bookkeeping files</summary>",
        "",
        _BOOKKEEPING_NOTE,
        "",
        "</details>",
        "",
    ]


_PLACEHOLDER_VALUES = frozenset({"n/a", "na", "none", "null", "unknown", "-"})


def _is_real_value(candidate: Any) -> bool:
    if candidate is None or isinstance(candidate, bool) or not isinstance(candidate, (str, int, float)):
        return False
    text = str(candidate).strip()
    return bool(text) and text.lower() not in _PLACEHOLDER_VALUES


def _first_present(*candidates: Any) -> str:
    for candidate in candidates:
        if _is_real_value(candidate):
            return str(candidate).strip()
    return "N/A"


def _plan_metadata_lines(
    plan_metadata: dict[str, Any] | None,
    intent_data: dict[str, Any],
    runner: dict[str, Any] | None,
) -> list[str]:
    plan_meta = plan_metadata or {}
    supplied = runner or {}
    plan_id = plan_meta.get("plan_id") or "N/A"
    ev = plan_meta.get("ev")
    if ev is None and isinstance(plan_meta.get("metrics"), dict):
        ev = plan_meta["metrics"].get("ev")
    ev_str = f"{ev:.2f}" if isinstance(ev, (int, float)) else str(ev or "N/A")
    agent = _first_present(plan_meta.get("agent"), supplied.get("agent"), intent_data.get("agent"))
    model = _first_present(plan_meta.get("model"), supplied.get("model"), intent_data.get("model"))
    return [
        "## Plan & Validation Metadata",
        f"- **Plan ID:** `{plan_id}`",
        f"- **Expected Value (EV):** `{ev_str}`",
        f"- **Agent:** `{agent}`",
        f"- **Model:** `{model}`",
        "",
    ]


def generate_semantic_pr_metadata(
    intent_data: dict[str, Any],
    plan_metadata: dict[str, Any] | None = None,
    *,
    runner: dict[str, Any] | None = None,
    links: PullRequestLinks | None = None,
) -> tuple[str, str]:
    scope = _scope(intent_data)
    raw_title = _raw_title(intent_data)
    title = _title(_conventional_prefix(intent_data), scope, _title_subject(intent_data, scope))
    goal = intent_data.get("goal")
    scope_file_lines = _scope_file_lines(intent_data)
    body_lines = [
        *_summary_lines(intent_data.get("description"), goal),
        *_issue_link_lines(intent_data, links),
        *_key_change_lines(goal, raw_title),
        *scope_file_lines,
        *_reference_lines(intent_data.get("references")),
        *_plan_metadata_lines(plan_metadata, intent_data, runner),
    ]
    body = "\n".join(body_lines)
    if links is not None:
        closing_lines = link_lines(links, body.splitlines(), _closed_work_item(intent_data, links))
        body = "\n".join([*body_lines, *closing_lines])
    # why: without a generated file list there is nothing in the body that may be shortened
    return title, file_list_within_body_limit(body) if scope_file_lines else body
