from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import NamedTuple

from sandbox_executor.github_rate_limit_wait import GitHubRateLimitWait
from sandbox_executor.redaction import redact_agent_secrets

ACCEPTANCE_SECTIONS = ("acceptance", "check", "gaps to close", "next step", "done when")
RESERVED_RECORD_KEYS = frozenset({"excluded", "full_suite", "maintainer_instruction"})
GH_TIMEOUT_SECONDS = 30
NO_ACCEPTANCE_SECTION = "the issue has no acceptance section"
NO_FULL_SUITE = "the coverage record carries no passing full-suite run"
FULL_SUITE_DEFERRED = "full suite deferred to Stage 3"
# why: the value declares that no run happened before launch, so it is never read as a run result
FULL_SUITE_DECLARED_DEFERRED = "deferred"
RATCHET_AND_BUDGET_FILES = (
    "apps/sandbox-executor/tests/test_complexity_gate.py",
    "apps/sandbox-executor/tests/test_library_sys_exit_guard.py",
    "apps/sandbox-executor/tests/test_no_init_logic.py",
    "apps/sandbox-executor/tests/test_import_cycle_ratchet.py",
    "apps/sandbox-executor/tests/test_broad_except_ratchet.py",
    "apps/sandbox-executor/tests/test_module_budget_guard.py",
    "apps/sandbox-executor/tests/test_silent_except_pass_guard.py",
    "apps/sandbox-executor/tests/test_direct_env_reads_guard.py",
    "apps/sandbox-executor/tests/test_gh_write_guard.py",
    "apps/sandbox-executor/tests/test_holon_dir_guard.py",
    "apps/sandbox-executor/tests/test_review_loop_budget_guard.py",
    "apps/sandbox-executor/tests/test_sandbox_hermetic_guard.py",
    "scripts/check_module_budgets.py",
    "scripts/check_self_explaining.py",
    "scripts/check_shallow_wrappers.py",
    "scripts/check_no_harness_references.py",
    "holon-config/hygiene/module_budgets.json",
    "holon-config/hygiene/whole_tree_ratchets.json",
)

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+(?:\[(?P<mark>[ xX])\]\s*)?(?P<text>.*)$")
_LEADING_MARKER_RE = re.compile(r"^(?:(?:[-*]|\d+[.)])\s+)?(?:\[[ xX]\]\s*)?")
_FENCE_RE = re.compile(r"^ {0,3}(?P<fence>`{3,}|~{3,})")
_BASE_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_ISSUE_REF_RE = re.compile(r"^(?:(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+))?#(?P<number>[1-9][0-9]*)$")
_RATCHET_OR_BUDGET_FILE_NAME_RES = {
    path: re.compile(rf"(?<![\w.-]){re.escape(Path(path).name)}(?![\w-]|\.\w)", re.IGNORECASE)
    for path in RATCHET_AND_BUDGET_FILES
}
_MIN_ACCEPTANCE_HEADING_LEVEL = 2
_MAX_ACCEPTANCE_HEADING_LEVEL = 4
_TICKED_MARKS = ("x", "X")
# why: gh joins the body and comments with NUL so each document is parsed with fresh section and fence state
ISSUE_DOCUMENT_SEPARATOR = "\x00"
_ISSUE_MARKDOWN_JQ = '[.body] + [.comments[].body] | join("\\u0000")'

IssueRunner = Callable[..., subprocess.CompletedProcess[str]]


class CoverageRecordError(ValueError):
    pass


class _AcceptanceItem(NamedTuple):
    text: str
    ticked: bool


def _heading_level_and_text(line: str) -> tuple[int, str] | None:
    match = _HEADING_RE.match(line)
    if match is None:
        return None
    return len(match.group(1)), match.group(2).strip()


def _is_acceptance_heading(level: int, text: str) -> bool:
    within_levels = _MIN_ACCEPTANCE_HEADING_LEVEL <= level <= _MAX_ACCEPTANCE_HEADING_LEVEL
    return within_levels and text.lower().startswith(ACCEPTANCE_SECTIONS)


