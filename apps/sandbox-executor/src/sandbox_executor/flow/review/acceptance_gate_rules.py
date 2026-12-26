from __future__ import annotations

import importlib
import re
import sys
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from sandbox_executor.acceptance_contract import MET, CriterionVerdict, is_test_or_ci_criterion
from sandbox_executor.flow.criterion_evidence import UNTICKED_WITHOUT_NEW_EVIDENCE_REASON, repeats_earlier_met_report
from sandbox_executor.flow.issue_criteria import (
    STRUCK_RE,
    is_among_intent_criteria,
    normalised_criterion,
    split_slice_annotation,
    without_paired_markup,
)
from sandbox_executor.flow.review.acceptance_verdict import (
    LEADING_DOT_SEGMENTS_RE,
    MISSING_TEST_REASON,
    OPEN_FOR_PERSON_REASON,
    decide_without_cited_evidence,
    evidence_item_exists_at_head,
    missing_named_test,
    path_matches_changed,
    validate_met_evidence,
)

NO_RECORD_REASON = "no acceptance check verdict covers this head"
ATTESTED_REASON = "attested_by_comment"
NOT_IN_INTENT_REASON = "not among the acceptance criteria of this intent"
NAMED_FILE_NOT_IN_DIFF_REASON = "named file not in the diff"
ATTESTATION_UNREAD_REASON = "the merged state of the attesting pull request could not be read"
SLICED_REASON = "delivered by its slice card"
RECORDED_MET_REASON = "met by the acceptance check"
CI_NOT_GREEN_REASON = "ci_not_green"
UNVERIFIED_REASONS = frozenset({NO_RECORD_REASON, ATTESTATION_UNREAD_REASON})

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
_NON_FILE_ABBREVIATIONS = frozenset({"e.g", "i.e"})
_KNOWN_FILE_EXTENSIONS = frozenset(
    re.findall(
        r"\S+",
        "py pyi pyx pxd java kt kts scala groovy gradle cs fs vb rs c h cc cpp cxx hpp hxx go zig swift m mm nim v "
        "js jsx ts tsx mjs cjs html htm css scss sass less vue svelte rb php pl pm lua r jl ex exs erl hrl hs ml mli "
        "clj cljs sh bash zsh fish ps1 bat cmd proto graphql gql sql avro thrift capnp fbs json jsonl ndjson json5 "
        "jsonc yaml yml toml ini cfg conf env xml xsd xsl csv tsv parquet hcl tf tfvars nix dhall cue md markdown mdx "
        "rst txt adoc tex org dockerfile mk cmake bazel bzl lock patch diff svg png jpg jpeg gif webp ico pdf",
    )
)
_SAFE_STDLIB_MODULES = frozenset(
    re.findall(
        r"\S+",
        "argparse ast asyncio base64 bisect builtins collections contextlib copy csv dataclasses datetime decimal "
        "difflib enum errno fnmatch functools glob hashlib heapq html http importlib inspect io ipaddress itertools "
        "json logging math multiprocessing operator os pathlib pickle platform pprint queue random re secrets shlex "
        "shutil signal socket sqlite3 ssl stat string struct subprocess sys tempfile textwrap threading time tomllib "
        "traceback types typing urllib uuid warnings xml",
    )
)


@dataclass(frozen=True)
class PullRequestEvidence:
    changed_paths: tuple[str, ...]
    ci_green: bool
    intent_criteria: tuple[str, ...] = ()
    attested_criteria: frozenset[str] = frozenset()
    unconfirmed_attestations: frozenset[str] = frozenset()
    recorded: Mapping[str, CriterionVerdict] = field(default_factory=dict)
    path_exists_at_head: Callable[[str], bool] = lambda _path: False
    file_exists_at_head: Callable[[str], bool] = lambda _path: False
    tracked_paths_at_head: Callable[[], Iterable[str]] = tuple
    test_exists_at_head: Callable[[str], bool] = lambda _item: False
    slice_card_delivers: Callable[[str, str], bool] = lambda _card, _criterion: False
    deleted_or_renamed_paths: tuple[str, ...] = ()
    is_code_name: Callable[[str], bool] = lambda _token: False


@dataclass(frozen=True)
class NamedPaths:
    paths: tuple[str, ...]
    globs: tuple[str, ...]
    dotted_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class _PathCheck:
    unmet: str | None = None
    undecided: str | None = None


