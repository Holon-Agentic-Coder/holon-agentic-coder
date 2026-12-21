from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from sandbox_executor.git import run_git

_DIFF_GIT_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")
_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_UNREADABLE_MARKERS = ("Binary files ", "GIT binary patch", "rename from ", "copy from ")
_MODE_MARKERS = ("old mode ", "new mode ")
_DEV_NULL = "/dev/null"
UNREADABLE_ENTRY = "the diff entry is not a text patch this check can read"
HUNK_DOES_NOT_APPLY = "the hunk does not apply at --base"
MISSING_AT_BASE = "the file does not exist at --base"
ALREADY_AT_BASE = "the diff adds a file that already exists at --base"


@dataclass(frozen=True)
class Hunk:
    old_start: int
    old_lines: tuple[str, ...]
    new_lines: tuple[str, ...]
    added_offsets: tuple[int, ...]


@dataclass(frozen=True)
class FilePatch:
    path: str
    is_new: bool
    is_deleted: bool
    hunks: tuple[Hunk, ...]


@dataclass(frozen=True)
class PatchedFile:
    path: str
    is_new: bool
    is_deleted: bool
    before: str
    after: str
    added_lines: frozenset[int]


@dataclass(frozen=True)
class PatchRefusal:
    path: str
    line: int
    reason: str


@dataclass(frozen=True)
class PrototypeTree:
    base_sha: str
    files: Mapping[str, PatchedFile]
    refusals: tuple[PatchRefusal, ...]


def resolve_base(worktree: str, base: str) -> str:
    result = run_git(["rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"], cwd=worktree, check=False)
    sha = result.stdout.strip()
    if result.returncode != 0 or not sha:
        raise ValueError(f"--base {base} is not a commit in {worktree}")
    return sha


def read_at(worktree: str, sha: str, path: str) -> str | None:
    result = run_git(["show", f"{sha}:{path}"], cwd=worktree, check=False)
    return result.stdout if result.returncode == 0 else None


def _starts_file_section(lines: list[str], index: int, has_git_headers: bool) -> bool:
    line = lines[index]
    if has_git_headers:
        return line.startswith("diff --git ")
    return line.startswith("--- ") and index + 1 < len(lines) and lines[index + 1].startswith("+++ ")


def _split_file_sections(lines: list[str]) -> list[list[str]]:
    has_git_headers = any(line.startswith("diff --git ") for line in lines)
    sections: list[list[str]] = []
    for index, line in enumerate(lines):
        if _starts_file_section(lines, index, has_git_headers):
            sections.append([])
        if sections:
            sections[-1].append(line)
    return sections


def _header_path(line: str) -> str:
    raw = line[4:].split("\t", 1)[0].strip()
    return raw if raw == _DEV_NULL else re.sub(r"^[ab]/", "", raw)


def _parse_header(header: list[str]) -> tuple[str, bool, bool]:
    old_path = new_path = ""
    for line in header:
        git_header = _DIFF_GIT_HEADER_RE.match(line)
        if git_header and not new_path:
            old_path, new_path = git_header.group(1), git_header.group(2)
        elif line.startswith("--- "):
            old_path = _header_path(line)
        elif line.startswith("+++ "):
            new_path = _header_path(line)
    is_new = old_path == _DEV_NULL or any(line.startswith("new file mode") for line in header)
    is_deleted = new_path == _DEV_NULL or any(line.startswith("deleted file mode") for line in header)
    return (old_path if new_path == _DEV_NULL else new_path), is_new, is_deleted


def _header_count(header_match: re.Match[str], group: int) -> int:
    count = header_match.group(group)
    return 1 if count is None else int(count)


def _hunk_from(header_match: re.Match[str], body: list[str]) -> Hunk:
    old_lines: list[str] = []
    new_lines: list[str] = []
    added_offsets: list[int] = []
    old_count, new_count = _header_count(header_match, 2), _header_count(header_match, 4)
    # why: the header counts bound the body, so a trailing blank line or format-patch signature is not context
    for line in body:
        if len(old_lines) >= old_count and len(new_lines) >= new_count:
            break
        marker, text = line[:1], line[1:]
        if marker in (" ", ""):
            old_lines.append(text)
            new_lines.append(text)
        elif marker == "-":
            old_lines.append(text)
        elif marker == "+":
            added_offsets.append(len(new_lines))
            new_lines.append(text)
    return Hunk(int(header_match.group(1)), tuple(old_lines), tuple(new_lines), tuple(added_offsets))