class _AcceptanceItemCollector:
    def __init__(self) -> None:
        self.items: list[_AcceptanceItem] = []
        self._section_level: int | None = None
        self._current: list[str] | None = None
        self._current_ticked = False

    def flush(self) -> None:
        if self._current is not None:
            text = " ".join(" ".join(self._current).split())
            if text:
                self.items.append(_AcceptanceItem(text, self._current_ticked))
        self._current = None

    def on_heading(self, level: int, text: str) -> None:
        self.flush()
        open_level = self._section_level
        if _is_acceptance_heading(level, text) and (open_level is None or level <= open_level):
            self._section_level = level
        elif open_level is not None and level <= open_level:
            self._section_level = None

    def on_line(self, line: str) -> None:
        if self._section_level is None:
            return
        if (item := _LIST_ITEM_RE.match(line)) is not None:
            self.flush()
            self._current = [item.group("text")]
            self._current_ticked = item.group("mark") in _TICKED_MARKS
        elif not line.strip():
            self.flush()
        elif self._current is not None:
            self._current.append(line.strip())


def _closes_fence(line: str, fence: str) -> bool:
    match = _FENCE_RE.match(line)
    if match is None:
        return False
    marker = match.group("fence")
    return marker[0] == fence[0] and len(marker) >= len(fence) and not line[match.end() :].strip()


def _collect_document_items(markdown: str) -> list[_AcceptanceItem]:
    collector = _AcceptanceItemCollector()
    open_fence: str | None = None
    for line in markdown.splitlines():
        if open_fence is not None:
            if _closes_fence(line, open_fence):
                open_fence = None
            continue
        if (fence := _FENCE_RE.match(line)) is not None:
            collector.flush()
            open_fence = fence.group("fence")
            continue
        heading = _heading_level_and_text(line)
        if heading is None:
            collector.on_line(line)
        else:
            collector.on_heading(*heading)
    collector.flush()
    return collector.items


def _collect_acceptance_items(markdown: str) -> list[_AcceptanceItem]:
    return [item for document in markdown.split(ISSUE_DOCUMENT_SEPARATOR) for item in _collect_document_items(document)]


def parse_acceptance_items(markdown: str, *, include_ticked: bool = True) -> list[str]:
    return [item.text for item in _collect_acceptance_items(markdown) if include_ticked or not item.ticked]


def item_key(text: str) -> str:
    unmarked = _LEADING_MARKER_RE.sub("", text.replace("~~", "").strip())
    return " ".join(unmarked.split()).lower()


def load_coverage_record(path: Path) -> dict[str, object]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CoverageRecordError(f"coverage record {path} is not readable: {exc.strerror or exc}") from exc
    try:
        record = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CoverageRecordError(f"coverage record {path} is not valid JSON: {exc.msg}") from exc
    if not isinstance(record, dict):
        raise CoverageRecordError(f"coverage record {path} is not a JSON object")
    return record


def _has_coverage(value: object) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    return isinstance(value, list) and bool(value)


def _has_exclusion_reason(value: object) -> bool:
    reason = value.get("reason") if isinstance(value, dict) else None
    return isinstance(reason, str) and bool(reason.strip())


def _covered_keys(record: Mapping[str, object]) -> set[str]:
    return {
        item_key(key)
        for key, value in record.items()
        if isinstance(key, str) and key not in RESERVED_RECORD_KEYS and _has_coverage(value)
    }


def _excluded_keys(record: Mapping[str, object]) -> set[str]:
    excluded = record.get("excluded")
    if not isinstance(excluded, dict):
        return set()
    return {item_key(key) for key, value in excluded.items() if isinstance(key, str) and _has_exclusion_reason(value)}


def coverage_errors(items: Sequence[str], record: Mapping[str, object]) -> list[str]:
    accounted_for = _covered_keys(record) | _excluded_keys(record)
    return [
        f"acceptance item is not covered or excluded with a reason: {item}"
        for item in items
        if item_key(item) not in accounted_for
    ]


