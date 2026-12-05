from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sandbox_executor.intent_payload_rules import scope_path
from sandbox_executor.resolver_evidence import OPEN
from sandbox_executor.review_report_dispositions import FindingDisposition
from sandbox_executor.touch_set import TouchSet, TouchSetEntry, entry_matches, normalise_touch_path

OUT_OF_TOUCH_SET_MARKER = "requires out-of-touch-set edit:"
CORRECTION_RECORDED_BY = "stage4-review-loop"
_MARKER_LINE_RE = re.compile(re.escape(OUT_OF_TOUCH_SET_MARKER) + r"(?P<named>[^\n]*)", re.IGNORECASE)
_TOKEN_SEPARATOR_RE = re.compile(r"[,;\s]+")
_TOKEN_WRAPPERS = "`'\"()[]<>{}"
_TOKEN_TRAILERS = ".,;:"
_LINE_SUFFIX_RE = re.compile(r":\d+(?:-\d+)?\Z")
_DRIVE_PATH_RE = re.compile(r"\A[A-Za-z]:[\\/]")
_GLOB_CHARACTERS = frozenset("*?[]{}")
_ABSOLUTE_PREFIXES = ("/", "\\", "~")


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


def _intent_scope_entries(intent_scope: Sequence[Any] | None) -> tuple[TouchSetEntry, ...]:
    scoped = (normalise_touch_path(scope_path(raw)) for raw in intent_scope or () if isinstance(raw, str))
    return tuple(TouchSetEntry(path) for path in scoped if path)


def _covered(entries: Sequence[TouchSetEntry], path: str) -> bool:
    return any(entry_matches(entry, path) for entry in entries)


def _refusal(
    request: OutOfTouchSetRequest,
    scope: Sequence[TouchSetEntry],
    uncovered: Sequence[str],
    prior_expansions: frozenset[str],
) -> str | None:
    if request.rejected_tokens:
        return f"unsafe path(s) {', '.join(request.rejected_tokens)} are not repository-relative files"
    if not scope:
        return "the intent declares no scope to widen the touch set from"
    outside = [path for path in request.paths if not _covered(scope, path)]
    if outside:
        return f"{', '.join(outside)} outside the intent scope"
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
) -> WidenDecision:
    effective_entries = effective.entries if effective is not None else ()
    uncovered = tuple(path for path in request.paths if not _covered(effective_entries, path))
    refusal = _refusal(request, _intent_scope_entries(intent_scope), uncovered, prior_expansions)
    if refusal is not None:
        return WidenDecision("halt", (), refusal)
    return WidenDecision("widen", uncovered, "every named path is inside the intent scope")


def _ledger_revision(row: Mapping[str, Any]) -> int:
    try:
        return int(row.get("ledger_revision") or 1)
    except (TypeError, ValueError):
        return 1


def _latest_plan_row(plan_rows: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    ranked = sorted(enumerate(plan_rows), key=lambda indexed: (_ledger_revision(indexed[1]), indexed[0]))
    return ranked[-1][1] if ranked else None


def widened_plan_row(
    plan_rows: Sequence[Mapping[str, Any]],
    effective: TouchSet | None,
    decision: WidenDecision,
    request: OutOfTouchSetRequest,
    created_at: str,
) -> dict[str, Any] | None:
    latest = _latest_plan_row(plan_rows)
    if latest is None:
        return None
    base = effective or TouchSet.from_row(latest.get("touch_set")) or TouchSet()
    reasons = dict(request.reasons)
    prior_expansions = latest.get("scope_expansion")
    return {
        **latest,
        "ledger_revision": max(_ledger_revision(row) for row in plan_rows) + 1,
        "replan_for": latest.get("replan_for") or latest.get("plan_id"),
        "touch_set": [*base.to_row(), *({"path": path} for path in decision.paths_to_add)],
        "scope_expansion": [
            *(prior_expansions if isinstance(prior_expansions, list) else ()),
            *(
                {"path": path, "reason": f"finding {reasons.get(path, '')}: {OUT_OF_TOUCH_SET_MARKER.rstrip(':')}"}
                for path in decision.paths_to_add
            ),
        ],
        "created_at": created_at,
        "correction_recorded_by": CORRECTION_RECORDED_BY,
    }


def halt_reason(request: OutOfTouchSetRequest, reason: str) -> str:
    named = ", ".join((*request.paths, *request.rejected_tokens))
    return f"resolver needs out-of-touch-set edit(s) {named} for finding(s) {', '.join(request.finding_ids)}: {reason}"
