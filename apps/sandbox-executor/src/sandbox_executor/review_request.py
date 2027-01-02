from __future__ import annotations

import fnmatch
import posixpath
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.configuration_read_retry import run_with_configuration_retry
from sandbox_executor.git import EMPTY_DIFF_EXCLUDES, run_git
from sandbox_executor.redaction import redact_agent_secrets

# why: reviewer turns are single passes, so the loop-level placeholders get neutral text.
_SINGLE_PASS = "n/a (single reviewer turn)"
_PLACEHOLDER_NAMES = (
    "repo_dir",
    "target",
    "target_branch",
    "ensemble_size",
    "max_iterations",
    "iteration",
    "pr_title",
    "pr_description",
    "change_description",
    "diff",
    "change_diff",
    "sha",
)
# why: one pass over the template, so substituted text (a diff that contains `{diff}`) is never expanded again.
_PLACEHOLDER = re.compile(r"\{(" + "|".join(_PLACEHOLDER_NAMES) + r")\}")

BULK_DELETION_MIN_FILES = 25
SUMMARY_SAMPLE_SIZE = 5
GENERATED_PATTERNS = ("*.lock", "package-lock.json", "*.min.js", "*.map")
INLINED_DIFF_MAX_BYTES = 400_000
# why: caps the directories each summary listing names, so the summary itself stays bounded.
_SUMMARY_MAX_DIRECTORIES = 200
_SUMMARY_HEADING = "# Review diff summary (not inlined)"
_SUMMARY_COUNT_LINE = re.compile(
    r"^#\s+.+/: (\d+) (?:deleted files \(bulk deletion\)|generated files|files not shown)(?:;|$)"
)
_SUMMARY_RULE = (
    f"# Bulk deletions (a directory with at least {BULK_DELETION_MIN_FILES} deleted files) and generated files "
    f"({', '.join(GENERATED_PATTERNS)}) are not inlined; judge a bulk deletion by its deleted-file count and sample "
    "paths, and a generated file by its count and sample."
)
_CAP_RULE = (
    f"# The inlined diff is capped at {INLINED_DIFF_MAX_BYTES} bytes; these whole file sections were left out "
    "(no section is cut mid-way):"
)


@dataclass(frozen=True)
class ScopedInputs:
    files_in_full: tuple[str, ...] = ()
    files_truncated: tuple[str, ...] = ()
    files_in_diff_only: tuple[str, ...] = ()
    finding_ids: tuple[str, ...] = ()


# why: nothing in a request comes from another reviewer, so each reviewer judges independently.
@dataclass(frozen=True)
class ReviewRequest:
    repo_dir: str
    head_sha: str
    base_ref: str
    pr_title: str
    pr_body: str
    diff_text: str
    iteration: int
    # why: None marks a full review.
    scoped_inputs: ScopedInputs | None = None


def build_scoped_diff(
    repo_dir: str,
    base_ref: str,
    head_sha: str,
    review_paths: Sequence[str] | None = None,
) -> tuple[str, list[str]]:
    excludes = [f":(exclude){prefix}" for prefix in EMPTY_DIFF_EXCLUDES]
    scoped = [str(p).strip() for p in (review_paths or ()) if str(p).strip()]
    pathspec = ["--", *scoped, *excludes] if scoped else ["--", ".", *excludes]
    try:
        proc = run_with_configuration_retry(
            lambda: run_git(["diff", f"{base_ref}...{head_sha}", *pathspec], cwd=repo_dir, check=True, timeout=120)
        )
        diff_text = proc.stdout or ""
        if scoped and not diff_text.strip():
            whole = ["diff", f"{base_ref}...{head_sha}", "--", ".", *excludes]
            fallback = run_with_configuration_retry(lambda: run_git(whole, cwd=repo_dir, check=True, timeout=120))
            diff_text, scoped = fallback.stdout or "", []
    except TimeoutError as exc:
        raise RuntimeError(f"git diff timed out: {redact_agent_secrets(str(exc))}") from exc
    return bound_review_diff(diff_text), scoped


@dataclass(frozen=True)
class _DiffSection:
    path: str
    text: str
    deleted: bool