_FULL_SUITE_FIELD_CHECKS: tuple[tuple[str, Callable[[object], bool], str], ...] = (
    ("base_sha", lambda v: isinstance(v, str) and _BASE_SHA_RE.fullmatch(v) is not None, "a 7 to 40 hex commit sha"),
    ("exit_code", lambda v: isinstance(v, int) and not isinstance(v, bool) and v == 0, "0"),
    ("failed", lambda v: isinstance(v, int) and not isinstance(v, bool) and v == 0, "0"),
    ("passed", lambda v: isinstance(v, int) and not isinstance(v, bool) and v > 0, "a positive integer"),
)


def full_suite_errors(record: Mapping[str, object], *, missing_run_excused: bool = False) -> list[str]:
    if "full_suite" not in record:
        return [] if missing_run_excused else [NO_FULL_SUITE]
    full_suite = record["full_suite"]
    if full_suite == FULL_SUITE_DECLARED_DEFERRED:
        return []
    if not isinstance(full_suite, dict):
        return ["full_suite is not an object"]
    return [
        f"full_suite.{field} must be {expectation}, got {full_suite.get(field)!r}"
        for field, is_passing, expectation in _FULL_SUITE_FIELD_CHECKS
        if not is_passing(full_suite.get(field))
    ]


def ratchet_errors(items: Sequence[str], record: Mapping[str, object]) -> list[str]:
    instruction = record.get("maintainer_instruction")
    if isinstance(instruction, str) and instruction.strip():
        return []
    errors: list[str] = []
    for item in items:
        named_files = [path for path, name_re in _RATCHET_OR_BUDGET_FILE_NAME_RES.items() if name_re.search(item)]
        if named_files:
            errors.append(
                "ratchet or budget acceptance item needs a recorded maintainer instruction for "
                f"{', '.join(named_files)}: {item}"
            )
    return errors


def _gh_issue_view_argv(ref: str) -> list[str]:
    match = _ISSUE_REF_RE.fullmatch(ref)
    if match is None:
        raise CoverageRecordError(f"issue reference {ref!r} is not <owner>/<repo>#<N> or #<N>")
    argv = ["gh", "issue", "view", match.group("number")]
    if (repo := match.group("repo")) is not None:
        argv.extend(["--repo", repo])
    argv.extend(["--json", "body,comments", "--jq", _ISSUE_MARKDOWN_JQ])
    return argv


def fetch_issue_markdown(ref: str, *, run: IssueRunner = subprocess.run) -> str:
    argv = _gh_issue_view_argv(ref)
    try:
        completed = GitHubRateLimitWait(run)(
            argv, capture_output=True, text=True, timeout=GH_TIMEOUT_SECONDS, check=False
        )
    except FileNotFoundError as exc:
        raise CoverageRecordError(f"gh is not installed; cannot fetch issue {ref}") from exc
    except subprocess.TimeoutExpired as exc:
        raise CoverageRecordError(f"gh issue view {ref} timed out after {GH_TIMEOUT_SECONDS} seconds") from exc
    if completed.returncode != 0:
        gh_diagnostic = redact_agent_secrets((completed.stderr or "").strip())
        raise CoverageRecordError(f"gh issue view {ref} failed: {gh_diagnostic}")
    return completed.stdout


def issue_coverage_errors(
    issue_markdown: str, record: Mapping[str, object], *, defer_full_suite: bool = False
) -> list[str]:
    suite_errors = full_suite_errors(record, missing_run_excused=defer_full_suite)
    items = _collect_acceptance_items(issue_markdown)
    if not items:
        return [NO_ACCEPTANCE_SECTION, *suite_errors]
    open_items = [item.text for item in items if not item.ticked]
    return [*coverage_errors(open_items, record), *suite_errors, *ratchet_errors(open_items, record)]
