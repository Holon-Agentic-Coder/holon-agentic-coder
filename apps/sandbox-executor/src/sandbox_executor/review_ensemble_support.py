from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, replace
from typing import Any

from sandbox_executor.agent_runner import AgentRunner
from sandbox_executor.budgets import StageTimer, load_budgets
from sandbox_executor.redaction import redact_command_args
from sandbox_executor.review_ensemble_serialization import deserialize_reviewer_result, serialize_reviewer_result
from sandbox_executor.review_ensemble_types import ConsensusVerdict, ReviewerResult, ReviewerStatus, ReviewerVerdict
from sandbox_executor.review_failure import log_failed_turn, missing_report_reason
from sandbox_executor.review_intent_section import intent_section_of, place_intent_section
from sandbox_executor.review_isolation_failure import EARLIER_RUN_ISOLATION_PREFIX, isolation_failure_reason
from sandbox_executor.review_request import ReviewRequest, build_scoped_diff, format_scoped_body
from sandbox_executor.review_scoped_guard import (
    fresh_guard_record,
    guard_record_path,
    read_guard_record,
    scoped_turn_env,
)
from sandbox_executor.review_target_pr import ReviewTarget
from sandbox_executor.review_turn_trace import (
    REQUEST_NAME,
    REWRITTEN_REQUEST_REFUSAL,
    SCOPED_INPUTS_KEY,
    UNMEASURED_REFUSAL,
    full_suite_refusal,
    log_refused_verdict,
    log_scoped_inputs,
    log_scoped_turns,
    read_scoped_inputs,
    with_event_stream,
)
from sandbox_executor.reviewer_result_store import PassKey, persist_reviewer_result, saved_pass
from sandbox_executor.turns import AuthoringOutcome

logger = logging.getLogger(__name__)

ENSEMBLE_SIZE_HELP = (
    "Number of independent reviewer agent turns per iteration; approval needs every reviewer to approve with zero "
    "findings (default: 3)"
)
REVIEW_ROOT_REL = "tmp/review"
REPORT_NAME = "report.md"
# why: one ensemble is one review iteration, so all of its reviewers share a single stage timer.
REVIEW_STAGE = "review"
_AGENT_ARG_DISPLAY_LEN = 100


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
    # why: the body of an existing pull request wins over the given one, which alone carries the effective intent
    described = place_intent_section(target.body or pr_body, intent_section_of(pr_body))
    body = format_scoped_body(described, scoped)
    return ReviewRequest(repo_dir, target.head_sha, base_ref, target.title or pr_title, body, diff_text, iteration)


def _shared_seams(seams: Mapping[str, Any], load_template: Callable[[], str]) -> dict[str, Any]:
    shared = dict(seams)
    budgets = shared.get("budgets") or load_budgets(os.environ)
    shared["budgets"] = budgets
    if shared.get("stage_timer") is None:
        shared["stage_timer"] = StageTimer(REVIEW_STAGE, budgets.stage_seconds(REVIEW_STAGE))
    if shared.get("template_text") is None:
        shared["template_text"] = load_template()
    return shared


def _command_builder(runner: AgentRunner, model: str, prompt_file: str, intent_file: str) -> Callable[[str], list[str]]:
    scoped = read_scoped_inputs(intent_file) is not None

    def build_cmd(prompt_text: str) -> list[str]:
        cmd = runner.build_cmd(model, prompt_file, intent_file, prompt_text)
        if scoped:
            cmd = with_event_stream(cmd)
        formatted = format_agent_cmd_for_display(cmd)
        logger.info("Running command: %s", formatted)
        print(f"Running command: {formatted}")
        return cmd

    return build_cmd


def _logged_outcome(outcome: AuthoringOutcome, request: ReviewRequest, report_rel: str) -> AuthoringOutcome:
    if not outcome.turns:
        return outcome
    result = outcome.last
    report = outcome.report
    if request.scoped_inputs is not None:
        log_scoped_turns(os.path.join(request.repo_dir, os.path.dirname(report_rel)), outcome.turns)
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
    return outcome


# why: a full pass on the unchanged head was not cut short, so it is reviewed again as before; only COMPLETED
# why: verdicts are reused, so a FAILED or missing slot is dispatched again and the consensus stays fail-closed.
def _kept_from_partial_pass(
    request: ReviewRequest, size: int, announce: Callable[[str], None]
) -> dict[int, ReviewerResult]:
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
        announce(
            f"Reviewer {index} ({result.agent}) {result.verdict} kept from iteration {pass_number} "
            f"on unchanged head {request.head_sha}; not dispatched again."
        )
    return kept