def _parse_hunks(body: list[str]) -> tuple[Hunk, ...]:
    starts = [index for index, line in enumerate(body) if _HUNK_HEADER_RE.match(line)]
    hunks: list[Hunk] = []
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else len(body)
        header_match = _HUNK_HEADER_RE.match(body[start])
        if header_match:
            hunks.append(_hunk_from(header_match, body[start + 1 : end]))
    return tuple(hunks)


def _is_mode_only(header: list[str], hunks: tuple[Hunk, ...]) -> bool:
    if hunks:
        return False
    return any(line.startswith(_MODE_MARKERS) for line in header)


def _parse_section(section: list[str]) -> FilePatch | PatchRefusal | None:
    first_hunk = next((index for index, line in enumerate(section) if line.startswith("@@")), len(section))
    header = section[:first_hunk]
    path, is_new, is_deleted = _parse_header(header)
    hunks = _parse_hunks(section[first_hunk:])
    unreadable = any(line.startswith(_UNREADABLE_MARKERS) for line in header)
    if not unreadable and not (is_new or is_deleted) and _is_mode_only(header, hunks):
        return None
    if unreadable or not path or not (hunks or is_new or is_deleted):
        return PatchRefusal(path or "<unknown>", 0, UNREADABLE_ENTRY)
    return FilePatch(path, is_new, is_deleted, hunks)


def parse_patch(text: str) -> tuple[list[FilePatch], list[PatchRefusal]]:
    patches: list[FilePatch] = []
    refusals: list[PatchRefusal] = []
    for section in _split_file_sections(text.splitlines()):
        parsed = _parse_section(section)
        if parsed is None:
            continue
        if isinstance(parsed, PatchRefusal):
            refusals.append(parsed)
        else:
            patches.append(parsed)
    return patches, refusals


def apply_patch(lines_before: Sequence[str], file_patch: FilePatch) -> tuple[list[str], frozenset[int]] | PatchRefusal:
    result: list[str] = []
    added: set[int] = set()
    cursor = 0
    for hunk in file_patch.hunks:
        # why: a pure insertion hunk (-N,0) names the line it follows, every other hunk names its first line
        start = hunk.old_start if not hunk.old_lines else hunk.old_start - 1
        # why: no fuzz, because a prototype diff is produced at the same --base it is checked against
        if start < cursor or tuple(lines_before[start : start + len(hunk.old_lines)]) != hunk.old_lines:
            return PatchRefusal(file_patch.path, hunk.old_start, HUNK_DOES_NOT_APPLY)
        result.extend(lines_before[cursor:start])
        added.update(len(result) + 1 + offset for offset in hunk.added_offsets)
        result.extend(hunk.new_lines)
        cursor = start + len(hunk.old_lines)
    result.extend(lines_before[cursor:])
    return result, frozenset(added)


def _patched_file(worktree: str, sha: str, file_patch: FilePatch) -> PatchedFile | PatchRefusal:
    before = read_at(worktree, sha, file_patch.path)
    if file_patch.is_new and before is not None:
        return PatchRefusal(file_patch.path, 0, ALREADY_AT_BASE)
    if not file_patch.is_new and before is None:
        return PatchRefusal(file_patch.path, 0, MISSING_AT_BASE)
    before_text = before or ""
    applied = apply_patch(before_text.splitlines(), file_patch)
    if isinstance(applied, PatchRefusal):
        return applied
    after_lines, added_lines = applied
    after = "\n".join(after_lines) + "\n" if after_lines else ""
    return PatchedFile(file_patch.path, file_patch.is_new, file_patch.is_deleted, before_text, after, added_lines)


def build_prototype_tree(worktree: str, base: str, patch_text: str) -> PrototypeTree:
    sha = resolve_base(worktree, base)
    patches, refusals = parse_patch(patch_text)
    files: dict[str, PatchedFile] = {}
    for file_patch in patches:
        outcome = _patched_file(worktree, sha, file_patch)
        if isinstance(outcome, PatchRefusal):
            refusals.append(outcome)
        else:
            files[outcome.path] = outcome
    return PrototypeTree(sha, files, tuple(refusals))
