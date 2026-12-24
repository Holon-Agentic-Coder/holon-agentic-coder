from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import PurePosixPath

from sandbox_executor.flow.pr_changed_files import PullRequestPatch
from sandbox_executor.git_paths import is_metadata_path
from sandbox_executor.pr_patch_paths import patch_paths

UNREADABLE_PATCH_REASON = "pr_diff_unavailable"
_STRUCK = re.compile(r"~~.*?~~")
_SLICE_SUFFIX = re.compile(r"\(slice: [^)]*\)$")
_URL_RE = re.compile(r"https?://[^\s)\]>\"'`]+")
_KNOWN_EXTENSION = r"\.(?:py|md|json|toml|yaml|yml|sh)"
_BACKTICK_PATH_RE = re.compile(rf"(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+|[A-Za-z0-9_.-]+{_KNOWN_EXTENSION})")
_PATH_CHAR = r"[A-Za-z0-9_.\[\]-]"
_NAMED_BACKTICK_PATH_RE = re.compile(rf"(?:{_PATH_CHAR}+/(?:{_PATH_CHAR}|/)+|{_PATH_CHAR}+{_KNOWN_EXTENSION})")
_FILE_PATH_RE = re.compile(rf"/?(?:{_PATH_CHAR}+/)*{_PATH_CHAR}+{_KNOWN_EXTENSION}")
_GLOB_TOKEN_RE = re.compile(r"[A-Za-z0-9_.\[\]*?/-]+")
_GLOB_TAIL_RE = re.compile(rf"(?:{_KNOWN_EXTENSION}|\.\*)$")
_GLOB_WILDCARD_RE = re.compile(r"(\*\*/?|\*|\?)")
_GLOB_WILDCARD_PATTERNS = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}
_PATH_RUN_RE = re.compile(r"[A-Za-z0-9_./-]+")
_EXTENSION_END_RE = re.compile(rf"(?<=[A-Za-z0-9_.-]){_KNOWN_EXTENSION}\b")
_DOUBLE_SLASH_RE = re.compile(r"/(?=/)")
_BACKTICK_TOKEN_RE = re.compile(r"`([^`\n]+)`")
_TOKEN_OPENERS = "(\"'\u201c\u2018"
_TOKEN_CLOSERS = ".,;:!?()\"'\u201d\u2019"
_PAIRED_MARKUP = ("**", "__", "*", "_")
_FOOTNOTE_REFERENCE_RE = re.compile(r"\[\^?\d+\]$")
_EXTENSION_FOOTNOTE_MARK_RE = re.compile(rf"({_KNOWN_EXTENSION})[*\u2020\u2021]+$")
_FILE_HEADER_PREFIXES = ("+++ a/", "+++ b/", "+++ /dev/null")
_REUSE_IMPORT_PATH_RE = re.compile(r"\b(?:reuses?|imports?)\s+`?([A-Za-z0-9_./-]+)`?", re.IGNORECASE)
_SYMBOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
_WORD_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")
_TEST_CI_KEYWORDS = frozenset({"pytest", "tests", "test", "ci", "lint", "check"})
_TEST_FILE_NAME_PATTERNS = ("test_*.py", "*_test.py")
_GIT_FILE_HEADER_RE = re.compile(r"^(?=diff --git )", re.MULTILINE)
_HUNK_LINE_PREFIXES = ("@@", "+", "-", " ", "\\")
_MIN_PARTIAL_MATCH_WORDS = 3
_NOTHING_LIVE_RE = re.compile(r"[\W_]*")
_SUPERSEDED_BY_REFERENCE_RE = re.compile(
    r"[(\[]?superseded by (?:(?:PR )?#[1-9]\d*|https?://[^\s)\]]+|maintainer decision \d{4}-\d{2}-\d{2})[)\].,;:!]*",
    re.IGNORECASE,
)
ATTESTED_REASON = "attested_by_comment"
NOT_IN_INTENT_REASON = "not among the acceptance criteria of this intent"
NO_CHANGED_TEST_FILE_REASON = "no changed test file in the diff"
NO_CHECKABLE_EVIDENCE_REASON = "the diff holds no checkable evidence"
NAMED_FILE_NOT_IN_DIFF_REASON = "named file not in the diff"
ATTESTATION_UNREAD_REASON = "the merged state of the attesting pull request could not be read"
UNVERIFIED_REASONS = frozenset({UNREADABLE_PATCH_REASON, NO_CHECKABLE_EVIDENCE_REASON, ATTESTATION_UNREAD_REASON})


