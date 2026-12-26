from __future__ import annotations

import functools
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from sandbox_executor.entrypoint.test_failure_classify import (
    BaseSnapshot,
    FailureClass,
    ShortSummaryRunner,
    changed_paths_since_merge_base,
    pre_existing_untouched,
    run_failing_ids,
)
from sandbox_executor.entrypoint.test_failure_loop import (
    MAX_FLAKY_RERUNS,
    LoopOutcome,
    LoopPorts,
    SelectionRun,
    TestFailureLoop,
    measure_selection,
)
from sandbox_executor.entrypoint.test_failure_record import (
    BLOCKED_CLASSIFICATIONS,
    LEDGER_RELPATH,
    STAGE_4,
    record_test_failure,
    recorded_failures,
)
from sandbox_executor.entrypoint.test_measurement import (
    TestMeasurement,
    configured_timeout,
    run_in_process_group,
    run_test_task,
)
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.dispatch import _test_evidence
from sandbox_executor.flow.github.adapter import PR_HEAD_TIMEOUT_SECONDS, GitHubAdapter
from sandbox_executor.flow.review import background_test_measurement as background_run
from sandbox_executor.flow.review.background_code_state import git_head, same_code_state
from sandbox_executor.flow.review.background_flaky_rerun import background_failure_loop, judge_flaky, judged_flaky_ids
from sandbox_executor.flow.review.background_measurement_record import BackgroundResult, measurement_output
from sandbox_executor.flow.review.background_stage_lifetime import ensure_stage_measurement, full_run_required
from sandbox_executor.flow.review.background_suite_run import _measure_background_suite, _SuiteRunHooks
from sandbox_executor.flow.review.head_test_evidence import (
    TEST_SOURCE_CI_HEAD,
    TEST_SOURCE_RESOLVER_EVIDENCE,
    TEST_SOURCE_STAGE_3,
    HeadEvidenceDecisionInput,
    PrHeadLookup,
    _attach_local_counts,
    _attribute_test_source,
    _discard_stale_github_pass,
    _failed,
    _has_passing_ci_rejection,
    _is_stage_3_measured,
    _LocalTestOutcome,
    _measured_failed,
    _MeasurementWithOutput,
    _needs_pr_head,
    attach_stage_3_evidence,
    choose_evidence,
    head_pre_existing_ids,
    require_green_head_ci,
    stage_3_pre_existing_ids,
)
from sandbox_executor.flow.review.head_test_evidence import has_pass_marker as has_pass_marker
from sandbox_executor.flow.review.local_test_excerpt import (
    _pre_existing_detail,
    attach_local_test_excerpt,
    local_test_excerpt,
    measured_failure_excerpt,
)
from sandbox_executor.flow.review.resolver_test_head import (
    _resolver_measured_note,
    _resolver_reuse_note,
    _resolver_verified_head,
)
from sandbox_executor.flow.review.targeted_local_tests import _attach_test_run, _review_test_request, _stage_3_head
from sandbox_executor.git import run_git

logger = logging.getLogger(__name__)


def _measure_with_short_summary(repo_dir: str, **targeted: Any) -> TestMeasurement:
    measurement, output = measure_selection(repo_dir, **targeted)
    return _MeasurementWithOutput(**vars(measurement), full_output=output)


# why: a seam tests replace, so no real ``uv run task test`` starts.
run_measurement: Callable[..., TestMeasurement] = _measure_with_short_summary


def background_suite() -> background_run.BackgroundSuite:
    wait = background_run.suite_wait_bound(configured_timeout())
    hooks = _SuiteRunHooks(run_test_task, recorded_failures, TestMeasurement)
    measure = functools.partial(_measure_background_suite, hooks=hooks)
    return background_run.BackgroundSuite(
        measure, ShortSummaryRunner, TestMeasurement, wait, run_in_process_group, recorded_failures
    )


FailureLoopFactory = Callable[..., "TestFailureLoop | None"]
_targeted_request = functools.partial(_review_test_request, changed_paths_since=changed_paths_since_merge_base)


