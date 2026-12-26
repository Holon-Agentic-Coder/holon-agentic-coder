from __future__ import annotations

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_OUTCOME_LINE = re.compile(r"^(?:\[gw\d+\]\s*)?(?P<kind>FAILED|ERROR)\s+(?P<id>.+?)(?:\s+-\s.*)?$")
_SECTION_HEADER = re.compile(r"^_+\s+(?P<name>.+?)\s+_+$")
_SECTION_END = re.compile(r"^(?:={3,}|_+\s+.+?\s+_+$|(?:\[gw\d+\]\s*)?(?:FAILED|ERROR)\s+)")
_SUMMARY_FOOTER = re.compile(r"^=*\s*(?P<body>[^=\n]+?\bin\s+\d+(?:\.\d+)?s(?:\s*\([^)]*\))?)\s*=*$")
_FAILED_COUNT = re.compile(r"\b(\d+)\s+failed\b")
_ERROR_COUNT = re.compile(r"\b(\d+)\s+errors?\b")
_FATAL_MARKER = re.compile(r"(?:^INTERNALERROR>|\bno tests ran\b|!+\s*Interrupted\b)", re.MULTILINE)
_COLLECTION_ERROR = re.compile(r"^ERROR\s+collecting\b", re.MULTILINE)
_SETUP_OR_TEARDOWN_ERROR = re.compile(r"^_+\s+ERROR\s+at\s+(?:setup|teardown)\s+of\b", re.MULTILINE)
_ERRORS_BANNER = re.compile(r"^={3,}\s+ERRORS\s+={3,}$", re.MULTILINE)
_BASE_SNAPSHOT_PREFIX = re.compile(r"(?:/private)?/(?:tmp|var/folders)/(?:[^/\s]+/)*holon-test-base-[^/\s'\"]*")
_TEMP_PATH = re.compile(r"(?:/private)?/(?:tmp|var/folders)/[^\s'\"`,:;)\]}]+")
_ADDRESS = re.compile(r"0x[0-9a-fA-F]+")
_PY_LOCATION_LINE = re.compile(r"(?P<path>[^\s:]+\.py):(?P<line>\d+):")
_STD_TRACEBACK_LINE = re.compile(r'(File\s+"[^"]+"),\s+line\s+\d+')
_SHORTENED_TOKEN = re.compile(r"\.\.\.[^\s'\"`,;)\]}]+")
_IN_PATH_PREFIX = re.compile(r"(?:<root>|<tmp>|/)[^\s'\"`,;(\[{]*$")
_XDIST_PREFIX = re.compile(r"^\[gw\d+\]\s*")


@dataclass(frozen=True)
class _RunSnapshot:
    blocks: dict[tuple[str, str], tuple[str, list[str]]]
    roots: tuple[str, ...]


def _is_node_id(candidate: str) -> bool:
    return "::" in candidate or ".py" in candidate


def parsed_failure_entries(output: str) -> list[tuple[str, str]]:
    entries: dict[tuple[str, str], None] = {}
    for line in _ANSI.sub("", output).splitlines():
        match = _OUTCOME_LINE.match(line.strip())
        if not match:
            continue
        node_id = match.group("id").rstrip(":")
        if _is_node_id(node_id):
            entries.setdefault((match.group("kind"), node_id), None)
    return list(entries)


def _is_summary_only_output(clean: str) -> bool:
    lines = [line.strip() for line in clean.splitlines() if line.strip()]
    return bool(lines) and all(
        (match := _OUTCOME_LINE.match(line)) is not None
        and match.group("kind") == "FAILED"
        and " - " in line
        and _is_node_id(match.group("id").rstrip(":"))
        for line in lines
    )


def has_setup_or_collection_error(output: str) -> bool:
    clean = _ANSI.sub("", output)
    if not clean.strip():
        return False
    if _COLLECTION_ERROR.search(clean) or _SETUP_OR_TEARDOWN_ERROR.search(clean) or _ERRORS_BANNER.search(clean):
        return True
    return any(kind == "ERROR" for kind, _node_id in parsed_failure_entries(clean))


def _summary_footer_counts(clean: str) -> tuple[int, int] | None:
    footer = None
    for line in clean.splitlines():
        if match := _SUMMARY_FOOTER.match(line.strip()):
            footer = match.group("body")
    if footer is None or "interrupted" in footer.lower():
        return None
    failed_match = _FAILED_COUNT.search(footer)
    error_match = _ERROR_COUNT.search(footer)
    return (int(failed_match.group(1)) if failed_match else 0, int(error_match.group(1)) if error_match else 0)


