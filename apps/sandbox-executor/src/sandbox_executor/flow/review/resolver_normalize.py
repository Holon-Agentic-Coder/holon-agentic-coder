from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sandbox_executor.flow.review.adjudication import _lookup_introducing_action_id
from sandbox_executor.resolver_result import rejected_attempt_fields, resolver_error_text
from sandbox_executor.review_report_dispositions import (
    FindingDisposition,
    FindingRow,
    deserialize_finding_dispositions,
    serialize_finding_disposition,
)

PushHook = Callable[[str], None]


@dataclass(frozen=True)
class ResolverOutcome:
    dispositions: tuple[FindingDisposition, ...] = ()
    head_sha: str = ""
    pushed: bool = False
    lint_passed: bool = True
    tests_passed: bool = True
    error: str | None = None
    rejected_patch: str | None = None
    rejected_patch_text: str = ""
    failed_tests: tuple[str, ...] = ()
    test_summary: str | None = None


@dataclass(frozen=True)
class ResolverInput:
    findings: Sequence[FindingRow]
    action_ids: Mapping[str, str] = field(default_factory=dict)
    rejected_findings: Sequence[FindingDisposition] = ()
    before_push: PushHook | None = None


def _build_action_id_lookup(findings: Sequence[FindingRow], action_ids: Mapping[str, str]) -> dict[str, str]:
    merged = {
        **action_ids,
        **{row.id: _lookup_introducing_action_id(row, action_ids) or "" for row in findings},
    }
    return {key: value for key, value in merged.items() if value}


# why: a resolver names the commit of its own worktree, which is not on the branch when the push was refused
def landed_dispositions(outcome: ResolverOutcome) -> tuple[FindingDisposition, ...]:
    if outcome.pushed:
        return tuple(outcome.dispositions)
    return tuple(
        dataclasses.replace(item, commit_sha=None)
        if item.disposition == "applied" and item.commit_sha != outcome.head_sha
        else item
        for item in outcome.dispositions
    )


def _serialize_mixed_dispositions(raw_items: Sequence[Any]) -> list[Any]:
    return [serialize_finding_disposition(item) if isinstance(item, FindingDisposition) else item for item in raw_items]


def _normalize_outcome_instance(
    raw: ResolverOutcome,
    target_head_sha: str,
    findings: Sequence[FindingRow],
    lookup: Mapping[str, str],
) -> ResolverOutcome:
    decided = () if raw.error else raw.dispositions
    dispositions = deserialize_finding_dispositions(
        [serialize_finding_disposition(item) for item in decided], findings, lookup
    )
    return dataclasses.replace(raw, dispositions=dispositions, head_sha=raw.head_sha or target_head_sha)


def _normalize_mapping_outcome(
    raw: Mapping[str, Any],
    target_head_sha: str,
    findings: Sequence[FindingRow],
    lookup: Mapping[str, str],
) -> ResolverOutcome:
    raw_disps = raw.get("dispositions")
    if isinstance(raw_disps, Sequence):
        raw_disps = _serialize_mixed_dispositions(raw_disps)
    head_sha = str(raw.get("head_sha") or target_head_sha or "").strip()
    pushed = bool(raw.get("pushed", head_sha != target_head_sha))
    err = resolver_error_text(raw.get("error"), raw.get("exit_code"), raw.get("output_tail"))
    return ResolverOutcome(
        dispositions=() if err else deserialize_finding_dispositions(raw_disps, findings, lookup),
        head_sha=head_sha,
        pushed=pushed,
        lint_passed=bool(raw.get("lint_passed", True)),
        tests_passed=bool(raw.get("tests_passed", True)),
        error=err,
        **rejected_attempt_fields(raw),
    )


def _normalize_sequence_outcome(
    raw: Sequence[Any],
    target_head_sha: str,
    iteration: int,
    resolved_input: ResolverInput,
) -> ResolverOutcome:
    raw_list = _serialize_mixed_dispositions(raw)
    dispositions = deserialize_finding_dispositions(raw_list, resolved_input.findings, resolved_input.action_ids)
    pushed = any(item.disposition == "applied" for item in dispositions)
    new_sha = f"{target_head_sha or '0' * 32}-r{iteration}" if pushed else target_head_sha
    return ResolverOutcome(dispositions=dispositions, head_sha=new_sha, pushed=pushed)


def _normalize_resolver_result(
    raw: Any,
    target_head_sha: str,
    iteration: int,
    resolved_input: ResolverInput,
) -> ResolverOutcome:
    findings, lookup = resolved_input.findings, resolved_input.action_ids
    if isinstance(raw, ResolverOutcome):
        return _normalize_outcome_instance(raw, target_head_sha, findings, lookup)
    if isinstance(raw, Mapping):
        return _normalize_mapping_outcome(raw, target_head_sha, findings, lookup)
    if isinstance(raw, Sequence):
        return _normalize_sequence_outcome(raw, target_head_sha, iteration, resolved_input)
    dispositions = deserialize_finding_dispositions([], findings, lookup)
    return ResolverOutcome(dispositions=dispositions, head_sha=target_head_sha, pushed=False)