def _cleaned_path_token(token: str) -> str:
    cleaned = token.replace("`", "")
    for _pass in range(2):
        cleaned = without_paired_markup(cleaned.lstrip(_TOKEN_OPENERS).rstrip(_TOKEN_CLOSERS))
        cleaned = _EXTENSION_FOOTNOTE_MARK_RE.sub(r"\1", _FOOTNOTE_REFERENCE_RE.sub("", cleaned))
    return cleaned.rstrip(_TOKEN_CLOSERS)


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


def _is_dotted_candidate(raw: str, tok: str, paths: tuple[str, ...]) -> bool:
    if not tok or tok in paths or "/" in tok or tok.lower() in _NON_FILE_ABBREVIATIONS:
        return False
    if raw.rstrip(".,;:!?\"'").endswith("()"):
        return False
    return _DOTTED_NAME_RE.fullmatch(tok) is not None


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
    dotted = (
        tok
        for raw in (*backticked, *unquoted_words)
        if _is_dotted_candidate(raw, tok := _cleaned_path_token(raw), paths)
    )
    return NamedPaths(paths=paths, globs=globs, dotted_names=tuple(dict.fromkeys(dotted)))


def _glob_matches_changed(glob: str, changed_paths: list[str]) -> bool:
    parts = _GLOB_WILDCARD_RE.split(LEADING_DOT_SEGMENTS_RE.sub("", glob))
    whole_or_suffix = re.compile("(?:.*/)?" + "".join(_GLOB_WILDCARD_PATTERNS.get(p, re.escape(p)) for p in parts))
    return any(whole_or_suffix.fullmatch(path) for path in changed_paths)


def _is_lifted_by_run_only_path(path: str, verdict: CriterionVerdict | None, evidence: PullRequestEvidence) -> bool:
    plain = path.removeprefix("./")
    return (
        verdict is not None
        and plain in {listed.removeprefix("./") for listed in verdict.run_only_paths}
        and evidence.path_exists_at_head(plain)
    )


def _is_stdlib_code_name(token: str) -> bool:
    left, dot, right = token.partition(".")
    if not (dot and left.isidentifier() and right.isidentifier() and left in _SAFE_STDLIB_MODULES):
        return False
    try:
        mod = sys.modules.get(left) or importlib.import_module(left)
    except ImportError:
        return False
    return hasattr(mod, right)


def _check_dotted_names(
    dotted_names: tuple[str, ...],
    all_pr_paths: list[str],
    verdict: CriterionVerdict | None,
    evidence: PullRequestEvidence,
) -> _PathCheck:
    undecided: str | None = None
    for tok in dotted_names:
        if path_matches_changed(tok, all_pr_paths) or _is_lifted_by_run_only_path(tok, verdict, evidence):
            continue
        if evidence.path_exists_at_head(tok.removeprefix("./")):
            return _PathCheck(unmet=tok)
        if _is_stdlib_code_name(tok) or evidence.is_code_name(tok):
            continue
        _stem, dot, ext = tok.rpartition(".")
        if dot and ext.lower() in _KNOWN_FILE_EXTENSIONS:
            return _PathCheck(unmet=tok)
        undecided = undecided or tok
    return _PathCheck(undecided=undecided)


def _check_named_paths(text: str, verdict: CriterionVerdict | None, evidence: PullRequestEvidence) -> _PathCheck:
    named = _extract_path_tokens(text)
    all_pr_paths = [*evidence.changed_paths, *evidence.deleted_or_renamed_paths]
    unproven = next(
        (
            p
            for p in named.paths
            if not (path_matches_changed(p, all_pr_paths) or _is_lifted_by_run_only_path(p, verdict, evidence))
        ),
        None,
    ) or next((g for g in named.globs if not _glob_matches_changed(g, all_pr_paths)), None)
    if unproven:
        return _PathCheck(unmet=unproven)
    return _check_dotted_names(named.dotted_names, all_pr_paths, verdict, evidence)


def _verdict_without_diff(text: str, ticked: bool, evidence: PullRequestEvidence) -> tuple[bool, str] | None:
    if ticked and normalised_criterion(text) in evidence.attested_criteria:
        return True, ATTESTED_REASON
    criterion, slice_target = split_slice_annotation(text)
    if slice_target is not None:
        return evidence.slice_card_delivers(slice_target, criterion), f"{SLICED_REASON}: {slice_target}"
    if not is_among_intent_criteria(text, evidence.intent_criteria):
        if ticked and normalised_criterion(text) in evidence.unconfirmed_attestations:
            return False, ATTESTATION_UNREAD_REASON
        return False, NOT_IN_INTENT_REASON
    return None


