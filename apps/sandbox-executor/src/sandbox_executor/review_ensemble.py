from __future__ import annotations

import functools
import logging
import os
import shutil
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from sandbox_executor.agent_runner import AgentRunner, StandardAgentRunner, get_runner
from sandbox_executor.budgets import Budgets, StageTimer, load_budgets
from sandbox_executor.ensemble_size import DEFAULT_ENSEMBLE_SIZE as DEFAULT_ENSEMBLE_SIZE
from sandbox_executor.review_ensemble_parallel import (
    DEFAULT_REVIEWER_CONCURRENCY,
    dispatch_reviewers_concurrent,
    validate_reviewer_concurrency,
)
from sandbox_executor.review_ensemble_prompt import REVIEW_REPORT_SPEC as REVIEW_REPORT_SPEC
from sandbox_executor.review_ensemble_prompt import build_reviewer_prompt as build_reviewer_prompt
from sandbox_executor.review_ensemble_prompt import load_review_template
from sandbox_executor.review_ensemble_serialization import deserialize_review_outcome as deserialize_review_outcome
from sandbox_executor.review_ensemble_serialization import deserialize_reviewer_result as deserialize_reviewer_result
from sandbox_executor.review_ensemble_serialization import serialize_review_outcome as serialize_review_outcome
from sandbox_executor.review_ensemble_serialization import serialize_reviewer_result as serialize_reviewer_result
from sandbox_executor.review_ensemble_support import (
    REPORT_NAME,
    _contained_path,
    _iteration_dir_rel,
    _pass_key,
    _read_report,
    _record,
    _restored,
    _turn_failure,
    _write_turn_inputs,
)
from sandbox_executor.review_ensemble_support import REVIEW_ROOT_REL as REVIEW_ROOT_REL
from sandbox_executor.review_ensemble_support import _any_reviewer_objects as _any_reviewer_objects
from sandbox_executor.review_ensemble_support import decide_consensus as decide_consensus
from sandbox_executor.review_ensemble_support import format_agent_cmd_for_display as format_agent_cmd_for_display
from sandbox_executor.review_ensemble_support import reviewer_report_rel as reviewer_report_rel
from sandbox_executor.review_ensemble_trailer import parse_review_trailer as parse_review_trailer
from sandbox_executor.review_ensemble_trailer import render_review_trailer as render_review_trailer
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
from sandbox_executor.review_failure import OnceSleeper, log_failed_turn, retry_wait
from sandbox_executor.review_request import ReviewRequest, build_scoped_diff, format_scoped_body
from sandbox_executor.review_target import ReviewTarget
from sandbox_executor.review_transient_retry import retry_transient_reviewer
from sandbox_executor.reviewer_result_store import saved_pass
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

ENSEMBLE_SIZE_HELP = (
    "Number of independent reviewer agent turns per iteration; approval needs every reviewer to approve with zero "
    "findings (default: 3)"
)
# why: one ensemble is one review iteration, so all of its reviewers share a single stage timer.
REVIEW_STAGE = "review"


def build_review_request(  # noqa: PLR0913
    target: ReviewTarget,
    base_ref: str,
    iteration: int,
    pr_title: str,
    pr_body: str,
    repo_dir: str,
    *,
    review_paths: Sequence[str] | None = None,
) -> ReviewRequest:
    if not target.head_sha:
        raise RuntimeError(f"'{target.head_branch}' has no resolved head commit to review")
    diff_text, scoped = build_scoped_diff(repo_dir, base_ref, target.head_sha, review_paths=review_paths)
    body = format_scoped_body(target.body or pr_body, scoped)
    return ReviewRequest(repo_dir, target.head_sha, base_ref, target.title or pr_title, body, diff_text, iteration)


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
        result = _judged_report(outcome, request.repo_dir, report_rel, index, agent, model)
    except (Exception, SystemExit) as error:
        elapsed = round(time.monotonic() - started, 3)
        reason = f"reviewer turn or judging raised {type(error).__name__}: {error}"
        return _logged(replace(ReviewerResult.failed(index, agent, model, report_rel, reason), elapsed_seconds=elapsed))
    elapsed = round(time.monotonic() - started, 3)
    return _logged(replace(result, elapsed_seconds=elapsed))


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
    prompt_file, intent_file = _write_turn_inputs(scratch, prompt, request)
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
            stdin_file=prompt_file if getattr(runner, "uses_stdin", False) else None,
            prompt_file=prompt_file,
        )
        _log_turn_completion(outcome)
        return outcome
    finally:
        if runner is not None and hasattr(runner, "cleanup_ephemeral_credentials"):
            runner.cleanup_ephemeral_credentials()