def format_agent_cmd_for_display(cmd: Sequence[str]) -> str:
    print_cmd = []
    for arg in redact_command_args(cmd):
        if len(arg) > _AGENT_ARG_DISPLAY_LEN:
            print_cmd.append(arg[:_AGENT_ARG_DISPLAY_LEN] + "...")
        else:
            print_cmd.append(arg)
    return " ".join(print_cmd)


# why: the index becomes part of a scratch path, so anything but a non-negative int could steer it.
def _require_index(value: Any, name: str) -> int:
    if not (isinstance(value, int) and not isinstance(value, bool) and value >= 0):
        raise ValueError(f"{name} must be a non-negative integer, got {value!r}")
    return value


def _iteration_dir_rel(iteration: int) -> str:
    return f"{REVIEW_ROOT_REL}/iter-{_require_index(iteration, 'iteration')}"


def reviewer_report_rel(iteration: int, index: int) -> str:
    return f"{_iteration_dir_rel(iteration)}/reviewer-{_require_index(index, 'index')}/{REPORT_NAME}"


def _review_root(repo_dir: str) -> str:
    expected = os.path.join(os.path.realpath(repo_dir), REVIEW_ROOT_REL)
    root = os.path.realpath(os.path.join(repo_dir, REVIEW_ROOT_REL))
    if root != expected:
        raise ValueError(
            f"review scratch root {REVIEW_ROOT_REL}/ does not resolve to {REVIEW_ROOT_REL}/ under the repository"
            f" directory (a symlinked tmp or {REVIEW_ROOT_REL} is the likely cause)"
        )
    return root


def _contained_path(repo_dir: str, rel: str) -> str:
    root = _review_root(repo_dir)
    path = os.path.realpath(os.path.join(repo_dir, rel))
    if not path.startswith(root + os.sep):
        raise ValueError(f"review scratch path {rel!r} escapes {REVIEW_ROOT_REL}/")
    return path


def _clear_iteration(repo_dir: str, iteration_rel: str, remove: Callable[[str, str], None]) -> str | None:
    try:
        remove(repo_dir, iteration_rel)
    except (OSError, ValueError) as error:
        logger.error(
            "Could not clear %s before the ensemble (%s); no reviewer is dispatched.",
            iteration_rel,
            type(error).__name__,
        )
        return isolation_failure_reason(EARLIER_RUN_ISOLATION_PREFIX, error)
    return None


