from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ACCEPTANCE_RECORD_KEY = "acceptance_record"
COVERS_HEAD_KEY = "covers_head_sha"
EVALUATED_UNMET_KEY = "evaluated_unmet"
MET = "met"
UNMET = "unmet"
NOT_SHOWN_BY_DIFF = "not shown by a diff"
ACCEPTANCE_VERDICTS = (MET, UNMET, NOT_SHOWN_BY_DIFF)
_LISTED_STRING_FIELDS = ("evidence", "run_only_paths", "not_asked_names")
STRUCK_RE = re.compile(r"~~.*?~~")
EVIDENCE_MARKER_PREFIX = "<!-- holon-acceptance-evidence:"
REPORT_ORDER_KEY = "order"
_EVIDENCE_MARKER_RE = re.compile(rf"{re.escape(EVIDENCE_MARKER_PREFIX)}(?P<payload>.+?) -->")
_SLICE_SUFFIX = re.compile(r"\(slice:\s*([^)]*)\)\.?$")
_SLICE_REF_RE = re.compile(r"^(?:(?:(?P<owner>[A-Za-z0-9_.-]+)/)?(?P<repo>[A-Za-z0-9_.-]+))?#(?P<number>[1-9]\d*)$")
_SLICE_REPO_ALIASES = {"hac": "holon-agentic-coder", "coh": "holon-coherence"}
_WORD_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")
_TEST_CI_KEYWORDS = frozenset({"pytest", "tests", "test", "ci", "lint", "check"})


@dataclass(frozen=True)
class CriterionVerdict:
    criterion: str
    verdict: str
    reason: str
    evidence: tuple[str, ...] = ()
    run_only_paths: tuple[str, ...] = ()
    not_asked_names: tuple[str, ...] | None = None


@dataclass(frozen=True)
class AcceptanceReplyFailure:
    cause: str


@dataclass(frozen=True)
class SliceReference:
    number: int
    owner: str | None = None
    repo: str | None = None


def split_slice_annotation(text: str) -> tuple[str, str | None]:
    stripped = text.strip()
    annotation = _SLICE_SUFFIX.search(stripped)
    if annotation is None:
        return stripped, None
    target = annotation.group(1).strip()
    return stripped[: annotation.start()].rstrip(), target or None


def parse_slice_reference(target: str) -> SliceReference | None:
    match = _SLICE_REF_RE.fullmatch(target.strip())
    if match is None:
        return None
    owner = match["owner"]
    raw_repo = match["repo"]
    repo = _SLICE_REPO_ALIASES.get(raw_repo, raw_repo) if owner is None and raw_repo is not None else raw_repo
    return SliceReference(number=int(match["number"]), owner=owner, repo=repo)


def is_test_or_ci_criterion(text: str) -> bool:
    return not _TEST_CI_KEYWORDS.isdisjoint(map(str.lower, _WORD_RE.findall(text)))


def normalised_criterion(text: str) -> str:
    live_wording = STRUCK_RE.sub("", text).replace("`", "")
    single_spaced = " ".join(live_wording.split()).removesuffix(".")
    without_annotation, _slice_target = split_slice_annotation(single_spaced)
    return without_annotation.removesuffix(".")


def acceptance_request(criteria: Sequence[str], diff: str, head_sha: str) -> dict[str, Any]:
    # why: criteria sharing a normalised key are one criterion to the judge, so it is asked once
    by_key: dict[str, str] = {}
    for text in criteria:
        by_key.setdefault(normalised_criterion(text), text)
    asked = [{"text": text, "key": key} for key, text in by_key.items()]
    return {"criteria": asked, "diff": diff, "head_sha": head_sha}


