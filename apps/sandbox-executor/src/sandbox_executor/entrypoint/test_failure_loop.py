from __future__ import annotations

import logging
import math
import os
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from sandbox_executor.entrypoint.failed_test_names import failed_tests_of, measurement_passed
from sandbox_executor.entrypoint.failure_records import extract_failing_ids
from sandbox_executor.entrypoint.targeted_test_mode import run_targeted_selection, select_targeted_tests
from sandbox_executor.entrypoint.test_failure_blocker import blocker_from_text
from sandbox_executor.entrypoint.test_failure_classify import (
    BaseRerun,
    Diagnosis,
    FailureClass,
    Rerun,
    ShortSummaryRunner,
    diagnose,
)
from sandbox_executor.entrypoint.test_failure_record import (
    TestFailureEvidence,
    environment_summary,
    failure_signature,
    recorded_failures,
)
from sandbox_executor.entrypoint.test_measurement import TestMeasurement, run_test_task
from sandbox_executor.entrypoint.test_run_entries import diagnosis_entries, rerun_entry, run_entry
from sandbox_executor.last_test_run import remember_failed_tests
from sandbox_executor.model_tiers import next_tier

# why: each full selection can take up to the configured test timeout, so the loop must stay inside the stage budget.
MAX_FLAKY_RERUNS = 2
MAX_FIX_TURNS = 4
MAX_DIAGNOSES = MAX_FIX_TURNS + 2
EVIDENCE_IDS_SHOWN = 5
EVIDENCE_EXCERPT_CHARS = 400
UNATTRIBUTED_BLOCKER = "none"
PARKED_STATUSES = frozenset({"blocked", "exhausted"})

FIX_PROMPT_TEMPLATE = """The project's test suite fails after your change. Classification: {classification}.

Failing tests:
{ids}

Redacted failure excerpts:
{excerpts}

Fix the code so the listed tests pass. Do not weaken, skip or delete the tests unless the plan requires it.
Before you finish, run `uv run task lint` and `uv run pytest {id_args}` in the foreground; both must pass.
Never background a command.
"""


@dataclass(frozen=True)
class FixRequest:
    classification: str
    failing_ids: tuple[str, ...]
    excerpts: Mapping[str, str]
    signature: str
    tier: str | None
    iteration: int


@dataclass
class LoopOutcome:
    status: str
    measurement: TestMeasurement
    classification: str | None = None
    rows: list[dict[str, Any]] = field(default_factory=list)
    blocked_reason: str | None = None
    final_tier: str | None = None
    failing_ids: tuple[str, ...] = ()
    excerpts: Mapping[str, str] = field(default_factory=dict)
    signature: str = ""
    blocked_on: str | None = None
    checkpoint_path: str | None = None
    diagnosis: Diagnosis | None = None
    test_runs: list[dict[str, Any]] = field(default_factory=list)
    selection_output: str | None = None

    @property
    def parked(self) -> bool:
        return self.status in PARKED_STATUSES

    def parked_record(self) -> dict[str, Any] | None:
        if not self.parked:
            return None
        return {
            "blocked_on": (self.blocked_on or "").strip() or UNATTRIBUTED_BLOCKER,
            "status": self.status,
            "classification": self.classification,
            "failing_ids": list(self.failing_ids),
            "signature": self.signature,
            "evidence": self.evidence_text,
            "blocked_reason": self.blocked_reason,
            "final_tier": self.final_tier,
            "rows": [dict(row) for row in self.rows],
            "checkpoint_path": self.checkpoint_path,
        }

    @property
    def evidence_text(self) -> str:
        shown = ", ".join(self.failing_ids[:EVIDENCE_IDS_SHOWN]) or "none parsed"
        more = len(self.failing_ids) - EVIDENCE_IDS_SHOWN
        excerpt = next(iter(self.excerpts.values()), "")[:EVIDENCE_EXCERPT_CHARS]
        row_ids = ", ".join(str(row.get("action_id")) for row in self.rows) or "none"
        reason = self.blocked_reason or "no reason"
        return (
            f"test failure {self.classification or 'unclassified'} ({self.status}): {reason}"
            f"; failing: {shown}{f' (+{more} more)' if more > 0 else ''}; ledger rows: {row_ids}"
            + (f"; excerpt: {excerpt}" if excerpt else "")
        )


SelectionRun = Callable[[], "tuple[TestMeasurement, str]"]
FixTurn = Callable[[FixRequest], object]
RecordFn = Callable[[TestFailureEvidence], "dict[str, Any] | None"]
BlockerResolver = Callable[[Diagnosis | None, tuple[str, ...], str], str | None]


