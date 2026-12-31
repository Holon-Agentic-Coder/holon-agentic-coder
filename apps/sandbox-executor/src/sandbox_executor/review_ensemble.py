from __future__ import annotations

import functools
import logging
import os
import shutil
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from sandbox_executor import review_isolation_failure as _iso
from sandbox_executor import review_stall_budget as _stall_budget
from sandbox_executor.agent_runner import AgentRunner, StandardAgentRunner, get_runner
from sandbox_executor.budgets import Budgets, StageTimer, load_budgets
from sandbox_executor.ensemble_size import DEFAULT_ENSEMBLE_SIZE as DEFAULT_ENSEMBLE_SIZE
from sandbox_executor.review_ensemble_isolation import (
    COPY_TIMING_CALLBACK_SEAM,
    concurrent_reviewer_session,
    isolate_earlier_reviewers,
    isolated_reviewer,
)
from sandbox_executor.review_ensemble_packing import pack_loose_objects_if_needed
from sandbox_executor.review_ensemble_parallel import (
    DEFAULT_REVIEWER_CONCURRENCY,
    dispatch_reviewers_concurrent,
    validate_reviewer_concurrency,
)
from sandbox_executor.review_ensemble_prompt import REVIEW_REPORT_SPEC, build_reviewer_prompt, load_review_template
from sandbox_executor.review_ensemble_serialization import deserialize_review_outcome as deserialize_review_outcome
from sandbox_executor.review_ensemble_serialization import deserialize_reviewer_result as deserialize_reviewer_result
from sandbox_executor.review_ensemble_serialization import serialize_review_outcome as serialize_review_outcome
from sandbox_executor.review_ensemble_serialization import serialize_reviewer_result as serialize_reviewer_result
from sandbox_executor.review_ensemble_support import (
    ENSEMBLE_SIZE_HELP,
    REPORT_NAME,
    REVIEW_STAGE,
    _clear_iteration,
    _command_builder,
    _contained_path,
    _iteration_dir_rel,
    _kept_from_partial_pass,
    _logged_outcome,
    _read_report,
    _shared_seams,
    _turn_failure,
    _write_turn_inputs,
    build_review_request,
)
from sandbox_executor.review_ensemble_support import REVIEW_ROOT_REL as REVIEW_ROOT_REL
from sandbox_executor.review_ensemble_support import decide_consensus as decide_consensus
from sandbox_executor.review_ensemble_support import format_agent_cmd_for_display as format_agent_cmd_for_display
from sandbox_executor.review_ensemble_support import reviewer_report_rel as reviewer_report_rel
from sandbox_executor.review_ensemble_trailer import parse_review_trailer, render_review_trailer
from sandbox_executor.review_ensemble_types import MAX_REASON_CHARS as MAX_REASON_CHARS
from sandbox_executor.review_ensemble_types import SEVERITIES as SEVERITIES
from sandbox_executor.review_ensemble_types import TRAILER_CLOSE as TRAILER_CLOSE
from sandbox_executor.review_ensemble_types import TRAILER_OPEN as TRAILER_OPEN
from sandbox_executor.review_ensemble_types import ConsensusVerdict as ConsensusVerdict
from sandbox_executor.review_ensemble_types import ParsedTrailer as ParsedTrailer
from sandbox_executor.review_ensemble_types import ReviewCounts as ReviewCounts
from sandbox_executor.review_ensemble_types import ReviewerResult as ReviewerResult
from sandbox_executor.review_ensemble_types import ReviewerStatus as ReviewerStatus
from sandbox_executor.review_ensemble_types import ReviewerVerdict as ReviewerVerdict
from sandbox_executor.review_ensemble_types import ReviewFinding as ReviewFinding
from sandbox_executor.review_ensemble_types import TrailerError as TrailerError
from sandbox_executor.review_failure import OnceSleeper, retry_wait
from sandbox_executor.review_request import ReviewRequest
from sandbox_executor.review_scoped_hand_back import flag_result, retry_or_hand_back
from sandbox_executor.turns import AuthoringOutcome, TurnRunner, run_turn, supervise_authoring_turn

