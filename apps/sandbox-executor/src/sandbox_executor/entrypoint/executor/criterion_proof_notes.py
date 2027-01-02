from __future__ import annotations

import importlib
import os
import posixpath
import re
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Any

from sandbox_executor.acceptance_contract import normalised_criterion
from sandbox_executor.entrypoint.executor.commands import _entrypoint_git_runner
from sandbox_executor.entrypoint.executor_impacted_tests import _is_test_module
from sandbox_executor.split_part import split_part_of

PROOF_SECTION_HEADING = "## Acceptance Criteria Proof"
PRESERVATION_WORDS = (
    "keeps",
    "keep",
    "stays",
    "stay",
    "unchanged",
    "as today",
    "preserved",
    "preserve",
    "retains",
    "retain",
    "remains",
    "remain",
    "still",
    "same",
)

_PRESERVATION_PATTERNS = tuple(re.compile(rf"\b{re.escape(term)}\b") for term in PRESERVATION_WORDS)
_FILE_LISTING = ["ls-files", "--cached", "--others", "--exclude-standard", "-z"]
_SECTION_HEADING_RE = re.compile(r"^##\s+acceptance\s+criteria\s+proof\s*$", re.IGNORECASE | re.MULTILINE)
_NEXT_H2_RE = re.compile(r"^##\s+", re.MULTILINE)
_FIELD_NAME_PATTERN = r"(criterion|tests?|entry\s+point|unchanged\s+quote)"
_FIELD_LINE_RE = re.compile(
    rf"^(?:[-*+]\s+)?(?:\*\*)?(?:`{_FIELD_NAME_PATTERN}\s*:`|`?{_FIELD_NAME_PATTERN}`?(?:\*\*)?\s*:)(?:\*\*)?\s*(.*)$",
    re.IGNORECASE,
)
_LIST_PREFIX_RE = re.compile(r"^[-*+]\s+")
_INLINE_STATUS_RE = re.compile(
    r"(?:\s*\((?:passed|pass|failed|fail|skipped|skip|ok|error)\)|\s+(?:--|—|->)\s+(?:passed|pass|failed|fail|skipped|skip|ok|error)\b)",
    re.IGNORECASE,
)
_NO_DOC_COMMENT_TRIGGER_RE = re.compile(r"\b(?:docstrings?|comments?|self[- ]explaining)\b")
_NO_DOC_COMMENT_CLAUSES_RE = re.compile(r"\s*(?:(?<!why):|[;,.]|\band\b|\bor\b|\bexcept\b)\s*")
_NO_DOC_COMMENT_ALLOWED_RE = re.compile(
    r"^(?:"
    r"(?:code|added\s+code|new\s+code|changed\s+code|modified\s+code|added\s+lines|new\s+lines|files?|python\s+files?)\s+"
    r"(?:is|are|must\s+be|stays?|remains?)\s+self[- ]explaining"
    r"|self[- ]explaining(?:\s+code)?"
    r"|(?:(?:code|added\s+code|new\s+code|changed\s+code|modified\s+code|added\s+lines|new\s+lines|files?|python\s+files?)\s+"
    r"(?:has|have|contains?|adds?|includes?)\s+)?"
    r"(?:no|zero|without(?:\s+any)?)\s+(?:new\s+|added\s+|explanatory\s+)?(?:docstrings?|comments?)"
    r"(?:\s+(?:in|on|for)\s+(?:any\s+|all\s+)?(?:new|added|changed|modified|touched|python|shell|code|source|test)?\s*"
    r"(?:code|files?|lines?|modules?|languages?))?"
    r"|(?:for\s+)?(?:#\s*why:?\s*)?comments?"
    r"(?:\s+(?:that|which)\s+(?:record|explain|state|document)\s+a?\s*reasons?\s+(?:the\s+code\s+cannot\s+show)?)?"
    r"|(?:only\s+)?(?:#\s*why:?\s*)?comments?\s+(?:are\s+)?allowed"
    r"|enforced\s+before\s+(?:the\s+)?push"
    r"|which\s+the\s+check\s+before\s+(?:the\s+)?push\s+already\s+(?:decides|checks|enforces)"
    r")$"
)