@dataclass(frozen=True)
class PullRequestEvidence:
    changed_paths: tuple[str, ...]
    patch: PullRequestPatch
    ci_green: bool
    intent_criteria: tuple[str, ...] = ()
    attested_criteria: frozenset[str] = frozenset()
    unconfirmed_attestations: frozenset[str] = frozenset()


def _without_paired_markup(token: str) -> str:
    for _layer in range(2):
        marker = next(
            (m for m in _PAIRED_MARKUP if len(token) > 2 * len(m) and token.startswith(m) and token.endswith(m)), None
        )
        if marker is not None:
            token = token[len(marker) : -len(marker)]
        elif token.startswith("[") and token.endswith("]"):
            token = token[1:-1]
    return token


def _cleaned_path_token(token: str) -> str:
    cleaned = token.replace("`", "")
    for _pass in range(2):
        cleaned = _without_paired_markup(cleaned.lstrip(_TOKEN_OPENERS).rstrip(_TOKEN_CLOSERS))
        cleaned = _EXTENSION_FOOTNOTE_MARK_RE.sub(r"\1", _FOOTNOTE_REFERENCE_RE.sub("", cleaned))
    return cleaned.rstrip(_TOKEN_CLOSERS)


@dataclass(frozen=True)
class NamedPaths:
    paths: tuple[str, ...]
    globs: tuple[str, ...]


def _is_glob(token: str) -> bool:
    path_shaped = "/" in token or _GLOB_TAIL_RE.search(token) is not None
    return ("*" in token or "?" in token) and path_shaped and _GLOB_TOKEN_RE.fullmatch(token) is not None


def _named_tokens(raw_tokens: Iterable[str], path_re: re.Pattern[str]) -> list[str]:
    cleaned_tokens = (_cleaned_path_token(raw) for raw in raw_tokens)
    return [tok for tok in cleaned_tokens if tok and (_is_glob(tok) or path_re.fullmatch(tok))]


def _target_branch_file_paths(text: str) -> list[str]:
    # why: findall of the target branch file path pattern backtracks quadratically on a long run without an extension
    extension_ends = list(_EXTENSION_END_RE.finditer(text))
    dots, ends = [m.start() for m in extension_ends], [m.end() for m in extension_ends]
    double_slashes = [m.start() for m in _DOUBLE_SLASH_RE.finditer(text)] + [len(text)]
    found: list[str] = []
    for run in _PATH_RUN_RE.finditer(text):
        start, run_end = run.span()
        while start < run_end:
            chain_end = min(run_end, double_slashes[bisect_left(double_slashes, start)])
            last = bisect_right(ends, chain_end) - 1
            if text[start] != "/" and last >= 0 and dots[last] > start:
                found.append(text[start : ends[last]])
                start = ends[last]
            else:
                next_slash = text.find("/", start, run_end)
                start = run_end if next_slash < 0 else next_slash + 1
    return found


def _extract_path_tokens(text: str) -> NamedPaths:
    cleaned = _URL_RE.sub(" ", text)
    backticked = _BACKTICK_TOKEN_RE.findall(cleaned)
    unquoted_text = _BACKTICK_TOKEN_RE.sub(" ", cleaned)
    named = _named_tokens(backticked, _NAMED_BACKTICK_PATH_RE)
    named.extend(_named_tokens((part for word in unquoted_text.split() for part in word.split(",")), _FILE_PATH_RE))
    named.extend(tok for raw in backticked if (tok := raw.strip().rstrip(".")) and _BACKTICK_PATH_RE.fullmatch(tok))
    named.extend(_target_branch_file_paths(unquoted_text))
    globs = tuple(tok for tok in dict.fromkeys(named) if _is_glob(tok))
    return NamedPaths(paths=tuple(tok for tok in dict.fromkeys(named) if tok not in globs), globs=globs)


def _extract_symbol_tokens(text: str, path_tokens: tuple[str, ...]) -> list[str]:
    path_set = set(path_tokens)
    tokens = [
        tok
        for raw in _BACKTICK_TOKEN_RE.findall(_URL_RE.sub(" ", text))
        if (tok := raw.strip()) not in path_set
        and "/" not in tok
        and not _BACKTICK_PATH_RE.fullmatch(tok)
        and _SYMBOL_RE.fullmatch(tok)
    ]
    return list(dict.fromkeys(tokens))


def _extract_reused_path_tokens(text: str, path_tokens: tuple[str, ...]) -> set[str]:
    path_set = set(path_tokens)
    cleaned = _URL_RE.sub(" ", text)
    return {tok for raw in _REUSE_IMPORT_PATH_RE.findall(cleaned) if (tok := raw.rstrip(".")) in path_set}