def _measured_with_output(repo_dir: str, **targeted: Any) -> tuple[TestMeasurement, str]:
    measurement = run_measurement(repo_dir, **targeted)
    return measurement, measurement_output(measurement)


def _default_review_failure_loop(
    repo_dir: str, context: FlowContext, run: SelectionRun | None = None
) -> TestFailureLoop:
    branch = context.execution_branch or context.intent_branch or ""
    ports = LoopPorts(
        run_selection=run or functools.partial(_measured_with_output, repo_dir, **_targeted_request(context, repo_dir)),
        rerun_ids=functools.partial(run_failing_ids, cwd=repo_dir),
        base_rerun=BaseSnapshot(repo_dir, str(context.intent_data.get("target_branch") or "main")),
        record=functools.partial(
            record_test_failure,
            os.path.join(context.target_worktree, *LEDGER_RELPATH),
            branch=branch,
            execution_id=next((part for part in branch.split("/") if part.startswith("E-")), ""),
        ),
        stage=STAGE_4,
        head_sha=functools.partial(git_head, repo_dir),
        # why: the Stage 4 resolver is the fix turn; the gate only feeds it the evidence.
        fix_turn=None,
        checkpoint_path=context.checkpoint_path,
    )
    return TestFailureLoop(ports)


# why: a seam tests replace, so a scripted failing head starts no diagnosis re-run.
_review_failure_loop: Callable[..., TestFailureLoop | None] = _default_review_failure_loop


class _ReviewLocalTests:
    targeted: Callable[[], dict[str, Any]] = dict

    def __init__(self, repo_dir: str, head_sha: str = "", *, failure_loop: FailureLoopFactory | None = None) -> None:
        self._repo_dir = repo_dir
        self._head_sha = head_sha
        self._cache: dict[str, _LocalTestOutcome] = {}
        self._failure_loop = failure_loop
        self.loop_outcomes: dict[str, LoopOutcome] = {}
        self.pre_existing_failures: dict[str, tuple[str, ...]] = {}
        self.background: background_run.BackgroundTestMeasurement | None = None

    def _head(self) -> str:
        res = run_git(["rev-parse", "HEAD"], cwd=self._repo_dir, check=False)
        return res.stdout.strip() if res.returncode == 0 and res.stdout.strip() else self._head_sha

    def measure(self) -> _LocalTestOutcome:
        head = self._head() or "unknown"
        if head not in self._cache:
            background = self.background.result_for(head) if self.background is not None else None
            self.background = self.background if background is not None else None
            measurement = background.measurement if background else run_measurement(self._repo_dir, **self.targeted())
            if (loop := self._loop_for(background, measurement)) is not None:
                measurement = self._diagnosed(head, loop, measurement)
                judge_flaky(self.background if background else None, self.loop_outcomes.get(head))
            settled = self.background.finished_result() if self.background and background else None
            measurement = settled.measurement if settled and settled.blocks else measurement
            failed = _measured_failed(settled, measurement, self.pre_existing_failures, head)
            self._cache[head] = _LocalTestOutcome(measurement.rate, failed, measurement)
        return self._cache[head]

    def _loop_for(self, background: BackgroundResult | None, measurement: TestMeasurement) -> TestFailureLoop | None:
        if self._failure_loop is None:
            return None
        if background is not None:
            return background_failure_loop(self._failure_loop, MAX_FLAKY_RERUNS, self.background)
        return self._failure_loop() if _failed(measurement) else None

    def _diagnosed(self, head: str, loop: TestFailureLoop, measurement: TestMeasurement) -> TestMeasurement:
        try:
            outcome = self.loop_outcomes[head] = loop.run(measurement, measurement_output(measurement))
            if pre_existing := head_pre_existing_ids(self._repo_dir, loop, outcome, pre_existing_untouched):
                self.pre_existing_failures[head] = pre_existing
        except Exception:
            # why: a broken diagnosis must not end the review; the failed measurement still feeds the CI finding.
            logger.exception("Stage 4 test failure loop failed for %s", head[:7])
            return measurement
        return outcome.measurement