__all__ = [
    "DEFAULT_ENSEMBLE_SIZE",
    "ENSEMBLE_SIZE_HELP",
    "REVIEW_REPORT_SPEC",
    "REVIEW_STAGE",
    "SEVERITIES",
    "TRAILER_CLOSE",
    "TRAILER_OPEN",
    "ConsensusVerdict",
    "ParsedTrailer",
    "ReviewCounts",
    "ReviewFinding",
    "ReviewRequest",
    "ReviewerResult",
    "ReviewerStatus",
    "ReviewerVerdict",
    "TrailerError",
    "build_review_request",
    "build_reviewer_prompt",
    "decide_consensus",
    "format_agent_cmd_for_display",
    "parse_review_trailer",
    "render_review_trailer",
    "reviewer_report_rel",
    "run_ensemble",
    "run_reviewer",
]

logger = logging.getLogger(__name__)


def _remove_scratch(repo_dir: str, rel: str) -> None:
    path = _contained_path(repo_dir, rel)
    if os.path.lexists(path):
        shutil.rmtree(path)


def _prepare_scratch(repo_dir: str, rel: str) -> str:
    _remove_scratch(repo_dir, rel)
    path = _contained_path(repo_dir, rel)
    os.makedirs(path)
    return path


RunnerFactory = Callable[[str], StandardAgentRunner]


# why: SystemExit from the runner factory or credential validation must fail only this reviewer.
def run_reviewer(  # noqa: PLR0913
    request: ReviewRequest,
    index: int,
    agent: str,
    model: str,
    *,
    template_text: str | None = None,
    turn_runner: TurnRunner = run_turn,
    runner_factory: RunnerFactory = get_runner,
    budgets: Budgets | None = None,
    stage_timer: StageTimer | None = None,
    copy_seconds: float | None = None,
) -> ReviewerResult:
    report_rel = reviewer_report_rel(request.iteration, index)
    budgets = budgets or load_budgets(os.environ)
    timer = stage_timer or StageTimer(REVIEW_STAGE, budgets.stage_seconds(REVIEW_STAGE))
    template = template_text if template_text is not None else load_review_template(request.repo_dir)
    _announce(f"Reviewer {index} ({agent}, model={model}) starting iteration {request.iteration}")
    started = time.monotonic()
    try:
        outcome = _supervise_reviewer_turn(
            request, report_rel, agent, model, template, turn_runner, runner_factory, budgets, timer
        )
        # why: an unexpected error turning or judging one reviewer fails only that reviewer, never the ensemble.
        # why: judging errors are caught by run_reviewer's guard, so the failure records the turn's elapsed time.
        result = flag_result(_result_from_outcome(outcome, request, report_rel, index, agent, model), outcome, request)
    except (Exception, SystemExit) as error:
        reason = f"reviewer turn or judging raised {type(error).__name__}: {error}"
        failed = ReviewerResult.failed(index, agent, model, report_rel, reason)
        return _logged(replace(failed, elapsed_seconds=round(time.monotonic() - started, 3), copy_seconds=copy_seconds))
    return _logged(replace(result, elapsed_seconds=round(time.monotonic() - started, 3), copy_seconds=copy_seconds))


def _supervise_reviewer_turn(  # noqa: PLR0913
    request: ReviewRequest,
    report_rel: str,
    agent: str,
    model: str,
    template: str,
    turn_runner: TurnRunner,
    runner_factory: RunnerFactory,
    budgets: Budgets,
    timer: StageTimer,
) -> AuthoringOutcome:
    scratch = _prepare_scratch(request.repo_dir, os.path.dirname(report_rel))
    prompt = build_reviewer_prompt(template, request, report_rel)
    prompt_file, intent_file, turn_env = _write_turn_inputs(scratch, prompt, request)
    runner: AgentRunner | None = None
    try:
        runner = runner_factory(agent)
        build_cmd = _command_builder(runner, model, prompt_file, intent_file)
        outcome = supervise_authoring_turn(
            build_cmd,
            prompt,
            artefact_path=os.path.join(scratch, REPORT_NAME),
            artefact_rel=report_rel,
            spec=REVIEW_REPORT_SPEC,
            stage=REVIEW_STAGE,
            turn_budgets=budgets.turn,
            stage_timer=timer,
            run=turn_runner,
            modify_code=False,
            context=prompt,
            cwd=request.repo_dir,
            env=turn_env(runner),
            stdin_file=prompt_file if getattr(runner, "uses_stdin", False) else None,
            prompt_file=prompt_file,
        )
        return _logged_outcome(outcome, request, report_rel)
    finally:
        if runner is not None and hasattr(runner, "cleanup_ephemeral_credentials"):
            runner.cleanup_ephemeral_credentials()