def _command_builder(runner: AgentRunner, model: str, prompt_file: str, intent_file: str) -> Callable[[str], list[str]]:
    def build_cmd(prompt_text: str) -> list[str]:
        cmd = runner.build_cmd(model, prompt_file, intent_file, prompt_text)
        formatted = format_agent_cmd_for_display(cmd)
        logger.info("Running command: %s", formatted)
        print(f"Running command: {formatted}")
        return cmd

    return build_cmd


def _log_turn_completion(outcome: AuthoringOutcome) -> None:
    if not outcome.turns:
        return
    result = outcome.last
    report = outcome.report
    if report is not None and report.usable:
        if result.returncode != 0 or result.truncated:
            logger.info(
                "Info: reviewer agent exited with code %d (stop reason: %s) after writing a valid review report; "
                "treating the exit status as informational.",
                result.returncode,
                result.stop_reason or "unknown",
            )
    elif result.returncode != 0:
        log_failed_turn(logger, result)


def _judged_report(  # noqa: PLR0913
    outcome: AuthoringOutcome, repo_dir: str, report_rel: str, index: int, agent: str, model: str
) -> ReviewerResult:
    # why: judging errors are caught by run_reviewer's guard, so the failure is recorded with the turn's elapsed time.
    return _result_from_outcome(outcome, repo_dir, report_rel, index, agent, model)