@dataclass(frozen=True)
class LoopPorts:
    run_selection: SelectionRun
    rerun_ids: Rerun
    base_rerun: BaseRerun
    record: RecordFn
    stage: str
    head_sha: Callable[[], str] = lambda: ""
    fix_turn: FixTurn | None = None
    ladder: tuple[str, ...] = ()
    start_tier: str | None = None
    remaining_seconds: Callable[[], float] = lambda: math.inf
    environment: Callable[[], Mapping[str, str]] = lambda: dict(os.environ)
    resolve_blocker: BlockerResolver | None = None
    checkpoint_path: str | None = None


@dataclass
class _Case:
    measurement: TestMeasurement
    failing_ids: tuple[str, ...]
    excerpts: Mapping[str, str]
    signature: str
    diagnosis: Diagnosis | None = None


TargetedPaths = tuple[Sequence[str], Sequence[str]]


def measure_selection(
    workspace: str, runner: ShortSummaryRunner | None = None, *, targeted: TargetedPaths | None = None
) -> tuple[TestMeasurement, str]:
    summary_runner = runner or ShortSummaryRunner()
    if targeted is None:
        measurement = run_test_task(workspace, runner=summary_runner)
    else:
        # why: a plain (changed paths, named paths) pair lets the host engine ask for a targeted run with no new import.
        changed_paths, named_paths = targeted
        selection = select_targeted_tests(workspace, changed_paths, named_paths)
        measurement = run_targeted_selection(workspace, selection, summary_runner)
    output = summary_runner.last_output or measurement.output_excerpt
    remember_failed_tests(failed_tests_of(measurement, output), tree=workspace)
    return measurement, output


def fix_prompt(request: FixRequest) -> str:
    return FIX_PROMPT_TEMPLATE.format(
        classification=request.classification,
        ids="\n".join(f"- {test_id}" for test_id in request.failing_ids) or "- (no test ids parsed)",
        excerpts="\n\n".join(request.excerpts.values()) or "(none)",
        id_args=" ".join(request.failing_ids) or "<the failing tests>",
    )


def _case_of(measurement: TestMeasurement, output: str, failing_ids: tuple[str, ...] | None = None) -> _Case:
    ids, excerpts = recorded_failures(output, extract_failing_ids(output) if failing_ids is None else failing_ids)
    return _Case(measurement, ids, excerpts, failure_signature(ids, excerpts))


def _resolve_blocked_on(case: _Case, ports: LoopPorts) -> str:
    if ports.resolve_blocker is not None:
        resolved = (ports.resolve_blocker(case.diagnosis, case.failing_ids, case.signature) or "").strip()
        if resolved:
            return resolved
    candidates = [*case.excerpts.values(), case.measurement.run_error or ""]
    if case.diagnosis is not None:
        candidates.extend((case.diagnosis.same_env.output, case.diagnosis.scrubbed.output, case.diagnosis.base.output))
    for text in candidates:
        if blocker := blocker_from_text(text):
            return blocker
    return UNATTRIBUTED_BLOCKER