def _entry_failure(entry: Any) -> str | None:
    if not isinstance(entry, dict):
        return "a criteria entry is not an object"
    if not isinstance(entry.get("criterion"), str):
        return "a criteria entry has no criterion text"
    verdict = entry.get("verdict")
    if not isinstance(verdict, str) or verdict not in ACCEPTANCE_VERDICTS:
        return f"the verdict for {entry['criterion']!r} is not one of {list(ACCEPTANCE_VERDICTS)}"
    reason = entry.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        return f"the reason for {entry['criterion']!r} is empty"
    unlisted_fields = (field for field in _LISTED_STRING_FIELDS if _normalised_texts(entry.get(field, [])) is None)
    if (field := next(unlisted_fields, None)) is not None:
        return f"the {field} for {entry['criterion']!r} is not a list of strings"
    return None


def _entry_verdict(entry: dict[str, Any], criterion: str) -> CriterionVerdict:
    return CriterionVerdict(
        criterion=criterion,
        verdict=entry["verdict"],
        reason=entry["reason"].strip(),
        evidence=tuple(entry.get("evidence", [])),
        run_only_paths=tuple(entry.get("run_only_paths", [])),
        # why: an absent key marks a record saved before the judge listed names, and such a record is read as before
        not_asked_names=tuple(entry["not_asked_names"]) if "not_asked_names" in entry else None,
    )


def criteria_verdicts(entries: Any, asked: Sequence[str]) -> tuple[CriterionVerdict, ...] | AcceptanceReplyFailure:
    if not isinstance(entries, list):
        return AcceptanceReplyFailure("the criteria field is not a list")
    asked_by_key = {normalised_criterion(text): text for text in asked}
    judged: dict[str, CriterionVerdict] = {}
    for entry in entries:
        if (failure := _entry_failure(entry)) is not None:
            return AcceptanceReplyFailure(failure)
        key = normalised_criterion(entry["criterion"])
        if key not in asked_by_key:
            return AcceptanceReplyFailure(f"the reply judges an unknown criterion: {entry['criterion']!r}")
        if key in judged:
            return AcceptanceReplyFailure(f"the reply judges a criterion twice: {entry['criterion']!r}")
        judged[key] = _entry_verdict(entry, asked_by_key[key])
    missing = [text for key, text in asked_by_key.items() if key not in judged]
    if missing:
        return AcceptanceReplyFailure(f"the reply leaves out a criterion: {missing[0]!r}")
    return tuple(judged[key] for key in asked_by_key)


def validate_acceptance_reply(
    reply_text: str, head_sha: str, asked: Sequence[str]
) -> tuple[CriterionVerdict, ...] | AcceptanceReplyFailure:
    try:
        reply = json.loads(reply_text)
    except json.JSONDecodeError as exc:
        return AcceptanceReplyFailure(f"the reply is not valid JSON: {exc.msg}")
    if not isinstance(reply, dict):
        return AcceptanceReplyFailure("the reply is not a JSON object")
    if reply.get("head_sha") != head_sha:
        return AcceptanceReplyFailure(f"the reply is for head {reply.get('head_sha')!r}, not {head_sha!r}")
    return criteria_verdicts(reply.get("criteria"), asked)


def read_acceptance_reply(
    reply_path: Path, head_sha: str, asked: Sequence[str]
) -> tuple[CriterionVerdict, ...] | AcceptanceReplyFailure:
    try:
        reply_text = reply_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return AcceptanceReplyFailure(f"the reply could not be read: {type(exc).__name__}")
    return validate_acceptance_reply(reply_text, head_sha, asked)


def verdict_entry(verdict: CriterionVerdict) -> dict[str, Any]:
    return {
        "criterion": verdict.criterion,
        "verdict": verdict.verdict,
        "reason": verdict.reason,
        "evidence": list(verdict.evidence),
        "run_only_paths": list(verdict.run_only_paths),
        "not_asked_names": list(verdict.not_asked_names or ()),
    }


def acceptance_record(head_sha: str, criteria: Sequence[str], verdicts: Iterable[CriterionVerdict]) -> dict[str, Any]:
    return {"head_sha": head_sha, "criteria": list(criteria), "verdicts": [verdict_entry(v) for v in verdicts]}