def _path_matches_changed(tok: str, changed_paths: list[str]) -> bool:
    clean = tok.lstrip("./")
    if tok.endswith("/"):
        dir_base = clean.rstrip("/")
        if not dir_base:
            return False
        dir_prefix = f"{dir_base}/"
        return any(p.startswith(dir_prefix) or f"/{dir_prefix}" in p for p in changed_paths)
    return any(p == clean or p.endswith(f"/{clean}") for p in changed_paths)


def _glob_matches_changed(glob: str, changed_paths: list[str]) -> bool:
    parts = _GLOB_WILDCARD_RE.split(glob.lstrip("./"))
    whole_or_suffix = re.compile("(?:.*/)?" + "".join(_GLOB_WILDCARD_PATTERNS.get(p, re.escape(p)) for p in parts))
    return any(whole_or_suffix.fullmatch(path) for path in changed_paths)


def _reused_path_in_diff(tok: str, diff_text: str) -> bool:
    if not diff_text:
        return False
    clean = tok.lstrip("./")
    stem = PurePosixPath(clean).stem
    return clean in diff_text or (bool(stem) and stem != "__init__" and stem in diff_text)


def _unproven_paths(named: NamedPaths, changed_paths: list[str], reused_paths: set[str], diff_text: str) -> list[str]:
    unproven = [
        tok
        for tok in named.paths
        if not _path_matches_changed(tok, changed_paths)
        and not (tok in reused_paths and _reused_path_in_diff(tok, diff_text))
    ]
    return unproven + [glob for glob in named.globs if not _glob_matches_changed(glob, changed_paths)]


def _is_metadata_file_diff(file_diff: str) -> bool:
    paths = patch_paths(file_diff)
    return bool(paths) and all(map(is_metadata_path, paths))


def _listing_outside_metadata_files(listing: str) -> str:
    kept: list[str] = []
    in_metadata_file = False
    follows_file_name = False
    for line in listing.split("\n"):
        is_file_name = bool(line) and not line.startswith(_HUNK_LINE_PREFIXES)
        if is_file_name:
            in_metadata_file = is_metadata_path(line) and (in_metadata_file or not follows_file_name)
        follows_file_name = is_file_name
        if not in_metadata_file:
            kept.append(line)
    return "\n".join(kept)


def _patch_outside_metadata_files(patch: PullRequestPatch) -> PullRequestPatch:
    file_diffs = _GIT_FILE_HEADER_RE.split(patch.text)
    if len(file_diffs) == 1:
        # why: the files listing read for a too large pull request names each file on a line before its hunks
        return replace(patch, text=_listing_outside_metadata_files(patch.text))
    return replace(patch, text="".join(diff for diff in file_diffs if not _is_metadata_file_diff(diff)))


def _added_text(diff_text: str) -> str:
    added_lines = (
        line[1:]
        for line in diff_text.split("\n")
        if line.startswith("+") and not line.startswith(_FILE_HEADER_PREFIXES)
    )
    return "\n".join(added_lines)


def _missing_symbol(symbols: list[str], diff_text: str, changed_paths: list[str]) -> str | None:
    haystack = f"{_added_text(diff_text)}\n" + "\n".join(path for path in changed_paths if not is_metadata_path(path))
    return next((sym for sym in symbols if sym not in haystack), None)


def _evaluate_path_box(
    text: str, named: NamedPaths, changed_paths: list[str], patch: PullRequestPatch
) -> tuple[bool, str]:
    reused_paths = _extract_reused_path_tokens(text, named.paths)
    unproven = _unproven_paths(named, changed_paths, reused_paths, patch.text)
    definitely_missing = [tok for tok in unproven if patch.unread_reason is None or tok not in reused_paths]
    if definitely_missing:
        return False, f"{NAMED_FILE_NOT_IN_DIFF_REASON}: {definitely_missing[0]}"
    return (False, UNREADABLE_PATCH_REASON) if unproven else (True, "changed_path_matched")


def split_slice_annotation(text: str) -> tuple[str, str | None]:
    stripped = text.strip()
    annotation = _SLICE_SUFFIX.search(stripped)
    if annotation is None:
        return stripped, None
    target = annotation.group(0).removeprefix("(slice:").removesuffix(")").strip()
    return stripped[: annotation.start()].rstrip(), target or None


def normalised_criterion(text: str) -> str:
    live_wording = _STRUCK.sub("", text).replace("`", "")
    single_spaced = " ".join(live_wording.split()).removesuffix(".")
    without_annotation, _slice_target = split_slice_annotation(single_spaced)
    return without_annotation.removesuffix(".")