class TestFailureLoop:
    __test__ = False

    def __init__(self, ports: LoopPorts) -> None:
        self.ports = ports
        self.run_id = uuid.uuid4().hex[:12]
        self.rows: list[dict[str, Any]] = []
        self.tier = ports.start_tier
        self.fix_turns = 0
        self.flaky_seen = False
        self.test_runs: list[dict[str, Any]] = []
        self.selection_output: str | None = None

    def run(self, first: TestMeasurement, first_output: str, failing_ids: tuple[str, ...] | None = None) -> LoopOutcome:
        outcome = self._diagnosed_outcome(first, first_output, failing_ids)
        # why: the outcome's pair stands for the first process only; every re-run is an entry of its own.
        if outcome.measurement is not first:
            outcome.measurement = replace(outcome.measurement, mode=first.mode, seconds=first.seconds)
        outcome.test_runs, outcome.selection_output = list(self.test_runs), self.selection_output
        return outcome

    def _rerun_selection(self) -> tuple[TestMeasurement, str]:
        measurement, output = self.ports.run_selection()
        self.selection_output = output
        self.test_runs.append(run_entry("selection_rerun", measurement.mode, measurement.seconds or 0.0))
        return measurement, output

    def _diagnosed_outcome(
        self, first: TestMeasurement, first_output: str, failing_ids: tuple[str, ...] | None
    ) -> LoopOutcome:
        if measurement_passed(first):
            return LoopOutcome("passed", first)
        if first.rate is None:
            return self._unmeasured(first)
        case = _case_of(first, first_output, failing_ids)
        for _ in range(MAX_DIAGNOSES):
            step = self._act(self._diagnose(case))
            if isinstance(step, LoopOutcome):
                return step
            case = step
        return self._finish("exhausted", case, "diagnosis bound reached")

    def _record(self, case: _Case, classification: str | None, outcome: str = "failure", base_check: str = "") -> None:
        evidence = TestFailureEvidence(
            run_id=self.run_id,
            stage=self.ports.stage,
            head_sha=self.ports.head_sha(),
            failing_ids=case.failing_ids,
            excerpts=case.excerpts,
            environment=environment_summary(self.ports.environment()),
            classification=classification,
            iteration=self.fix_turns,
            model_tier=self.tier,
            base_check=base_check or (case.diagnosis.base_check if case.diagnosis else "not_run"),
            outcome=outcome,
        )
        if (row := self.ports.record(evidence)) is not None:
            self.rows.append(row)

    def _finish(self, status: str, case: _Case, reason: str | None = None) -> LoopOutcome:
        classification = case.diagnosis.classification.value if case.diagnosis else None
        parked = status in PARKED_STATUSES
        return LoopOutcome(
            status,
            case.measurement,
            classification,
            list(self.rows),
            reason,
            self.tier,
            case.failing_ids,
            case.excerpts,
            case.signature,
            _resolve_blocked_on(case, self.ports) if parked else None,
            self.ports.checkpoint_path if parked else None,
            case.diagnosis,
        )

    def _unmeasured(self, measurement: TestMeasurement) -> LoopOutcome:
        case = _Case(measurement, (), {"run_error": measurement.run_error or ""}, "")
        self._record(case, FailureClass.ENVIRONMENT.value)
        outcome = self._finish("blocked", case, f"tests could not be measured: {measurement.run_error}")
        outcome.classification = FailureClass.ENVIRONMENT.value
        return outcome

    def _diagnose(self, case: _Case) -> _Case:
        case.diagnosis = diagnose(
            case.failing_ids, self.ports.rerun_ids, self.ports.base_rerun, self.ports.environment()
        )
        self.test_runs.extend(diagnosis_entries(case.diagnosis))
        self._record(case, case.diagnosis.classification.value)
        return case

    def _act(self, case: _Case) -> LoopOutcome | _Case:
        classification = case.diagnosis.classification if case.diagnosis else FailureClass.INTRODUCED
        if classification == FailureClass.FLAKY:
            return self._retry_flaky(case)
        if classification == FailureClass.INTRODUCED:
            return self._fix(case)
        suspects = ", ".join(case.diagnosis.environment_suspects) if case.diagnosis else ""
        detail = (
            f"; environment suspects: {suspects}" if suspects and classification == FailureClass.ENVIRONMENT else ""
        )
        return self._finish("blocked", case, f"{classification.value} failure, not caused by this change{detail}")

    def _retry_flaky(self, case: _Case) -> LoopOutcome | _Case:
        if self.flaky_seen:
            return self._finish("blocked", case, "persistent flakiness")
        self.flaky_seen = True
        for _ in range(MAX_FLAKY_RERUNS):
            rerun = self.ports.rerun_ids(case.failing_ids, self.ports.environment())
            if (entry := rerun_entry("flaky_rerun", rerun)) is not None:
                self.test_runs.append(entry)
            self._record(case, FailureClass.FLAKY.value, "success" if rerun.passed else "failure")
            if not rerun.passed:
                return self._finish("blocked", case, "flaky test failed again on re-run")
        measurement, output = self._rerun_selection()
        if measurement_passed(measurement):
            case.measurement = measurement
            return self._finish("flaky_passed", case)
        return _case_of(measurement, output)

    def _fix(self, case: _Case) -> LoopOutcome | _Case:
        if self.ports.fix_turn is None:
            return self._finish("blocked", case, "no fix runner available")
        while self.fix_turns < MAX_FIX_TURNS and self.ports.remaining_seconds() > 0:
            after = self._fix_once(case, self.ports.fix_turn)
            if isinstance(after, LoopOutcome) or after.signature != case.signature:
                return after
            if (tier := next_tier(self.ports.ladder, self.tier)) is None:
                return self._finish("exhausted", after, "the failure repeats and the model ladder is exhausted")
            self.tier, case = tier, after
        return self._finish("exhausted", case, "fix turn or time bound reached")

    def _fix_once(self, case: _Case, fix_turn: FixTurn) -> LoopOutcome | _Case:
        self.fix_turns += 1
        request = FixRequest(
            FailureClass.INTRODUCED.value, case.failing_ids, case.excerpts, case.signature, self.tier, self.fix_turns
        )
        try:
            fix_turn(request)
        except Exception as exc:
            logging.getLogger(__name__).warning("fix turn failed (%s)", type(exc).__name__)
            return self._finish("blocked", case, f"fix turn failed: {exc}")
        measurement, output = self._rerun_selection()
        if measurement_passed(measurement):
            case.measurement = measurement
            self._record(case, FailureClass.INTRODUCED.value, "success")
            return self._finish("passed", case)
        if measurement.rate is None:
            return self._unmeasured(measurement)
        after = _case_of(measurement, output)
        after.diagnosis = case.diagnosis
        self._record(after, FailureClass.INTRODUCED.value)
        return after
