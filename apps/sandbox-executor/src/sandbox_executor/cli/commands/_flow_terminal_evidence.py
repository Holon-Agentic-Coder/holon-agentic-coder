from __future__ import annotations

import itertools
import re
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field

from sandbox_executor.acceptance_contract import MET, CriterionVerdict
from sandbox_executor.cli.commands._flow_terminal_record import NO_RECORD_REASON
from sandbox_executor.flow.issue_criteria import (
    STRUCK_RE,
    is_among_intent_criteria,
    normalised_criterion,
    without_paired_markup,
)
from sandbox_executor.flow.issue_criteria import (
    is_superseded as is_superseded,
)
from sandbox_executor.flow.issue_criteria import (
    split_slice_annotation as split_slice_annotation,
)

_URL_RE = re.compile(r"https?://[^\s)\]>\"'`]+")
_KNOWN_EXTENSION = r"\.(?:py|md|json|toml|yaml|yml|sh)"
_BACKTICK_PATH_RE = re.compile(rf"(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+|[A-Za-z0-9_.-]+{_KNOWN_EXTENSION})")
_PATH_CHAR = r"[A-Za-z0-9_.\[\]-]"
_NAMED_BACKTICK_PATH_RE = re.compile(rf"(?:{_PATH_CHAR}+/(?:{_PATH_CHAR}|/)+|{_PATH_CHAR}+{_KNOWN_EXTENSION})")
_FILE_PATH_RE = re.compile(rf"/?(?:{_PATH_CHAR}+/)*{_PATH_CHAR}+{_KNOWN_EXTENSION}")
_ANY_EXTENSION = r"\.[A-Za-z][A-Za-z0-9_-]*"
_SLASHED_FILE_PATH_RE = re.compile(rf"/?(?:{_PATH_CHAR}+/)+{_PATH_CHAR}*{_ANY_EXTENSION}")
_DOTTED_NAME_RE = re.compile(rf"{_PATH_CHAR}*[A-Za-z0-9_-]{_ANY_EXTENSION}")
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
_FOOTNOTE_REFERENCE_RE = re.compile(r"\[\^?\d+\]$")
_EXTENSION_FOOTNOTE_MARK_RE = re.compile(rf"({_KNOWN_EXTENSION})[*\u2020\u2021]+$")
_WORD_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")
_TEST_CI_KEYWORDS = frozenset({"pytest", "tests", "test", "ci", "lint", "check"})
ATTESTED_REASON = "attested_by_comment"
NOT_IN_INTENT_REASON = "not among the acceptance criteria of this intent"
NAMED_FILE_NOT_IN_DIFF_REASON = "named file not in the diff"
ATTESTATION_UNREAD_REASON = "the merged state of the attesting pull request could not be read"
SLICED_REASON = "delivered by its slice card"
RECORDED_MET_REASON = "met by the acceptance check"
CI_NOT_GREEN_REASON = "ci_not_green"
UNVERIFIED_REASONS = frozenset({NO_RECORD_REASON, ATTESTATION_UNREAD_REASON})


@dataclass(frozen=True)
class PullRequestEvidence:
    changed_paths: tuple[str, ...]
    ci_green: bool
    intent_criteria: tuple[str, ...] = ()
    attested_criteria: frozenset[str] = frozenset()
    unconfirmed_attestations: frozenset[str] = frozenset()
    recorded: Mapping[str, CriterionVerdict] = field(default_factory=dict)
    path_exists_at_head: Callable[[str], bool] = lambda _path: False
    slice_card_delivers: Callable[[str, str], bool] = lambda _card, _criterion: False


def _cleaned_path_token(token: str) -> str:
    cleaned = token.replace("`", "")
    for _pass in range(2):
        cleaned = without_paired_markup(cleaned.lstrip(_TOKEN_OPENERS).rstrip(_TOKEN_CLOSERS))
        cleaned = _EXTENSION_FOOTNOTE_MARK_RE.sub(r"\1", _FOOTNOTE_REFERENCE_RE.sub("", cleaned))
    return cleaned.rstrip(_TOKEN_CLOSERS)


@dataclass(frozen=True)
class NamedPaths:
    paths: tuple[str, ...]
    globs: tuple[str, ...]
    dotted_names: tuple[str, ...] = ()


def _is_glob(token: str) -> bool:
    path_shaped = "/" in token or _GLOB_TAIL_RE.search(token) is not None
    return ("*" in token or "?" in token) and path_shaped and _GLOB_TOKEN_RE.fullmatch(token) is not None