@dataclass(frozen=True)
class ProofEntry:
    criterion: str
    tests: tuple[str, ...]
    entry_point: str
    unchanged_quote: str = ""


def is_no_docstrings_or_comments_only_criterion(text: str) -> bool:
    cleaned = " ".join(text.replace("`", " ").replace("'", " ").replace('"', " ").lower().split()).rstrip(".")
    if not cleaned or _NO_DOC_COMMENT_TRIGGER_RE.search(cleaned) is None:
        return False
    clauses = [part.strip() for part in _NO_DOC_COMMENT_CLAUSES_RE.split(cleaned) if part.strip()]
    return bool(clauses) and all(_NO_DOC_COMMENT_ALLOWED_RE.fullmatch(clause) is not None for clause in clauses)


def criteria_needing_proof(repo_dir: str, intent_data: Mapping[str, Any] | None) -> tuple[str, ...]:
    if not isinstance(intent_data, Mapping):
        return ()
    raw = intent_data.get("acceptance_criteria")
    if not isinstance(raw, list) or not raw:
        return ()
    candidates = [item.strip() for item in raw if isinstance(item, str) and item.strip()]
    if not candidates:
        return ()
    part = split_part_of(repo_dir, intent_data)
    if part is not None:
        candidates = [item.strip() for item in part.owned_criteria if isinstance(item, str) and item.strip()]
    # why: entrypoint modules must not add a static entrypoint -> flow import edge; load the verdict helper dynamically.
    is_ci_passing_criterion = importlib.import_module(
        "sandbox_executor.flow.review.acceptance_verdict"
    ).is_ci_passing_criterion

    selected: dict[str, str] = {}
    for criterion in candidates:
        if is_ci_passing_criterion(criterion) or is_no_docstrings_or_comments_only_criterion(criterion):
            continue
        selected.setdefault(normalised_criterion(criterion), criterion)
    return tuple(selected.values())


def criterion_proof_prompt_section(
    repo_dir: str, intent_data: Mapping[str, Any] | None, notes_rel: str = "executions/<exec_id>.md"
) -> str:
    criteria = criteria_needing_proof(repo_dir, intent_data)
    if not criteria:
        return ""
    listed = "\n".join(f"- {criterion}" for criterion in criteria)
    return (
        f"\n\n{PROOF_SECTION_HEADING}\n\n"
        f"Every acceptance criterion below requires a proof in `{notes_rel}` under a `{PROOF_SECTION_HEADING}` "
        "section. Add one entry per criterion with:\n"
        "- `Criterion:` the exact criterion text\n"
        "- `Tests:` one or more named tests in `path/to/test_file.py::test_name` format (never a bare file or folder)\n"
        "- `Entry point:` the real entry point the test drives\n"
        "- `Unchanged quote:` optional exact quote from the criterion only when existing behaviour stays unchanged\n\n"
        f"Criteria to prove:\n{listed}"
    )


def _extract_proof_section(notes_text: str) -> str:
    match = _SECTION_HEADING_RE.search(notes_text)
    if match is None:
        return ""
    remainder = notes_text[match.end() :]
    next_heading = _NEXT_H2_RE.search(remainder)
    return remainder[: next_heading.start()] if next_heading is not None else remainder


def _normalised_field_name(raw: str) -> str:
    lowered = " ".join(raw.lower().split())
    if lowered in ("test", "tests"):
        return "tests"
    if lowered == "entry point":
        return "entry_point"
    if lowered == "unchanged quote":
        return "unchanged_quote"
    return "criterion"


def _parse_test_tokens(raw_tests: str) -> tuple[str, ...]:
    cleaned = _INLINE_STATUS_RE.sub("", raw_tests)
    tokens: list[str] = []
    for raw_token in re.split(r"[\s,;]+", cleaned):
        token = raw_token.strip().strip("`'\"").rstrip(",;.")
        if token:
            tokens.append(token)
    return tuple(tokens)