def _result_from_outcome(  # noqa: PLR0913
    outcome: AuthoringOutcome, request: ReviewRequest, report_rel: str, index: int, agent: str, model: str
) -> ReviewerResult:
    failure = _turn_failure(outcome, request, report_rel)
    if failure is not None:
        failed = ReviewerResult.failed(index, agent, model, report_rel, failure)
        return _stall_budget.attach_partial_output(failed, outcome, os.path.join(request.repo_dir, report_rel))
    text = _read_report(os.path.join(request.repo_dir, report_rel))
    if text is None:
        reason = _turn_failure(outcome, request, report_rel, report_missing=True) or "the reviewer wrote no report"
        wait = retry_wait(outcome.last, os.environ) if outcome.breach is None and outcome.turns else None
        return replace(ReviewerResult.failed(index, agent, model, report_rel, reason), retry_after_seconds=wait)
    try:
        parsed = parse_review_trailer(text)
    except TrailerError as error:
        return ReviewerResult.failed(index, agent, model, report_rel, f"invalid review trailer: {error}")
    return ReviewerResult.completed(index, agent, model, report_rel, text, parsed)


# why: only index, agent, status and counts are logged, never prompt or report content.
def _logged(result: ReviewerResult) -> ReviewerResult:
    duration = f" in {result.elapsed_seconds:.3f}s" if result.elapsed_seconds is not None else ""
    copy_part = f", copy {result.copy_seconds:.3f}s" if result.copy_seconds is not None else ""
    _announce(
        f"Reviewer {result.index} ({result.agent}) {result.status}{duration}{copy_part}: "
        f"critical {result.counts.critical}, important {result.counts.important}, nit {result.counts.nit}"
    )
    return result


# why: the review-loop container configures no log handler, so INFO records would be dropped before the flow log.
def _announce(message: str) -> None:
    logger.info("%s", message)
    if not logger.hasHandlers():
        print(f"{datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')} {message}", flush=True)


# why: in the serial branch reviewers run one after another and earlier scratch is removed first, so no reviewer
# why: sees another's output; a reviewer that cannot be isolated is recorded FAILED, so the consensus fails closed.
@dataclass(frozen=True)
class _ReviewerSlots:
    request: ReviewRequest
    agent: str
    model: str
    seams: dict[str, Any]
    once: OnceSleeper
    diff_paths: int = 0
    # why: concurrent reviewers share the single quota wait, so its once-gate check must be atomic across threads.
    retry_lock: threading.Lock = field(default_factory=threading.Lock)


def _dispatch_reviewer(slots: _ReviewerSlots, index: int) -> ReviewerResult:
    # why: a reviewer that raises fails only itself, so one crashing reviewer never discards the other results.
    try:
        return _dispatch_with_retry(slots, index)
    except Exception as error:
        reason = f"the reviewer raised {type(error).__name__}: {error}"
        return ReviewerResult.failed(
            index, slots.agent, slots.model, reviewer_report_rel(slots.request.iteration, index), reason
        )


def _dispatch_with_retry(slots: _ReviewerSlots, index: int) -> ReviewerResult:
    run = functools.partial(run_reviewer, slots.request, index, slots.agent, slots.model, **slots.seams)
    result = run()
    if (wait := result.retry_after_seconds) is not None:
        # why: the lock makes the once-gate atomic, so only one reviewer spends the single wait and credit.
        with slots.retry_lock:
            waited = slots.once.try_wait(wait)
        if waited:
            logger.warning("Reviewer %d hit a quota; waiting %.0f s for the reset before one retry.", index, wait)
            slots.seams["stage_timer"].credit(wait)
            _remove_scratch(slots.request.repo_dir, os.path.dirname(result.report_path))
            result = run()
    discard_scratch = functools.partial(_remove_scratch, slots.request.repo_dir, os.path.dirname(result.report_path))
    return retry_or_hand_back(run, result, discard_scratch, slots.seams["template_text"])


