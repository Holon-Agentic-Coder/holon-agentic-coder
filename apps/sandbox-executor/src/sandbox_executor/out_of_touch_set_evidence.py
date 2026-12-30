from __future__ import annotations

import ast
import contextlib
import json
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from sandbox_executor.excluded_paths import (
    ExcludedEntry,
    excluded_cover_refusal,
    excluded_entries,
    unnamed_excluded_refusals,
)
from sandbox_executor.git import run_git
from sandbox_executor.intent_payload_rules import scope_path
from sandbox_executor.ledger.merged import plan_row_rank, plans_row_revision, read_merged_rows_at_ref
from sandbox_executor.plan_metric_fields import with_plan_metrics
from sandbox_executor.plan_paths import is_row_of_plan, plan_branch_of
from sandbox_executor.resolver_evidence import OPEN
from sandbox_executor.review_report_dispositions import (
    OUT_OF_TOUCH_SET_MARKER,
    OUT_OF_TOUCH_SET_MARKER_RE,
    FindingDisposition,
)
from sandbox_executor.touch_set import TouchSet, TouchSetEntry, entry_matches, normalise_touch_path, out_of_set_files

CORRECTION_RECORDED_BY = "stage4-review-loop"
REVIEW_WIDENING_STAGE = "review"
CONTRADICTING_TEST_REASON = "test from main that passes on main and fails with the branch merged"
CONTRADICTING_TEST_PROOF_FILE = os.path.join(".holon", "review", "contradicting-tests.json")
CONTRADICTING_TEST_PROOF_VERSION = 1
_MAX_NAMED_WEAKENINGS = 5
_MAX_DETAIL_CHARS = 160
_REGULAR_FILE_MODES = ("100644 ", "100755 ")
_MARKER_LINE_RE = OUT_OF_TOUCH_SET_MARKER_RE
_TOKEN_SEPARATOR_RE = re.compile(r"[,;\s]+")
_TOKEN_WRAPPERS = "`'\"()[]<>{}"
_TOKEN_TRAILERS = ".,;:"
_LINE_SUFFIX_RE = re.compile(r":\d+(?:-\d+)?\Z")
_DRIVE_PATH_RE = re.compile(r"\A[A-Za-z]:[\\/]")
_GLOB_CHARACTERS = frozenset("*?[]{}")
_ABSOLUTE_PREFIXES = ("/", "\\", "~")
_PLAIN_REPOSITORY_PATH_RE = re.compile(r"\A[A-Za-z0-9_.][A-Za-z0-9_./-]*\Z")


@dataclass(frozen=True)
class OutOfTouchSetRequest:
    paths: tuple[str, ...]
    finding_ids: tuple[str, ...]
    reasons: tuple[tuple[str, str], ...]
    rejected_tokens: tuple[str, ...]


@dataclass(frozen=True)
class WidenDecision:
    action: Literal["widen", "halt"]
    paths_to_add: tuple[str, ...]
    reason: str
    proven_paths: tuple[str, ...] = ()


def _bare_token(token: str) -> str:
    stripped = token.strip(_TOKEN_WRAPPERS).rstrip(_TOKEN_TRAILERS).strip(_TOKEN_WRAPPERS)
    return _LINE_SUFFIX_RE.sub("", stripped).strip(_TOKEN_WRAPPERS).rstrip(_TOKEN_TRAILERS)


def _is_path_shaped(token: str) -> bool:
    return "/" in token or "\\" in token or "." in token.strip(".")


def _is_repository_relative(token: str) -> bool:
    if token.startswith(_ABSOLUTE_PREFIXES) or _DRIVE_PATH_RE.match(token):
        return False
    if any(char in _GLOB_CHARACTERS for char in token):
        return False
    return ".." not in token.replace("\\", "/").split("/")


def is_test_file_path(path: str) -> bool:
    pure = PurePosixPath(path)
    if not _PLAIN_REPOSITORY_PATH_RE.match(path) or ".." in pure.parts or "tests" not in pure.parts[:-1]:
        return False
    return pure.suffix == ".py" and (pure.stem.startswith("test_") or pure.stem.endswith("_test"))