def _build_entry(fields: dict[str, str]) -> ProofEntry | None:
    criterion = " ".join(fields.get("criterion", "").split()).strip()
    if not criterion:
        return None
    tests = _parse_test_tokens(fields.get("tests", ""))
    entry_point = " ".join(fields.get("entry_point", "").split()).strip()
    unchanged_quote = " ".join(fields.get("unchanged_quote", "").split()).strip()
    return ProofEntry(criterion, tests, entry_point, unchanged_quote)


def _flush_entry(entries: list[ProofEntry], current: dict[str, str]) -> None:
    if built := _build_entry(current):
        entries.append(built)
    current.clear()


def parse_proof_entries(notes_text: str) -> tuple[ProofEntry, ...]:
    section = _extract_proof_section(notes_text)
    if not section:
        return ()
    entries: list[ProofEntry] = []
    current: dict[str, str] = {}
    active_field: str | None = None
    for raw_line in section.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("###") or stripped == "---":
            continue
        field_match = _FIELD_LINE_RE.match(stripped)
        if field_match is not None:
            field_name = _normalised_field_name(field_match.group(1) or field_match.group(2))
            if field_name == "criterion" and current:
                _flush_entry(entries, current)
            current[field_name] = field_match.group(3).strip()
            active_field = field_name
            continue
        if active_field is not None:
            continuation = _LIST_PREFIX_RE.sub("", stripped) if active_field == "tests" else stripped
            previous = current.get(active_field, "")
            current[active_field] = f"{previous} {continuation}".strip() if previous else continuation
    if current:
        _flush_entry(entries, current)
    return tuple(entries)


def _normalise_quote_text(text: str) -> str:
    stripped = text.strip().strip("\"'`")
    return " ".join(stripped.replace("`", "").lower().split())


def is_valid_unchanged_quote(criterion: str, quote: str) -> bool:
    norm_quote = _normalise_quote_text(quote)
    if not norm_quote:
        return False
    norm_criterion = _normalise_quote_text(criterion)
    if norm_quote not in norm_criterion:
        return False
    return any(pattern.search(norm_quote) is not None for pattern in _PRESERVATION_PATTERNS)


def normalise_selector(selector: str) -> str:
    file_part, separator, rest = selector.strip().partition("::")
    normalised_file = file_part.replace("\\", "/").removeprefix("./")
    return f"{normalised_file}{separator}{rest}"


def tracked_and_added_files(repo_dir: str) -> frozenset[str]:
    git = _entrypoint_git_runner(repo_dir)
    listed = git(list(_FILE_LISTING)).split("\0")
    return frozenset(path for path in listed if path)


def _validate_selector_syntax(raw: str) -> str | None:
    if not raw or any(char.isspace() for char in raw):
        return "test selector is empty or contains whitespace"
    if raw.startswith("-"):
        return "test selector must not start with a dash"
    if "::" not in raw:
        return "test selector must name a test file and test name (file.py::test_name), not a bare file or folder"
    file_part, test_name = raw.split("::", 1)
    if not test_name.strip():
        return "test selector has no test name after ::"
    if file_part.startswith(("/", "\\")) or ":" in file_part:
        return "test selector must use a repository-relative path"
    return None


def validate_test_selector(selector: str, repo_dir: str, known_files: AbstractSet[str]) -> str | None:
    raw = selector.strip()
    if syntax_error := _validate_selector_syntax(raw):
        return syntax_error
    rel_path = raw.split("::", 1)[0].replace("\\", "/").removeprefix("./")
    normalised = posixpath.normpath(rel_path)
    if normalised in ("", ".", "..") or normalised.startswith("../") or normalised != rel_path:
        return "test selector path escapes or is not normalised inside the repository"
    if not _is_test_module(rel_path):
        return "test selector does not name a test file"
    if rel_path not in known_files or not os.path.isfile(os.path.join(repo_dir, rel_path)):
        return "test file is not a tracked or added file in the repository"
    return None