# why: only a scoped turn runs under the pytest guard; a full review, Stage 3 and the engine keep their environment.
# why: the overlay reaches the reviewer agent CLI and every child it starts (shells, git, uv, python, pytest and their
# why: subprocesses); the runner resolves credentials into os.environ first, since build_cmd does so only after the
# why: turn's environment is read.
def _write_turn_inputs(
    scratch: str, prompt: str, request: ReviewRequest
) -> tuple[str, str, Callable[[AgentRunner], dict[str, str] | None]]:
    prompt_file = os.path.join(scratch, "prompt.md")
    intent_file = os.path.join(scratch, REQUEST_NAME)
    with open(prompt_file, "w", encoding="utf-8") as handle:
        handle.write(prompt)
    payload: dict[str, Any] = {
        "head_sha": request.head_sha,
        "base_ref": request.base_ref,
        "iteration": request.iteration,
    }
    if request.scoped_inputs is not None:
        payload[SCOPED_INPUTS_KEY] = asdict(request.scoped_inputs)
        log_scoped_inputs(scratch, request.scoped_inputs)
    with open(intent_file, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    if request.scoped_inputs is None:
        return prompt_file, intent_file, lambda _runner: None
    record = fresh_guard_record(scratch)

    def turn_env(runner: AgentRunner) -> dict[str, str] | None:
        resolve = getattr(runner, "resolve_credentials", None)
        if callable(resolve):
            resolve()
        return scoped_turn_env(request.repo_dir, record, base=os.environ)

    return prompt_file, intent_file, turn_env


def _read_report(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return None


def _missing_report_reason(outcome: AuthoringOutcome) -> str:
    return missing_report_reason(outcome.last) if outcome.turns else "the reviewer wrote no report"


def _turn_failure(
    outcome: AuthoringOutcome, request: ReviewRequest, report_rel: str, *, report_missing: bool = False
) -> str | None:
    # why: a breach on any turn fails the reviewer even with a parseable report: a cut-short turn is no finished review.
    breach = outcome.breach
    if breach is not None:
        return f"review turn cut short: {breach.describe()}"
    # why: a scoped pass exists so the suite is not run again; a full-suite run voids its verdict, and the FAILED path
    # why: keeps the consensus fail-closed and is never reused by saved_pass.
    refusal = _scoped_refusal(outcome, request, report_rel)
    if refusal is not None:
        return refusal
    if report_missing:
        return _missing_report_reason(outcome)
    return None


# why: scoped-ness comes from the engine's request, so a reviewer that deletes or rewrites request.json is refused.
def _scoped_refusal(outcome: AuthoringOutcome, request: ReviewRequest, report_rel: str) -> str | None:
    if request.scoped_inputs is None:
        return None
    scratch = os.path.join(request.repo_dir, os.path.dirname(report_rel))
    if read_scoped_inputs(os.path.join(scratch, REQUEST_NAME)) != request.scoped_inputs:
        return REWRITTEN_REQUEST_REFUSAL
    refusal = full_suite_refusal(outcome.turns, read_guard_record(guard_record_path(scratch)))
    # why: a turn that wrote no report keeps its own failure, so its quota wait and transient retry still apply.
    if refusal is not None and refusal.startswith(UNMEASURED_REFUSAL):
        if not os.path.isfile(report_path := os.path.join(scratch, REPORT_NAME)):
            return None
        log_refused_verdict(scratch, _read_report(report_path) or "")
    return refusal


def _record(request: ReviewRequest, results: list[ReviewerResult], result: ReviewerResult) -> None:
    persist_reviewer_result(request.repo_dir, request.iteration, result.index, _pass_key(request), _saved_form(result))
    results.append(result)


# why: a scoped delta pass and a full pass on one head review different diffs, so a verdict is reused only when the
# why: base, diff and PR text it judged are the same.
def _pass_key(request: ReviewRequest) -> PassKey:
    digest = hashlib.sha256()
    for part in (request.base_ref, request.pr_title, request.pr_body, request.diff_text):
        digest.update(part.encode("utf-8", "surrogatepass"))
        digest.update(b"\0")
    return PassKey(request.head_sha, digest.hexdigest())


def _saved_form(result: ReviewerResult) -> dict[str, Any]:
    return {**serialize_reviewer_result(result), "report_text": result.report_text}


def _restored(index: int, saved: Mapping[str, Any]) -> ReviewerResult | None:
    try:
        result = deserialize_reviewer_result(saved)
    except (AttributeError, TypeError, ValueError):
        return None
    if result.status is not ReviewerStatus.COMPLETED or result.index != index:
        return None
    text = saved.get("report_text")
    return replace(result, report_text=text if isinstance(text, str) else None, elapsed_seconds=None)


def _has_reviewer_objection(results: Sequence[ReviewerResult]) -> bool:
    return not all(
        result.verdict is ReviewerVerdict.APPROVED and not result.counts.total and not result.findings
        for result in results
    )


# why: unanimity with no majority vote: a single nit blocks, and unknown mergeability or CI is never clean.
def decide_consensus(
    results: Sequence[ReviewerResult], configured_size: int, mergeable: bool | None, ci_green: bool | None
) -> ConsensusVerdict:
    if _ensemble_failed(results, configured_size):
        return ConsensusVerdict.FAILED
    if _has_reviewer_objection(results) or mergeable is not True or ci_green is False:
        return ConsensusVerdict.CHANGES_REQUESTED
    if ci_green is None:
        return ConsensusVerdict.PENDING_CI
    if ci_green is True:
        return ConsensusVerdict.APPROVED
    return ConsensusVerdict.CHANGES_REQUESTED


# why: past this check at least one reviewer completed, so APPROVED never comes from zero completed reviewers.
def _ensemble_failed(results: Sequence[ReviewerResult], configured_size: int) -> bool:
    if configured_size < 1 or not results or len(results) != configured_size:
        return True
    return any(result.status is not ReviewerStatus.COMPLETED for result in results)