def is_superseded(text: str) -> bool:
    if _STRUCK.match(text.lstrip()) is None:
        return False
    remainder, _slice_target = split_slice_annotation(_STRUCK.sub("", text).strip())
    live_remainder = _without_paired_markup(remainder)
    return any(form.fullmatch(live_remainder) for form in (_NOTHING_LIVE_RE, _SUPERSEDED_BY_REFERENCE_RE))


def _is_among_intent_criteria(text: str, intent_criteria: tuple[str, ...]) -> bool:
    if not intent_criteria:
        return True
    criterion = normalised_criterion(text)
    if not criterion:
        return False
    listed_criteria = [normalised_criterion(listed) for listed in intent_criteria]
    if criterion in listed_criteria:
        return True
    if len(criterion.split()) < _MIN_PARTIAL_MATCH_WORDS:
        return False
    whole_words = re.compile(rf"(?<!\w){re.escape(criterion)}(?!\w)")
    return any(whole_words.search(listed) for listed in listed_criteria)


def _is_test_file(path: str) -> bool:
    parsed = PurePosixPath(path)
    return "tests" in parsed.parts[:-1] or any(parsed.match(pattern) for pattern in _TEST_FILE_NAME_PATTERNS)


def _has_test_or_ci_wording(text: str) -> bool:
    return not _TEST_CI_KEYWORDS.isdisjoint(map(str.lower, _WORD_RE.findall(text)))


def _checkable_symbols(text: str, path_tokens: tuple[str, ...]) -> list[str]:
    return [sym for sym in _extract_symbol_tokens(text, path_tokens) if sym.lower() not in _TEST_CI_KEYWORDS]


def _unmet_test_wording_reason(evidence: PullRequestEvidence) -> str | None:
    if not any(map(_is_test_file, evidence.changed_paths)):
        return NO_CHANGED_TEST_FILE_REASON
    return None if evidence.ci_green else "ci_not_green"


def _diff_verdict(text: str, evidence: PullRequestEvidence) -> tuple[bool, str]:
    changed_paths = list(evidence.changed_paths)
    patch = _patch_outside_metadata_files(evidence.patch)
    named = _extract_path_tokens(text)
    path_tokens = named.paths + named.globs
    symbols = _checkable_symbols(text, named.paths)
    test_worded = not path_tokens and _has_test_or_ci_wording(text)
    if path_tokens:
        path_verdict = _evaluate_path_box(text, named, changed_paths, patch)
        if not path_verdict[0]:
            return path_verdict
    if missing_sym := _missing_symbol(symbols, patch.text, changed_paths):
        patch_read_completely = patch.unread_reason is None
        return False, f"missing symbol in diff: {missing_sym}" if patch_read_completely else UNREADABLE_PATCH_REASON
    if test_worded and (unmet_reason := _unmet_test_wording_reason(evidence)):
        return False, unmet_reason
    if not (path_tokens or symbols or test_worded):
        return False, NO_CHECKABLE_EVIDENCE_REASON
    return True, "changed_path_matched" if path_tokens else "diff_evidence_matched"


def _verdict_without_diff(text: str, ticked: bool, evidence: PullRequestEvidence) -> tuple[bool, str] | None:
    if ticked and normalised_criterion(text) in evidence.attested_criteria:
        return True, ATTESTED_REASON
    if not _is_among_intent_criteria(text, evidence.intent_criteria):
        if ticked and normalised_criterion(text) in evidence.unconfirmed_attestations:
            return False, ATTESTATION_UNREAD_REASON
        return False, NOT_IN_INTENT_REASON
    return None


def criterion_verdict(text: str, ticked: bool, evidence: PullRequestEvidence) -> tuple[bool, str]:
    live_text = _STRUCK.sub("", text).strip()
    settled_without_diff = _verdict_without_diff(live_text, ticked, evidence)
    if settled_without_diff is not None:
        return settled_without_diff
    met, reason = _diff_verdict(live_text, evidence)
    if not met and ticked and normalised_criterion(live_text) in evidence.unconfirmed_attestations:
        return False, ATTESTATION_UNREAD_REASON
    return met, reason


def needs_full_patch(criteria: Iterable[tuple[str, bool]], evidence: PullRequestEvidence) -> bool:
    for text, ticked in criteria:
        live_text = _STRUCK.sub("", text).strip()
        if _verdict_without_diff(live_text, ticked, evidence) is not None:
            continue
        path_tokens = _extract_path_tokens(live_text).paths
        if _extract_reused_path_tokens(live_text, path_tokens) or _checkable_symbols(live_text, path_tokens):
            return True
    return False