def remove_contradicting_test_proof(repo_dir: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.remove(os.path.join(repo_dir, CONTRADICTING_TEST_PROOF_FILE))


def write_contradicting_test_proof(repo_dir: str, iteration: int, head_sha: str, files: Sequence[str]) -> None:
    target = os.path.join(repo_dir, CONTRADICTING_TEST_PROOF_FILE)
    atomic_tmp_path = target + ".tmp"
    proof = {
        "version": CONTRADICTING_TEST_PROOF_VERSION,
        "iteration": iteration,
        "head_sha": head_sha,
        "files": list(files),
    }
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(atomic_tmp_path, "w", encoding="utf-8") as handle:
        json.dump(proof, handle, indent=2)
    os.replace(atomic_tmp_path, target)


def _regular_file_at(repo_dir: str, commit: str, path: str) -> str:
    listed = run_git(["ls-tree", commit, "--", path], cwd=repo_dir, check=False)
    entry = listed.stdout.strip() if listed.returncode == 0 else ""
    return entry if entry.startswith(_REGULAR_FILE_MODES) else ""


def is_unchanged_since(repo_dir: str, merge_base: str, path: str) -> bool:
    on_main = _regular_file_at(repo_dir, merge_base, path)
    return bool(on_main) and on_main == _regular_file_at(repo_dir, "HEAD", path)


def widened_test_files(repo_dir: str, head_branch: str, commit: str = "HEAD") -> tuple[str, ...]:
    if not head_branch or not os.path.isdir(repo_dir):
        return ()
    plan_branch = plan_branch_of(head_branch)
    # why: rows are read at a commit, so an edit the agent makes to the plan rows in the worktree cannot hide a file.
    rows = read_merged_rows_at_ref(repo_dir, commit, "plans.jsonl")
    entries = [
        entry
        for row in rows
        if is_row_of_plan(row, plan_branch) and isinstance(row.get("scope_widening"), list)
        for entry in row["scope_widening"]
        if isinstance(entry, dict) and str(entry.get("reason") or "").endswith(CONTRADICTING_TEST_REASON)
    ]
    return tuple(dict.fromkeys(str(entry["path"]) for entry in entries if entry.get("path")))


@dataclass(frozen=True)
class Weakening:
    test: str
    rule: str
    detail: str


class UncheckableTestError(Exception):
    pass


def source_on_main(repo_dir: str, merge_base: str, path: str) -> str | None:
    listed = run_git(["ls-tree", merge_base, "--", path], cwd=repo_dir, check=False)
    if listed.returncode != 0:
        raise UncheckableTestError("the file on main cannot be read")
    if not listed.stdout.strip():
        return None
    shown = run_git(["show", f"{merge_base}:{path}"], cwd=repo_dir, check=False)
    if shown.returncode != 0 or not listed.stdout.startswith(_REGULAR_FILE_MODES):
        raise UncheckableTestError("the file on main cannot be read")
    return shown.stdout


def repaired_source(repo_dir: str, path: str) -> str:
    root = Path(repo_dir).resolve()
    target = root / path
    if not os.path.lexists(target):
        raise UncheckableTestError("the file is deleted or renamed")
    if target.resolve() != target or not target.is_file():
        raise UncheckableTestError("the file is no longer a regular file")
    try:
        return target.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise UncheckableTestError("the file cannot be read") from exc


def parsed_test(source: str) -> ast.Module:
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError, RecursionError) as exc:
        raise UncheckableTestError("the file cannot be parsed") from exc


def _named(weakening: Weakening) -> str:
    first_line = weakening.detail.partition("\n")[0][:_MAX_DETAIL_CHARS]
    return f"{weakening.test}: {weakening.rule}" + (f" ({first_line})" if first_line else "")


def described(found: Sequence[Weakening]) -> str:
    more = len(found) - _MAX_NAMED_WEAKENINGS
    return "; ".join(map(_named, found[:_MAX_NAMED_WEAKENINGS])) + (f"; and {more} more" if more > 0 else "")


