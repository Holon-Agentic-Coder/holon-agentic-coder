from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
from itertools import count

from sandbox_executor.resolver_evidence import has_stated_reason
from sandbox_executor.review_report import FindingDisposition, FindingRow, finding_signature

REQUIRED_VERDICTS = 3


def is_disposed(disposition: FindingDisposition) -> bool:
    if disposition.disposition == "applied":
        return bool((disposition.commit_sha or "").strip())
    if disposition.disposition == "rejected":
        return has_stated_reason(disposition.rejection_reason)
    return False


def undisposed_findings(findings: Sequence[FindingRow], dispositions: Iterable[FindingDisposition]) -> list[FindingRow]:
    disposed = {finding_signature(d.severity, d.path, d.line, d.summary) for d in dispositions if is_disposed(d)}
    return [row for row in findings if finding_signature(row.severity, row.path, row.line, row.summary) not in disposed]


def renewed_answers(answers: Iterable[FindingDisposition], new: FindingDisposition) -> list[FindingDisposition]:
    if not is_disposed(new) or new.rejection_reason == "no-convergence":
        return list(answers)
    asked = finding_signature(new.severity, new.path, new.line, new.summary)
    return [
        new if finding_signature(d.severity, d.path, d.line, d.summary) == asked and d.disposition == "applied" else d
        for d in answers
    ]


def answers_not_asked_again(
    answers: Iterable[FindingDisposition], asked: Sequence[FindingRow]
) -> tuple[FindingDisposition, ...]:
    signatures = {finding_signature(row.severity, row.path, row.line, row.summary) for row in asked}
    return tuple(d for d in answers if finding_signature(d.severity, d.path, d.line, d.summary) not in signatures)


# why: reviewers use ids such as R1-F1 again in every round, and a resolver may answer with the id alone
def with_own_ids(findings: Iterable[FindingRow]) -> list[FindingRow]:
    rows = list(findings)
    taken, given = {row.id for row in rows}, set[str]()
    for position, row in enumerate(rows):
        if row.id in given:
            own_id = next(name for number in count(2) if (name := f"{row.id}-{number}") not in taken)
            rows[position] = replace(row, id=own_id)
            taken.add(own_id)
        given.add(row.id)
    return rows


def rejected_as(
    findings: Iterable[FindingRow], reason: str, introduced_by: Callable[[FindingRow], str | None]
) -> tuple[FindingDisposition, ...]:
    return tuple(
        FindingDisposition(
            id=row.id,
            severity=row.severity,
            path=row.path,
            line=row.line,
            summary=row.summary,
            recommendation=row.recommendation,
            disposition="rejected",
            rejection_reason=reason,
            introduced_by_action_id=introduced_by(row),
        )
        for row in findings
    )


def verdict_count_ok(count: int) -> bool:
    return count == REQUIRED_VERDICTS