def _normalised_texts(texts: Any) -> list[str] | None:
    if not isinstance(texts, list) or not all(isinstance(text, str) for text in texts):
        return None
    return [normalised_criterion(text) for text in texts]


def _record_head_covers(record_head: Any, head_sha: str, covers: Callable[[str, str], bool]) -> bool:
    if not isinstance(record_head, str) or not record_head:
        return False
    return record_head == head_sha or covers(record_head, head_sha)


def _has_legacy_met_without_evidence_key(entries: Any) -> bool:
    if not isinstance(entries, list):
        return False
    return any(isinstance(entry, dict) and entry.get("verdict") == MET and "evidence" not in entry for entry in entries)


def acceptance_record_reusable(
    record: Any, criteria: Sequence[str], head_sha: str, covers: Callable[[str, str], bool]
) -> bool:
    if not isinstance(record, dict):
        return False
    recorded_criteria = _normalised_texts(record.get("criteria"))
    if recorded_criteria is None or recorded_criteria != _normalised_texts(list(criteria)):
        return False
    if _has_legacy_met_without_evidence_key(record.get("verdicts")):
        return False
    if isinstance(criteria_verdicts(record.get("verdicts"), criteria), AcceptanceReplyFailure):
        return False
    return _record_head_covers(record.get("head_sha"), head_sha, covers)


def unmet_criteria(verdicts: Iterable[CriterionVerdict]) -> list[tuple[str, str]]:
    return [(verdict.criterion, verdict.reason) for verdict in verdicts if verdict.verdict == UNMET]


def evaluated_record(record: dict[str, Any], head_sha: str, unmet: Iterable[tuple[str, str]]) -> dict[str, Any]:
    covered_head = {} if record.get("head_sha") == head_sha else {COVERS_HEAD_KEY: head_sha}
    evaluated = [{"criterion": criterion, "reason": reason} for criterion, reason in unmet]
    return {**record, **covered_head, EVALUATED_UNMET_KEY: evaluated}


def unmet_in_record(record: Any) -> list[tuple[str, str]] | None:
    if not isinstance(record, dict):
        return None
    criteria = record.get("criteria")
    verdicts = criteria_verdicts(record.get("verdicts"), criteria if isinstance(criteria, list) else [])
    if isinstance(verdicts, AcceptanceReplyFailure):
        return None
    # why: a record of an earlier version holds only the verdicts of the judge, without the result of the gate rules
    if EVALUATED_UNMET_KEY not in record:
        return unmet_criteria(verdicts)
    evaluated = record[EVALUATED_UNMET_KEY]
    if not isinstance(evaluated, list) or not all(isinstance(entry, dict) for entry in evaluated):
        return None
    named = [(entry.get("criterion"), entry.get("reason")) for entry in evaluated]
    well_formed = [(text, reason) for text, reason in named if isinstance(text, str) and isinstance(reason, str)]
    return well_formed if len(well_formed) == len(named) else None


def _evidence_payload(body: str) -> dict[str, Any] | None:
    match = _EVIDENCE_MARKER_RE.search(body)
    if match is None:
        return None
    try:
        payload = json.loads(match.group("payload"))
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def report_order(body: str) -> int:
    order = (_evidence_payload(body) or {}).get(REPORT_ORDER_KEY)
    return order if isinstance(order, int) else 0


def structured_evidence_rows(body: str, sections: Iterable[str]) -> dict[str, list[str]] | None:
    payload = _evidence_payload(body)
    if payload is None:
        return None
    rows: dict[str, list[str]] = {}
    for section in sections:
        entries = payload.get(section)
        if isinstance(entries, dict):
            rows.update(
                {
                    key: list(items)
                    for key, items in entries.items()
                    if isinstance(key, str) and isinstance(items, list) and all(isinstance(i, str) for i in items)
                }
            )
    return rows