def suite_failures_explained(output: str, entries: Sequence[tuple[str, str]] | None = None) -> bool:
    clean = _ANSI.sub("", output)
    if not clean.strip() or _FATAL_MARKER.search(clean):
        return False
    counts = _summary_footer_counts(clean)
    if counts is None:
        return _is_summary_only_output(clean)
    failed_count, error_count = counts
    if failed_count + error_count <= 0:
        return False
    parsed = parsed_failure_entries(clean) if entries is None else list(entries)
    parsed_failed = sum(1 for kind, _node_id in parsed if kind == "FAILED")
    parsed_errors = sum(1 for kind, _node_id in parsed if kind == "ERROR")
    return parsed_failed == failed_count and parsed_errors == error_count


def _section_matches(header_name: str, kind: str, node_id: str) -> bool:
    parts = node_id.split("::")
    qualname = ".".join(parts[1:]) if len(parts) > 1 else node_id
    leaf = parts[-1]
    if kind == "ERROR":
        candidates = (
            f"ERROR at setup of {qualname}",
            f"ERROR at teardown of {qualname}",
            f"ERROR at setup of {leaf}",
            f"ERROR at teardown of {leaf}",
            f"ERROR collecting {node_id}",
            qualname,
        )
        return header_name in candidates
    return header_name in (qualname, leaf) or header_name.endswith(f".{leaf}")


def _matching_sections(lines: list[str], kind: str, node_id: str) -> list[list[str]]:
    sections: list[list[str]] = []
    for index, line in enumerate(lines):
        match = _SECTION_HEADER.match(line.strip())
        if not match or not _section_matches(match.group("name").strip(), kind, node_id):
            continue
        end = next(
            (pos for pos in range(index + 1, len(lines)) if _SECTION_END.match(lines[pos].strip())),
            len(lines),
        )
        sections.append(lines[index:end])
    return sections


def _extract_section(lines: list[str], kind: str, node_id: str) -> list[str]:
    sections = _matching_sections(lines, kind, node_id)
    if len(sections) <= 1:
        return sections[0] if sections else []
    test_file = node_id.split("::", 1)[0].strip().replace("\\", "/")
    if test_file:
        for section in sections:
            body = "\n".join(section[1:]).replace("\\", "/")
            if f"{test_file}:" in body or f'/{test_file}"' in body or f'"{test_file}"' in body:
                return section
        for section in sections:
            if test_file in "\n".join(section[1:]).replace("\\", "/"):
                return section
    return sections[0]


def _summary_line_for(lines: list[str], kind: str, node_id: str) -> str:
    for line in reversed(lines):
        stripped = line.strip()
        match = _OUTCOME_LINE.match(stripped)
        if match and match.group("kind") == kind and match.group("id").rstrip(":") == node_id:
            return _XDIST_PREFIX.sub("", stripped)
    return ""


def _failure_blocks(output: str, entries: Sequence[tuple[str, str]]) -> dict[tuple[str, str], tuple[str, list[str]]]:
    lines = _ANSI.sub("", output).splitlines()
    blocks: dict[tuple[str, str], tuple[str, list[str]]] = {}
    for kind, node_id in entries:
        blocks[(kind, node_id)] = (_summary_line_for(lines, kind, node_id), _extract_section(lines, kind, node_id))
    return blocks


def _root_prefixes(roots: Sequence[str]) -> list[str]:
    candidates: set[str] = set()
    for root in roots:
        if not root:
            continue
        for path in (os.path.normpath(root), os.path.realpath(root)):
            if os.path.isabs(path) and path != "/":
                candidates.add(path)
    return sorted(candidates, key=len, reverse=True)


def _normalise_line(line: str, prefixes: Sequence[str]) -> str:
    for prefix in prefixes:
        line = line.replace(prefix, "<root>")
    line = _BASE_SNAPSHOT_PREFIX.sub("<root>", line)
    line = _TEMP_PATH.sub("<tmp>", line)
    line = _ADDRESS.sub("0x", line)
    if not line.lstrip().startswith("E "):
        line = _PY_LOCATION_LINE.sub(r"\g<path>:N:", line)
        line = _STD_TRACEBACK_LINE.sub(r"\1, line N", line)
    return line.rstrip()


def normalise_failure_text(text: str, roots: Sequence[str] = ()) -> str:
    prefixes = _root_prefixes(roots)
    clean_lines = _ANSI.sub("", text).splitlines()
    return "\n".join(_normalise_line(line, prefixes) for line in clean_lines).strip()


def _matches_shortened_template(short_line: str, full_line: str) -> bool:
    matches = list(_SHORTENED_TOKEN.finditer(short_line))
    if not matches:
        return False
    parts: list[str] = []
    cursor = 0
    for match in matches:
        tail = match.group(0)[3:]
        if len(tail) < 4 or ("/" not in tail and ".py" not in tail):
            return False
        prefix_chunk = short_line[cursor : match.start()]
        parts.append(re.escape(prefix_chunk))
        if _IN_PATH_PREFIX.search(prefix_chunk):
            parts.append(r"[^\s'\"`,;)\]}]*?" + re.escape(tail))
        else:
            parts.append(r"(?:<root>|<tmp>|\.\.\.|/)[^\s'\"`,;)\]}]*?" + re.escape(tail))
        cursor = match.end()
    parts.append(re.escape(short_line[cursor:]))
    return re.fullmatch("".join(parts), full_line) is not None


