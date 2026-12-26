from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from typing import Any

from sandbox_executor.acceptance_contract import (
    ACCEPTANCE_RECORD_KEY,
    MET,
    UNMET,
    CriterionVerdict,
    acceptance_record,
    normalised_criterion,
)
from sandbox_executor.cli.commands import _flow_terminal_record as record_mod
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult

JUDGED_MET = "the diff delivers it"


class JudgedCriteria(Mapping[str, CriterionVerdict]):
    def __init__(self, unmet: Mapping[str, str] | None = None, evidence: Sequence[str] = ("src/feature.py",)) -> None:
        self.unmet = dict(unmet or {})
        self.evidence = tuple(evidence)

    def __getitem__(self, criterion: str) -> CriterionVerdict:
        reason = self.unmet.get(criterion)
        return (
            CriterionVerdict(criterion, MET, JUDGED_MET, evidence=self.evidence)
            if reason is None
            else CriterionVerdict(criterion, UNMET, reason)
        )

    def __iter__(self) -> Iterator[str]:
        yield from ()

    def __len__(self) -> int:
        return 0


def judged(
    criteria: Sequence[str],
    unmet: Mapping[str, str] | None = None,
    evidence: Sequence[str] = ("src/feature.py",),
) -> list[CriterionVerdict]:
    unmet_by_key = {normalised_criterion(text): reason for text, reason in (unmet or {}).items()}
    by_key: dict[str, CriterionVerdict] = {}
    evidence_tuple = tuple(evidence)
    for text in criteria:
        key = normalised_criterion(text)
        reason = unmet_by_key.get(key)
        verdict = (
            CriterionVerdict(text, MET, JUDGED_MET, evidence=evidence_tuple)
            if reason is None
            else CriterionVerdict(text, UNMET, reason)
        )
        by_key.setdefault(key, verdict)
    return list(by_key.values())


def with_review_record(context: FlowContext, record: dict[str, Any] | None) -> FlowContext:
    consensus = {} if record is None else {ACCEPTANCE_RECORD_KEY: record}
    review = StageResult(stage=FlowStage.REVIEW, payload={"consensus": consensus})
    return replace(context, stage_results={**context.stage_results, FlowStage.REVIEW.value: review})


def recording_judge(
    verdicts_for: Callable[[Sequence[str]], list[CriterionVerdict]],
) -> Callable[[FlowContext, str, str, Sequence[str]], record_mod.RecordedVerdicts]:
    def recorded_at_head(
        context: FlowContext, repo_dir: str, head_sha: str, asked: Sequence[str]
    ) -> record_mod.RecordedVerdicts:
        record = acceptance_record(head_sha, asked, verdicts_for(asked))
        return record_mod.recorded_verdicts(with_review_record(context, record), repo_dir, head_sha, asked)

    return recorded_at_head