def _attach_test_failure(
    ci_status: dict[str, Any], outcome: LoopOutcome | None, *, checkpoint_path: str | None = None
) -> None:
    if outcome is None:
        return
    payload: dict[str, Any] = {
        "classification": outcome.classification,
        "status": outcome.status,
        "failing_ids": list(outcome.failing_ids),
        "excerpts": dict(outcome.excerpts),
        "signature": outcome.signature,
        "rows": [row.get("action_id") for row in outcome.rows],
    }
    if outcome.status == "blocked" and outcome.classification in BLOCKED_CLASSIFICATIONS:
        payload["blocked_evidence"] = outcome.evidence_text
    if outcome.parked and (record := outcome.parked_record()) is not None:
        record["checkpoint_path"] = record.get("checkpoint_path") or checkpoint_path
        payload["blocked_on"] = record["blocked_on"]
        payload["parked_record"] = record
    ci_status["test_failure"] = payload


class _ReviewTestGate:
    def __init__(
        self,
        context: FlowContext,
        repo_dir: str,
        pr_head: Callable[[str], str | None] | None = None,
        target: str = "",
        proxy_env: Mapping[str, str] | None = None,
    ) -> None:
        exec_result = context.stage_results.get("execute")
        self._context = context
        self._repo_dir = repo_dir
        env = dict(proxy_env or {})
        reader = pr_head or (lambda t: GitHubAdapter(repo_dir, env).pr_head_sha(t, PR_HEAD_TIMEOUT_SECONDS))
        self._get_pr_head = PrHeadLookup(reader, target or context.execution_branch or context.intent_branch or "")
        self._stage_3 = (exec_result.payload if exec_result else None) or {}
        rate, exit_code = _test_evidence(exec_result)
        self._stage_3_pre_existing = stage_3_pre_existing_ids(self._stage_3, FailureClass.PRE_EXISTING.value)
        stage_3_failed = not self._stage_3_pre_existing and (exit_code != 0 or (rate is not None and rate < 1.0))
        self.stage_3_evidence = (rate, stage_3_failed)
        self.stage_3_head = _stage_3_head(context, self._stage_3)
        self._tester = _ReviewLocalTests(
            repo_dir, failure_loop=lambda *run: _review_failure_loop(repo_dir, context, *run)
        )
        self._tester.targeted = functools.partial(_targeted_request, context, repo_dir)
        self._tester.background = ensure_stage_measurement(context, repo_dir, background_suite)
        self._resolver_heads: set[str] = set()
        self._resolver_passed_heads: set[str] = set()
        self._resolver_measured_heads: set[str] = set()
        self._logged_evidence: set[tuple[str, str]] = set()

    def accept_resolver_evidence(self, head_sha: str, dispositions: Sequence[Any]) -> None:
        if not head_sha or not _has_passing_ci_rejection(dispositions):
            return
        if self._tester._head() != head_sha:
            # why: the resolver pushed, so the checkout is no longer the head its evidence describes.
            return
        outcome = self._tester.measure()
        genuinely_passed = outcome.rate == 1.0 and outcome.measurement.exit_code == 0
        if not outcome.failed and genuinely_passed and not outcome.measurement.run_error:
            self._resolver_heads.add(head_sha)
            self._resolver_measured_heads.add(head_sha)

    def record_resolver_passed_head(self, head_sha: str, *, pushed: bool, tests_passed: bool) -> None:
        if verified := _resolver_verified_head(pushed=pushed, tests_passed=tests_passed, new_head=head_sha):
            self._resolver_passed_heads.add(verified)

    def needs_ci_registration(self) -> bool:
        current_head = self._tester._head()
        is_resolver_head = bool(current_head) and current_head in self._resolver_heads
        return not is_resolver_head and not _is_stage_3_measured(self.stage_3_evidence, self.stage_3_head, current_head)

    def advance_ledger_head(self, old_head: str, new_head: str) -> None:
        if not old_head or not new_head or old_head == new_head:
            return
        if self._context.background_measurement_active() and not same_code_state(self._repo_dir, old_head, new_head):
            return
        if old_head in self._resolver_passed_heads or old_head in self._resolver_heads:
            self._resolver_heads.add(new_head)
        if old_head in self._resolver_measured_heads:
            self._resolver_measured_heads.add(new_head)
        if old_head in self._tester._cache:
            self._tester._cache[new_head] = self._tester._cache[old_head]
        if old_head in self._tester.pre_existing_failures:
            self._tester.pre_existing_failures[new_head] = self._tester.pre_existing_failures[old_head]
        if self.stage_3_head == old_head:
            self.stage_3_head = new_head

    def started_runs(self) -> tuple[tuple[_LocalTestOutcome, ...], tuple[LoopOutcome, ...]]:
        return tuple(self._tester._cache.values()), tuple(self._tester.loop_outcomes.values())

    def _attach_review_local_evidence(self, ci_status: dict[str, Any], head: str, outcome: _LocalTestOutcome) -> str:
        _attach_local_counts(ci_status, outcome)
        if pre_existing := self._tester.pre_existing_failures.get(head):
            ci_status["pre_existing_test_failures"] = list(pre_existing)
            return _pre_existing_detail(outcome.rate, pre_existing)
        _attach_test_failure(
            ci_status, self._tester.loop_outcomes.get(head), checkpoint_path=self._context.checkpoint_path
        )
        detail = outcome.measurement.run_error or f"rate {outcome.rate}, failed={outcome.failed}"
        # why: the passing run's output is not evidence of a failure, so the excerpt exists only on a failed run.
        excerpt = local_test_excerpt(ci_status, measured_failure_excerpt(outcome.measurement)) if outcome.failed else ""
        attach_local_test_excerpt(ci_status, excerpt)
        return f"{detail}; {excerpt}" if excerpt else detail

    def evidence(self, ci_status: dict[str, Any], dry_run: bool | None = None) -> tuple[float | None, bool]:
        if bool(dry_run or self._context.dry_run):
            _attribute_test_source(ci_status, self._stage_3, None)
            return self.stage_3_evidence

        current_head = self._tester._head()
        need_pr = _needs_pr_head(ci_status, current_head, self._resolver_heads)
        pr_head = self._get_pr_head(current_head) if need_pr else ""
        measured = bool(self._tester._cache)
        source = choose_evidence(
            HeadEvidenceDecisionInput(
                ci_status=ci_status,
                stage_3_evidence=self.stage_3_evidence,
                stage_3_head=self.stage_3_head,
                current_head=current_head,
                pr_head_sha=pr_head,
                resolver_heads=frozenset(self._resolver_heads),
                background_current=full_run_required(self._context, self._tester.background, current_head, measured),
            )
        )
        if judged_flaky_ids(self._tester, current_head):
            require_green_head_ci(ci_status, current_head, pr_head)
        else:
            _discard_stale_github_pass(ci_status, source)

        rate: float | None
        if source == TEST_SOURCE_RESOLVER_EVIDENCE:
            measured = current_head in self._resolver_measured_heads
            # why: the note must not claim a skipped suite for heads a real local measurement confirmed.
            detail = _resolver_measured_note(current_head) if measured else _resolver_reuse_note(current_head)
            rate, failed = 1.0, False
            if (cached := self._tester._cache.get(current_head)) is not None:
                _attach_local_counts(ci_status, cached)
        elif source == TEST_SOURCE_CI_HEAD:
            rate, failed, detail = 1.0, False, "all_passed=True"
        elif source == TEST_SOURCE_STAGE_3:
            rate, failed = self.stage_3_evidence
            detail = attach_stage_3_evidence(ci_status, self._stage_3, (rate, failed), self._stage_3_pre_existing)
        else:
            outcome = self._tester.measure()
            rate, failed = outcome.rate, outcome.failed
            detail = self._attach_review_local_evidence(ci_status, current_head, outcome)

        ci_status["test_source"] = source
        ci_status["test_head_sha"] = current_head
        _attach_test_run(ci_status, self._context, self._stage_3, self._tester._cache)

        sha7 = current_head[:7] if current_head else "unknown"
        if (current_head, source) not in self._logged_evidence:
            self._context.log(f"[Review Loop] Test evidence for {sha7}: {source} ({detail}).")
            self._logged_evidence.add((current_head, source))

        return rate, failed