# why: each result is saved as its reviewer finishes, so a container that dies mid-pass keeps the finished reviews.
def _record_isolated_reviewer(slots: _ReviewerSlots, root: str, results: list[ReviewerResult], index: int) -> None:
    copy_timings: list[float] = []
    iso_seams = {**slots.seams, COPY_TIMING_CALLBACK_SEAM: copy_timings.append}
    try:
        with isolated_reviewer(slots.request, iso_seams, root, slots.agent) as (request, seams):
            result = _dispatch_reviewer(replace(slots, request=request, seams=seams), index)
    except (OSError, RuntimeError, ValueError) as error:
        reason = _iso.isolation_failure_reason(_iso.CONCURRENT_ISOLATION_PREFIX, error)
        report_rel = reviewer_report_rel(slots.request.iteration, index)
        failed = ReviewerResult.failed(index, slots.agent, slots.model, report_rel, reason)
        result = _logged(replace(failed, copy_seconds=next(iter(copy_timings), None)))
    if copy_timings and result.copy_seconds is None:
        result = replace(result, copy_seconds=copy_timings[-1])
    _stall_budget.record_with_paths(slots.request, results, result, slots.diff_paths, _announce)


def run_ensemble(
    request: ReviewRequest,
    *,
    agent: str,
    model: str,
    size: int = DEFAULT_ENSEMBLE_SIZE,
    concurrency: int = DEFAULT_REVIEWER_CONCURRENCY,
    **seams: Any,
) -> list[ReviewerResult]:
    if size < 1:
        return []
    concurrency = validate_reviewer_concurrency(concurrency)
    # why: the sleep seam rides in **seams so the signature keeps its ruff argument budget for `concurrency`.
    sleep = seams.pop("sleep", time.sleep)
    seams, diff_paths = _stall_budget.resolve_pass_budgets(request, model, seams, _announce)
    seams = _shared_seams(seams, functools.partial(load_review_template, request.repo_dir))
    iteration_rel = _iteration_dir_rel(request.iteration)
    if (clear_error := _clear_iteration(request.repo_dir, iteration_rel, _remove_scratch)) is not None:
        return [
            replace(_undispatched(request, index, agent, model, clear_error), diff_paths=diff_paths)
            for index in range(1, size + 1)
        ]
    pack_loose_objects_if_needed(request.repo_dir)
    kept = _kept_from_partial_pass(request, size, _announce)
    results: list[ReviewerResult] = []
    slots = _ReviewerSlots(request, agent, model, seams, OnceSleeper(sleep), diff_paths)
    if concurrency > 1:
        # why: a resume reads only the latest pass, so the kept results are saved before any new one joins them.
        for index in kept:
            _stall_budget.record_with_paths(request, results, kept[index], diff_paths, _announce)
        waiting = [index for index in range(1, size + 1) if index not in kept]
        with concurrent_reviewer_session(request.repo_dir, seams, sleep) as (root, shared):
            dispatch = functools.partial(_record_isolated_reviewer, replace(slots, seams=shared), root, results)
            dispatch_reviewers_concurrent(waiting, dispatch, concurrency=concurrency)
    else:
        for index in range(1, size + 1):
            if index in kept:
                _stall_budget.record_with_paths(request, results, kept[index], diff_paths, _announce)
                continue
            isolation_error = isolate_earlier_reviewers(
                request.repo_dir, results, _remove_scratch, consequence="stopping the ensemble", level=logging.ERROR
            )
            if isolation_error is not None:
                results.append(
                    replace(_undispatched(request, index, agent, model, isolation_error), diff_paths=diff_paths)
                )
                continue
            _stall_budget.record_with_paths(request, results, _dispatch_reviewer(slots, index), diff_paths, _announce)
    _stall_budget.remove_leftovers(request.repo_dir, results, iteration_rel, _remove_scratch)
    return sorted(results, key=lambda result: result.index)


def _undispatched(request: ReviewRequest, index: int, agent: str, model: str, reason: str) -> ReviewerResult:
    report_rel = reviewer_report_rel(request.iteration, index)
    return _logged(ReviewerResult.failed(index, agent, model, report_rel, reason))