def named_paths(evidence: str | None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    paths: dict[str, None] = {}
    rejected: dict[str, None] = {}
    for marker in _MARKER_LINE_RE.finditer(evidence or ""):
        for raw in _TOKEN_SEPARATOR_RE.split(marker.group("named")):
            token = _bare_token(raw)
            if not token or not _is_path_shaped(token):
                continue
            if _is_repository_relative(token):
                paths.setdefault(normalise_touch_path(token), None)
            else:
                rejected.setdefault(token, None)
    return tuple(paths), tuple(rejected)


def collect_requests(dispositions: Iterable[FindingDisposition]) -> OutOfTouchSetRequest | None:
    reasons: dict[str, str] = {}
    finding_ids: dict[str, None] = {}
    rejected: dict[str, None] = {}
    for disposition in dispositions:
        if disposition.disposition != OPEN:
            continue
        paths, unsafe = named_paths(disposition.evidence)
        if not paths and not unsafe:
            continue
        finding_ids.setdefault(disposition.id, None)
        rejected.update(dict.fromkeys(unsafe))
        for path in paths:
            reasons.setdefault(path, disposition.id)
    if not finding_ids:
        return None
    return OutOfTouchSetRequest(tuple(reasons), tuple(finding_ids), tuple(reasons.items()), tuple(rejected))


def refused_test_files(
    touch_set: TouchSet, failed: Iterable[str], dispositions: Iterable[FindingDisposition], changed: Iterable[str]
) -> list[str]:
    request = collect_requests(dispositions)
    refused = out_of_set_files(touch_set, [*failed, *(request.paths if request else ()), *changed])
    return [path for path in dict.fromkeys(refused) if is_test_file_path(path)]


def _expansion_path(item: Any) -> str | None:
    raw = item.get("path") if isinstance(item, Mapping) else item
    return normalise_touch_path(raw) if isinstance(raw, str) and raw.strip() else None


def prior_expansion_paths(plan_rows: Iterable[Mapping[str, Any]]) -> frozenset[str]:
    found: set[str] = set()
    for row in plan_rows:
        expansions = row.get("scope_expansion")
        if isinstance(expansions, list):
            found.update(path for path in map(_expansion_path, expansions) if path)
    return frozenset(found)


def intent_scope_entries(intent_scope: Any) -> tuple[TouchSetEntry, ...]:
    if not isinstance(intent_scope, Sequence) or isinstance(intent_scope, str):
        return ()
    scoped = (normalise_touch_path(scope_path(raw)) for raw in intent_scope or () if isinstance(raw, str))
    return tuple(TouchSetEntry(path) for path in scoped if path)


excluded_intent_entries = excluded_entries
exclusion_refusal = excluded_cover_refusal


def _refusal(
    request: OutOfTouchSetRequest,
    scope: Sequence[TouchSetEntry],
    uncovered: Sequence[str],
    prior_expansions: frozenset[str],
    excluded: Sequence[ExcludedEntry],
) -> str | None:
    if request.rejected_tokens:
        return f"unsafe path(s) {', '.join(request.rejected_tokens)} are not repository-relative files"
    # why: only naming the exact file in the intent scope allows an excluded file (as Stage 2 and Stage 3 do).
    exclusions = unnamed_excluded_refusals(request.paths, (entry.path for entry in scope), excluded)
    if exclusions:
        return next(iter(exclusions.values()))
    if not scope:
        return "the intent declares no scope to widen the touch set from"
    if not uncovered:
        return "every named path is already in the effective touch set, so widening cannot help"
    tried = [path for path in uncovered if path in prior_expansions]
    if tried:
        return f"widening already tried for {', '.join(tried)}"
    return None


def decide(
    request: OutOfTouchSetRequest,
    intent_scope: Sequence[Any] | None,
    effective: TouchSet | None,
    prior_expansions: frozenset[str],
    *,
    excluded: Sequence[ExcludedEntry] | None = None,
) -> WidenDecision:
    effective_entries = effective.entries if effective is not None else ()
    uncovered = tuple(
        path for path in request.paths if not any(entry_matches(entry, path) for entry in effective_entries)
    )
    refusal = _refusal(request, intent_scope_entries(intent_scope), uncovered, prior_expansions, excluded or ())
    if refusal is not None:
        return WidenDecision("halt", (), refusal)
    return WidenDecision("widen", uncovered, "the named paths are proven needed by the change evidence")


def _latest_plan_row(
    plan_rows: Sequence[Mapping[str, Any]], *, skip_review_widening: bool = False
) -> Mapping[str, Any] | None:
    candidates = [
        (index, row)
        for index, row in enumerate(plan_rows)
        if not (skip_review_widening and row.get("correction_recorded_by") == CORRECTION_RECORDED_BY)
    ]
    return max(candidates, key=plan_row_rank)[1] if candidates else None


def widened_plan_row(
    plan_rows: Sequence[Mapping[str, Any]],
    effective: TouchSet | None,
    decision: WidenDecision,
    request: OutOfTouchSetRequest,
    created_at: str,
) -> dict[str, Any] | None:
    current = _latest_plan_row(plan_rows)
    if current is None:
        return None
    latest = with_plan_metrics(dict(current), _latest_plan_row(plan_rows, skip_review_widening=True))
    base = effective or TouchSet.from_row(latest.get("touch_set")) or TouchSet()
    reasons = dict(request.reasons)
    prior_expansions = latest.get("scope_expansion")
    prior_widening = latest.get("scope_widening")
    asked_for = OUT_OF_TOUCH_SET_MARKER.rstrip(":")
    causes = dict.fromkeys(decision.proven_paths, CONTRADICTING_TEST_REASON)
    widened = [
        {"path": path, "reason": f"finding {reasons.get(path, '')}: {causes.get(path, asked_for)}"}
        for path in decision.paths_to_add
    ]
    return {
        **latest,
        "ledger_revision": max(plans_row_revision(row) for row in plan_rows) + 1,
        "replan_for": latest.get("replan_for") or latest.get("plan_id"),
        "touch_set": [*base.to_row(), *({"path": path} for path in decision.paths_to_add)],
        "scope_expansion": [*(prior_expansions if isinstance(prior_expansions, list) else ()), *widened],
        "scope_widening": [
            *(prior_widening if isinstance(prior_widening, list) else ()),
            *({**entry, "stage": REVIEW_WIDENING_STAGE} for entry in widened),
        ],
        "created_at": created_at,
        "correction_recorded_by": CORRECTION_RECORDED_BY,
    }


def halt_reason(request: OutOfTouchSetRequest, reason: str) -> str:
    named = ", ".join((*request.paths, *request.rejected_tokens))
    return f"resolver needs out-of-touch-set edit(s) {named} for finding(s) {', '.join(request.finding_ids)}: {reason}"