def _apply_path_check(path_check: _PathCheck, verdict: CriterionVerdict | None) -> tuple[bool, str]:
    if path_check.unmet is not None:
        return False, f"{NAMED_FILE_NOT_IN_DIFF_REASON}: {path_check.unmet}"
    if verdict is None:
        return False, NO_RECORD_REASON
    if path_check.undecided is not None:
        return False, f"{OPEN_FOR_PERSON_REASON}: {path_check.undecided}"
    return True, RECORDED_MET_REASON


def _evidence_lookup(evidence: PullRequestEvidence) -> Callable[[str], bool]:
    return partial(
        evidence_item_exists_at_head,
        changed_paths=evidence.changed_paths,
        deleted_or_renamed_paths=evidence.deleted_or_renamed_paths,
        file_exists_at_head=evidence.file_exists_at_head,
        test_exists_at_head=evidence.test_exists_at_head,
    )


def _recorded_verdict(text: str, evidence: PullRequestEvidence) -> tuple[bool, str]:
    verdict = evidence.recorded.get(normalised_criterion(text))
    decided = None if verdict is None else decide_without_cited_evidence(text, verdict, evidence.ci_green)
    if decided is not None and not decided[0]:
        return decided
    if decided is not None:
        missing_test = missing_named_test(
            text,
            changed_paths=[*evidence.changed_paths, *evidence.deleted_or_renamed_paths],
            evidence_exists_at_head=_evidence_lookup(evidence),
            tracked_paths_at_head=evidence.tracked_paths_at_head,
        )
        return missing_test is None, f"{MISSING_TEST_REASON}: {missing_test}" if missing_test else RECORDED_MET_REASON
    if verdict is not None and verdict.verdict != MET:
        return False, verdict.reason
    if is_test_or_ci_criterion(text) and not evidence.ci_green:
        return False, CI_NOT_GREEN_REASON
    path_met, path_reason = _apply_path_check(_check_named_paths(text, verdict, evidence), verdict)
    if not path_met or verdict is None:
        return path_met, path_reason
    valid_evidence, evidence_reason = validate_met_evidence(
        verdict,
        evidence_exists_at_head=_evidence_lookup(evidence),
        path_exists_at_head=evidence.path_exists_at_head,
    )
    return (True, path_reason) if valid_evidence else (False, evidence_reason)


def cited_evidence(text: str, evidence: PullRequestEvidence, *, with_run_only: bool = True) -> tuple[str, ...]:
    verdict = evidence.recorded.get(normalised_criterion(STRUCK_RE.sub("", text).strip()))
    if verdict is None:
        return ()
    return tuple(dict.fromkeys((*verdict.evidence, *(verdict.run_only_paths if with_run_only else ()))))


def criterion_verdict(text: str, ticked: bool, evidence: PullRequestEvidence) -> tuple[bool, str]:
    live_text = STRUCK_RE.sub("", text).strip()
    settled_without_diff = _verdict_without_diff(live_text, ticked, evidence)
    if settled_without_diff is not None:
        return settled_without_diff
    met, reason = _recorded_verdict(live_text, evidence)
    if not met and ticked and normalised_criterion(live_text) in evidence.unconfirmed_attestations:
        return False, ATTESTATION_UNREAD_REASON
    return met, reason


def evaluate_boxes(
    raw_boxes: Iterable[Mapping[str, Any]],
    evidence: PullRequestEvidence,
    earlier_met: Mapping[str, Iterable[str]],
) -> list[dict[str, Any]]:
    exists = _evidence_lookup(evidence)
    results: list[dict[str, Any]] = []
    for box in raw_boxes:
        text = str(box["text"])
        was_checked = bool(box["checked"])
        met, reason = criterion_verdict(text, was_checked, evidence)
        cited = cited_evidence(text, evidence) if met else ()
        # why: a run-only path is no proof, so naming a new one is no new evidence for a box a person unticked
        proof = cited_evidence(text, evidence, with_run_only=False)
        key = normalised_criterion(text)
        held: dict[str, Any] = {}
        if (
            met
            and not was_checked
            and repeats_earlier_met_report(text, proof, earlier_met, evidence_exists_at_head=exists)
        ):
            met, reason = False, UNTICKED_WITHOUT_NEW_EVIDENCE_REASON
            held = {"held_evidence": tuple(earlier_met[key])}
        elif not met and not was_checked and key in earlier_met:
            held = {"held_evidence": tuple(earlier_met[key])}
        results.append({**box, "was_checked": was_checked, "met": met, "reason": reason, "evidence": cited, **held})
    return results