def _result_from_outcome(  # noqa: PLR0913
    outcome: AuthoringOutcome, repo_dir: str, report_rel: str, index: int, agent: str, model: str
) -> ReviewerResult:
    failure = _turn_failure(outcome)
    if failure is not None:
        return ReviewerResult.failed(index, agent, model, report_rel, failure)
    text = _read_report(os.path.join(repo_dir, report_rel))
    if text is None:
        reason = _turn_failure(outcome, report_missing=True) or "the reviewer wrote no report"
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
    counts = result.counts
    _announce(
        f"Reviewer {result.index} ({result.agent}) {result.status}{duration}: "
        f"critical {counts.critical}, important {counts.important}, nit {counts.nit}"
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
    # why: concurrent reviewers share the single quota wait, so its once-gate check must be atomic across threads.
    retry_lock: threading.Lock = field(default_factory=threading.Lock)

    def dispatch(self, index: int) -> ReviewerResult:
        return _dispatch_reviewer(self, index)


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
    return retry_transient_reviewer(run, result, discard_scratch)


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
    seams = _shared_seams(request, seams)
    iteration_rel = _iteration_dir_rel(request.iteration)
    clear_error = _clear_iteration(request.repo_dir, iteration_rel)
    if clear_error is not None:
        return [_undispatched(request, index, agent, model, clear_error) for index in range(1, size + 1)]
    kept = _kept_from_partial_pass(request, size)
    results: list[ReviewerResult] = []
    slots = _ReviewerSlots(request, agent, model, seams, OnceSleeper(sleep))
    if concurrency > 1:
        # why: concurrent reviewers keep each other's in-flight scratch on disk, so a reviewer may read another's
        # why: in-flight work; each owns its own reviewer-<n> scratch and the trade-off buys the wall-clock overlap.
        dispatched = iter(
            dispatch_reviewers_concurrent(
                [index for index in range(1, size + 1) if index not in kept], slots.dispatch, concurrency=concurrency
            )
        )
        for index in range(1, size + 1):
            _record(request, results, kept[index] if index in kept else next(dispatched))
    else:
        for index in range(1, size + 1):
            if index in kept:
                _record(request, results, kept[index])
                continue
            isolation_error = _isolate(
                request.repo_dir, results, consequence="stopping the ensemble", level=logging.ERROR
            )
            if isolation_error is not None:
                results.append(_undispatched(request, index, agent, model, isolation_error))
                continue
            _record(request, results, slots.dispatch(index))
    _remove_leftovers(request.repo_dir, results, iteration_rel)
    return results


# why: a full pass on the unchanged head was not cut short, so it is reviewed again as before; only COMPLETED
# why: verdicts are reused, so a FAILED or missing slot is dispatched again and the consensus stays fail-closed.
def _kept_from_partial_pass(request: ReviewRequest, size: int) -> dict[int, ReviewerResult]:
    saved = saved_pass(request.repo_dir, request.iteration, _pass_key(request))
    if saved is None:
        return {}
    pass_number, reviewers = saved
    kept: dict[int, ReviewerResult] = {}
    for index in range(1, size + 1):
        result = _restored(index, reviewers[index]) if index in reviewers else None
        if result is not None:
            kept[index] = replace(result, report_path=reviewer_report_rel(request.iteration, index))
    if len(kept) == size:
        return {}
    for index, result in kept.items():
        _announce(
            f"Reviewer {index} ({result.agent}) {result.verdict} kept from iteration {pass_number} "
            f"on unchanged head {request.head_sha}; not dispatched again."
        )
    return kept


def _shared_seams(request: ReviewRequest, seams: Mapping[str, Any]) -> dict[str, Any]:
    shared = dict(seams)
    budgets = shared.get("budgets") or load_budgets(os.environ)
    shared["budgets"] = budgets
    if shared.get("stage_timer") is None:
        shared["stage_timer"] = StageTimer(REVIEW_STAGE, budgets.stage_seconds(REVIEW_STAGE))
    if shared.get("template_text") is None:
        shared["template_text"] = load_review_template(request.repo_dir)
    return shared


def _clear_iteration(repo_dir: str, iteration_rel: str) -> str | None:
    try:
        _remove_scratch(repo_dir, iteration_rel)
    except (OSError, ValueError) as error:
        logger.error(
            "Could not clear %s before the ensemble (%s); no reviewer is dispatched.",
            iteration_rel,
            type(error).__name__,
        )
        return f"isolation from an earlier run could not be guaranteed: {error}"
    return None


def _undispatched(request: ReviewRequest, index: int, agent: str, model: str, reason: str) -> ReviewerResult:
    report_rel = reviewer_report_rel(request.iteration, index)
    return _logged(ReviewerResult.failed(index, agent, model, report_rel, reason))


# why: a leftover that cannot be removed is logged and left in place; the results already stand.
def _remove_leftovers(repo_dir: str, results: Sequence[ReviewerResult], iteration_rel: str) -> None:
    try:
        _remove_scratch(repo_dir, iteration_rel)
    except (OSError, ValueError) as error:
        logger.warning(
            "Could not remove %s after the ensemble (%s); earlier reports may remain.",
            iteration_rel,
            type(error).__name__,
        )
    _isolate(repo_dir, results, consequence="it may remain", level=logging.WARNING)


def _isolate(repo_dir: str, earlier: Sequence[ReviewerResult], *, consequence: str, level: int) -> str | None:
    for result in earlier:
        scratch_rel = os.path.dirname(result.report_path)
        try:
            _remove_scratch(repo_dir, scratch_rel)
        except (OSError, ValueError) as error:
            logger.log(level, "Could not remove reviewer %d's scratch directory; %s.", result.index, consequence)
            return f"isolation from earlier reviewers could not be guaranteed: {error}"
        if os.path.lexists(os.path.join(repo_dir, result.report_path)):
            return "isolation from earlier reviewers could not be guaranteed: an earlier report is still present"
    return None