# why: split on `\n` only (not str.splitlines), so joining the lines gives the text back exactly.
def _diff_lines(text: str) -> list[str]:
    parts = text.split("\n")
    return [f"{part}\n" for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def _display_path(raw: str, prefixed: bool) -> str:
    path = raw.rstrip("\n").rstrip("\t")
    if len(path) > 1 and path.startswith('"') and path.endswith('"'):
        path = path[1:-1]
    return path[2:] if prefixed and path[:2] in ("a/", "b/") else path


def _header_path(header_line: str) -> str:
    rest = header_line[len("diff --git ") :].rstrip("\n")
    if rest.startswith('"'):
        return _display_path(rest[: rest.find('"', 1) + 1], prefixed=True)
    return _display_path(rest[: (len(rest) - 1) // 2], prefixed=True)


def _section(lines: list[str]) -> _DiffSection:
    header = []
    for line in lines[1:]:
        if line.startswith("@@"):
            break
        header.append(line.rstrip("\n"))
    found: dict[str, str] = {}
    for line in header:
        for prefix in ("+++ ", "--- ", "rename to "):
            if line.startswith(prefix) and line[len(prefix) :] != "/dev/null":
                found.setdefault(prefix, line[len(prefix) :])
    if "+++ " in found or "--- " in found:
        path = _display_path(found.get("+++ ") or found["--- "], prefixed=True)
    elif "rename to " in found:
        path = _display_path(found["rename to "], prefixed=False)
    else:
        path = _header_path(lines[0])
    deleted = any(line.startswith("deleted file mode") for line in header)
    return _DiffSection(path, "".join(lines), deleted)


def _split_sections(diff_text: str) -> tuple[str, list[_DiffSection]]:
    preamble: list[str] = []
    chunks: list[list[str]] = []
    for line in _diff_lines(diff_text):
        if line.startswith("diff --git "):
            chunks.append([line])
        elif chunks:
            chunks[-1].append(line)
        else:
            preamble.append(line)
    return "".join(preamble), [_section(chunk) for chunk in chunks]


def _is_generated(path: str) -> bool:
    name = posixpath.basename(path)
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in GENERATED_PATTERNS)


def _within_cap(sections: list[_DiffSection]) -> tuple[list[_DiffSection], list[_DiffSection]]:
    inlined: list[_DiffSection] = []
    omitted: list[_DiffSection] = []
    total = 0
    for section in sections:
        size = len(section.text.encode("utf-8"))
        if total + size <= INLINED_DIFF_MAX_BYTES:
            inlined.append(section)
            total += size
        else:
            omitted.append(section)
    return inlined, omitted


def _grouped_lines(sections: list[_DiffSection], label: str, *, sample: bool) -> list[str]:
    groups: dict[str, list[str]] = {}
    for section in sections:
        groups.setdefault(posixpath.dirname(section.path) or ".", []).append(section.path)
    lines = []
    for directory, paths in sorted(groups.items()):
        samples = f"; sample: {', '.join(paths[:SUMMARY_SAMPLE_SIZE])}" if sample else ""
        lines.append(f"#   {directory}/: {len(paths)} {label}{samples}")
    if len(lines) > _SUMMARY_MAX_DIRECTORIES:
        more = len(lines) - _SUMMARY_MAX_DIRECTORIES
        lines = [*lines[:_SUMMARY_MAX_DIRECTORIES], f"#   ... and {more} more directories"]
    return lines


def _summary_block(bulk: list[_DiffSection], generated: list[_DiffSection], omitted: list[_DiffSection]) -> str:
    lines = [_SUMMARY_HEADING]
    if bulk or generated:
        lines.append(_SUMMARY_RULE)
    lines += _grouped_lines(bulk, "deleted files (bulk deletion)", sample=True)
    lines += _grouped_lines(generated, "generated files", sample=True)
    if omitted:
        lines += [_CAP_RULE, *_grouped_lines(omitted, "files not shown", sample=False)]
    return "\n".join(lines) + "\n"


def _partition_bulk_deletions(sections: list[_DiffSection]) -> tuple[list[_DiffSection], list[_DiffSection]]:
    deletions = Counter(posixpath.dirname(section.path) or "." for section in sections if section.deleted)
    bulk_dirs = {directory for directory, count in deletions.items() if count >= BULK_DELETION_MIN_FILES}
    bulk: list[_DiffSection] = []
    ordinary: list[_DiffSection] = []
    for section in sections:
        (bulk if section.deleted and (posixpath.dirname(section.path) or ".") in bulk_dirs else ordinary).append(
            section
        )
    return bulk, ordinary


def _summary_omitted_count(diff_text: str) -> int:
    lines = diff_text.splitlines()
    heading_index = next((idx for idx in range(len(lines) - 1, -1, -1) if lines[idx] == _SUMMARY_HEADING), None)
    if heading_index is None:
        return 0
    return sum(
        int(match.group(1))
        for line in lines[heading_index + 1 :]
        if (match := _SUMMARY_COUNT_LINE.match(line)) is not None
    )


def count_diff_paths(diff_text: str) -> int:
    if not diff_text or not diff_text.strip():
        return 0
    _, sections = _split_sections(diff_text)
    return len(sections) + _summary_omitted_count(diff_text)


def bound_review_diff(diff_text: str) -> str:
    preamble, sections = _split_sections(diff_text)
    generated = [section for section in sections if _is_generated(section.path)]
    rest = [section for section in sections if not _is_generated(section.path)]
    bulk, ordinary = _partition_bulk_deletions(rest)
    inlined, omitted = _within_cap(ordinary)
    if not (generated or bulk or omitted):
        return diff_text
    text = preamble + "".join(section.text for section in inlined)
    if text and not text.endswith("\n"):
        text += "\n"
    return text + _summary_block(bulk, generated, omitted)


def format_scoped_body(body: str, scoped_paths: Sequence[str]) -> str:
    if not scoped_paths:
        return body
    bullets = "\n".join(f"- `{p}`" for p in scoped_paths)
    return f"{body}\n\n## Scoped Conflict-Resolution Re-Review\n\nReviewing resolved paths:\n{bullets}".strip()


@dataclass(frozen=True)
class ScopedDelta:
    base: str
    head: str
    context_files: tuple[tuple[str, str], ...] = ()
    addressed: tuple[Mapping[str, Any], ...] = ()
    omitted: tuple[str, ...] = ()


def _fenced(text: str) -> str:
    fence = "`" * max([3, *(len(run) + 1 for run in re.findall(r"`+", text))])
    return f"{fence}\n{text.rstrip(chr(10))}\n{fence}"


def _addressed_line(row: Mapping[str, Any]) -> str:
    location = f"{row.get('path')}:{row.get('line')}" if row.get("line") else str(row.get("path") or "-")
    return f"- `{row.get('id')}` ({row.get('severity')}, `{location}`): {row.get('summary')}"


def format_delta_body(body: str, delta: ScopedDelta) -> str:
    parts = [
        body,
        "## Scoped Delta Review",
        f"Only the change `{delta.base}..{delta.head}` is under review: an earlier pass in which every reviewer "
        "completed reviewed everything before it. Verify that the addressed findings are fixed and judge the change "
        "itself; do not re-review unchanged code.",
        "### Addressed findings",
        "\n".join(_addressed_line(row) for row in delta.addressed) or "None recorded.",
        "### Full content of modified files",
        *(f"`{path}`:\n\n{_fenced(text)}" for path, text in delta.context_files),
    ]
    if delta.omitted:
        parts.append("Not shown (context limit): " + ", ".join(f"`{path}`" for path in delta.omitted))
    return "\n\n".join(part for part in parts if part).strip()


def _placeholder_values(request: ReviewRequest) -> dict[str, str]:
    return {
        "repo_dir": request.repo_dir,
        "target": request.head_sha,
        "target_branch": request.base_ref,
        "ensemble_size": _SINGLE_PASS,
        "max_iterations": _SINGLE_PASS,
        "iteration": str(request.iteration),
        "pr_title": request.pr_title,
        "pr_description": request.pr_body,
        "change_description": request.pr_body,
        "diff": request.diff_text,
        "change_diff": request.diff_text,
        "sha": request.head_sha,
    }


def _missing_inputs(template_text: str, request: ReviewRequest) -> str:
    parts = []
    if "{pr_description}" not in template_text and "{change_description}" not in template_text:
        parts.append(f"Change description:\n\n```markdown\n{request.pr_body}\n```\n\n")
    if "{diff}" not in template_text and "{change_diff}" not in template_text:
        parts.append(f"Change diff:\n\n```diff\n{request.diff_text}\n```\n\n")
    return "".join(parts)