def _lines_equivalent(left: str, right: str) -> bool:
    if left == right:
        return True
    if "..." in left and _matches_shortened_template(left, right):
        return True
    return "..." in right and _matches_shortened_template(right, left)


def _normalised_blocks_match(left: str, right: str) -> bool:
    if left == right:
        return True
    left_lines = left.splitlines()
    right_lines = right.splitlines()
    if len(left_lines) != len(right_lines):
        return False
    return all(_lines_equivalent(a, b) for a, b in zip(left_lines, right_lines, strict=True))


def _error_lines(section: Sequence[str]) -> list[str]:
    return [line for line in section if line.lstrip().startswith("E ")]


def _full_blocks_match(entries: Sequence[tuple[str, str]], left: _RunSnapshot, right: _RunSnapshot) -> bool:
    for entry in entries:
        left_summary, left_section = left.blocks.get(entry, ("", []))
        right_summary, right_section = right.blocks.get(entry, ("", []))
        if not left_summary or not right_summary:
            return False
        if bool(left_section) != bool(right_section):
            return False
        left_raw = "\n".join(part for part in (left_summary, *left_section) if part).strip()
        right_raw = "\n".join(part for part in (right_summary, *right_section) if part).strip()
        left_text = normalise_failure_text(left_raw, left.roots)
        right_text = normalise_failure_text(right_raw, right.roots)
        if not _normalised_blocks_match(left_text, right_text):
            return False
    return True


def _first_output_matches(
    first_output: str,
    same_entries: Sequence[tuple[str, str]],
    base_entries: Sequence[tuple[str, str]],
    same_roots: tuple[str, ...],
    base_snapshot: _RunSnapshot,
) -> bool:
    first_entries = parsed_failure_entries(first_output)
    if not suite_failures_explained(first_output, first_entries):
        return False
    if not set(first_entries) <= set(same_entries) or not set(first_entries) <= set(base_entries):
        return False
    first_blocks = _failure_blocks(first_output, first_entries)
    for entry in first_entries:
        first_summary, first_section = first_blocks.get(entry, ("", []))
        base_summary, base_section = base_snapshot.blocks.get(entry, ("", []))
        if not first_summary or not base_summary:
            return False
        # why: initial runs may use --tb=auto while reruns use --tb=short, so compare summary and E-lines.
        first_errors = _error_lines(first_section)
        first_error_text = "\n".join(part for part in (first_summary, *first_errors) if part).strip()
        base_parts = (base_summary, *_error_lines(base_section)) if first_errors else (base_summary,)
        base_error_text = "\n".join(part for part in base_parts if part).strip()
        norm_first = normalise_failure_text(first_error_text, same_roots)
        norm_base = normalise_failure_text(base_error_text, base_snapshot.roots)
        if not _normalised_blocks_match(norm_first, norm_base):
            return False
    return True


def _explained_matching_entries(
    failing_ids: tuple[str, ...], same_output: str, base_output: str
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]] | None:
    if has_setup_or_collection_error(base_output):
        return None
    same_entries = parsed_failure_entries(same_output)
    base_entries = parsed_failure_entries(base_output)
    if not suite_failures_explained(same_output, same_entries) or not suite_failures_explained(
        base_output, base_entries
    ):
        return None
    same_ids = {node_id for _kind, node_id in same_entries}
    if not set(failing_ids) <= same_ids or not set(same_entries) <= set(base_entries):
        return None
    return same_entries, base_entries


def failures_match_base(
    failing_ids: tuple[str, ...],
    diagnosis: Any,
    *,
    workspace: str = "",
    first_output: str = "",
) -> bool:
    if not failing_ids or diagnosis is None:
        return False
    same_env, base = diagnosis.same_env, diagnosis.base
    if not same_env.ran or same_env.passed or not base.ran or base.passed:
        return False
    explained = _explained_matching_entries(failing_ids, same_env.output, base.output)
    if explained is None:
        return False
    same_entries, base_entries = explained
    same_roots = tuple(root for root in (same_env.root, same_env.cwd, workspace) if root)
    base_roots = tuple(root for root in (base.root, base.cwd) if root)
    same_snapshot = _RunSnapshot(_failure_blocks(same_env.output, same_entries), same_roots)
    base_snapshot = _RunSnapshot(_failure_blocks(base.output, base_entries), base_roots)
    if not _full_blocks_match(same_entries, same_snapshot, base_snapshot):
        return False
    return not first_output or _first_output_matches(
        first_output, same_entries, base_entries, same_roots, base_snapshot
    )