def _named_tokens(raw_tokens: Iterable[str], path_re: re.Pattern[str]) -> list[str]:
    cleaned_tokens = (_cleaned_path_token(raw) for raw in raw_tokens)
    path_res = (path_re, _SLASHED_FILE_PATH_RE)
    return [tok for tok in cleaned_tokens if tok and (_is_glob(tok) or any(r.fullmatch(tok) for r in path_res))]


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
    unquoted_words = [part for word in unquoted_text.split() for part in word.split(",")]
    named = _named_tokens(backticked, _NAMED_BACKTICK_PATH_RE)
    named.extend(_named_tokens(unquoted_words, _FILE_PATH_RE))
    named.extend(tok for raw in backticked if (tok := raw.strip().rstrip(".")) and _BACKTICK_PATH_RE.fullmatch(tok))
    named.extend(_target_branch_file_paths(unquoted_text))
    globs = tuple(tok for tok in dict.fromkeys(named) if _is_glob(tok))
    paths = tuple(tok for tok in dict.fromkeys(named) if tok not in globs)
    cleaned_words = (_cleaned_path_token(raw) for raw in (*backticked, *unquoted_words))
    dotted = (tok for tok in cleaned_words if _DOTTED_NAME_RE.fullmatch(tok) and tok not in paths)
    return NamedPaths(paths=paths, globs=globs, dotted_names=tuple(dict.fromkeys(dotted)))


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


def _is_lifted_by_run_only_path(path: str, verdict: CriterionVerdict | None, evidence: PullRequestEvidence) -> bool:
    if verdict is None:
        return False
    run_only_paths = {listed.removeprefix("./") for listed in verdict.run_only_paths}
    plain_path = path.removeprefix("./")
    return plain_path in run_only_paths and evidence.path_exists_at_head(plain_path)


def _unproven_path(text: str, verdict: CriterionVerdict | None, evidence: PullRequestEvidence) -> str | None:
    named = _extract_path_tokens(text)
    changed_paths = list(evidence.changed_paths)
    # why: a dotted name with an unlisted extension may be an attribute, so only a file at head counts as a named path
    files_at_head = (tok for tok in named.dotted_names if evidence.path_exists_at_head(tok.removeprefix("./")))
    unproven_paths = (
        tok
        for tok in itertools.chain(named.paths, files_at_head)
        if not _path_matches_changed(tok, changed_paths) and not _is_lifted_by_run_only_path(tok, verdict, evidence)
    )
    unproven_globs = (glob for glob in named.globs if not _glob_matches_changed(glob, changed_paths))
    return next(unproven_paths, None) or next(unproven_globs, None)


def _has_test_or_ci_wording(text: str) -> bool:
    return not _TEST_CI_KEYWORDS.isdisjoint(map(str.lower, _WORD_RE.findall(text)))


def _verdict_without_diff(text: str, ticked: bool, evidence: PullRequestEvidence) -> tuple[bool, str] | None:
    if ticked and normalised_criterion(text) in evidence.attested_criteria:
        return True, ATTESTED_REASON
    if not is_among_intent_criteria(text, evidence.intent_criteria):
        if ticked and normalised_criterion(text) in evidence.unconfirmed_attestations:
            return False, ATTESTATION_UNREAD_REASON
        return False, NOT_IN_INTENT_REASON
    return None


def _recorded_verdict(text: str, evidence: PullRequestEvidence) -> tuple[bool, str]:
    criterion, slice_target = split_slice_annotation(text)
    if slice_target is not None:
        return evidence.slice_card_delivers(slice_target, criterion), f"{SLICED_REASON}: {slice_target}"
    verdict = evidence.recorded.get(normalised_criterion(text))
    if verdict is not None and verdict.verdict != MET:
        return False, verdict.reason
    if _has_test_or_ci_wording(text) and not evidence.ci_green:
        return False, CI_NOT_GREEN_REASON
    if (unproven := _unproven_path(text, verdict, evidence)) is not None:
        return False, f"{NAMED_FILE_NOT_IN_DIFF_REASON}: {unproven}"
    if verdict is None:
        return False, NO_RECORD_REASON
    return True, RECORDED_MET_REASON


def cited_evidence(text: str, evidence: PullRequestEvidence) -> tuple[str, ...]:
    verdict = evidence.recorded.get(normalised_criterion(STRUCK_RE.sub("", text).strip()))
    return () if verdict is None else tuple(dict.fromkeys((*verdict.evidence, *verdict.run_only_paths)))


def criterion_verdict(text: str, ticked: bool, evidence: PullRequestEvidence) -> tuple[bool, str]:
    live_text = STRUCK_RE.sub("", text).strip()
    settled_without_diff = _verdict_without_diff(live_text, ticked, evidence)
    if settled_without_diff is not None:
        return settled_without_diff
    met, reason = _recorded_verdict(live_text, evidence)
    if not met and ticked and normalised_criterion(live_text) in evidence.unconfirmed_attestations:
        return False, ATTESTATION_UNREAD_REASON
    return met, reason
