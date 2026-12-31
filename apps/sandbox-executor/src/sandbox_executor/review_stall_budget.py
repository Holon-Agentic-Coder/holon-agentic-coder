from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from sandbox_executor.budgets import ENV_TURN_STALL, has_explicit_stall_seconds, load_budgets
from sandbox_executor.launcher.role_model_env import env_with_role_model
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.review_ensemble_isolation import isolate_earlier_reviewers
from sandbox_executor.review_ensemble_support import _record
from sandbox_executor.review_ensemble_types import ReviewerResult, ReviewerStatus
from sandbox_executor.review_request import ReviewRequest, count_diff_paths
from sandbox_executor.reviewer_result_store import reviewer_result_path
from sandbox_executor.turns import AuthoringOutcome

logger = logging.getLogger(__name__)

PARTIAL_OUTPUT_MAX_BYTES = 64 * 1024
_AGENT_OUTPUT_SEPARATOR = "\n\n--- agent output (tail) ---\n"


def resolve_pass_budgets(
    request: ReviewRequest,
    model: str,
    seams: Mapping[str, Any],
    announce: Callable[[str], None],
) -> tuple[dict[str, Any], int]:
    diff_paths = count_diff_paths(request.diff_text)
    updated = dict(seams)
    caller_budgets = updated.get("budgets")
    if caller_budgets is None:
        effective_model = None if model.strip().casefold() == "inherit" else model
        env = env_with_role_model(os.environ, effective_model)
        budgets = load_budgets(env, diff_paths=diff_paths)
        updated["budgets"] = budgets
        explicit = has_explicit_stall_seconds(env)
    else:
        budgets = caller_budgets
        explicit = False
    source = f"set by {ENV_TURN_STALL}" if explicit else f"default (not set by {ENV_TURN_STALL})"
    announce(
        f"Review pass {request.iteration} stall budget: {budgets.turn.stall_seconds:g}s "
        f"for {diff_paths} changed paths ({source})"
    )
    return updated, diff_paths


def _utf8_tail(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[-max_bytes:].decode("utf-8", errors="ignore")


def _read_partial_report(report_path: str) -> str:
    try:
        with open(report_path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def _collect_agent_output(outcome: AuthoringOutcome) -> str:
    chunks: list[str] = []
    for turn in outcome.turns:
        if turn.stdout:
            chunks.append(turn.stdout)
        if turn.stderr:
            chunks.append(turn.stderr)
    return "\n".join(chunks)


def partial_output_for_breach(outcome: AuthoringOutcome, report_path: str) -> str | None:
    report = redact_agent_secrets(_read_partial_report(report_path))
    agent_output = redact_agent_secrets(_collect_agent_output(outcome))
    has_report = bool(report.strip())
    has_output = bool(agent_output.strip())
    if not has_report and not has_output:
        return None
    if not has_report:
        return _utf8_tail(agent_output, PARTIAL_OUTPUT_MAX_BYTES)
    if not has_output:
        return _utf8_tail(report, PARTIAL_OUTPUT_MAX_BYTES)
    report_bytes = len(report.encode("utf-8"))
    if report_bytes >= PARTIAL_OUTPUT_MAX_BYTES:
        return _utf8_tail(report, PARTIAL_OUTPUT_MAX_BYTES)
    sep_bytes = len(_AGENT_OUTPUT_SEPARATOR.encode("utf-8"))
    remaining = PARTIAL_OUTPUT_MAX_BYTES - report_bytes - sep_bytes
    if remaining <= 0:
        return report
    return f"{report}{_AGENT_OUTPUT_SEPARATOR}{_utf8_tail(agent_output, remaining)}"


def attach_partial_output(
    failed: ReviewerResult, outcome: AuthoringOutcome, report_path: str
) -> ReviewerResult:
    if outcome.breach is None:
        return failed
    partial = partial_output_for_breach(outcome, report_path)
    return replace(failed, report_text=partial) if partial else failed


def record_with_paths(
    request: ReviewRequest,
    results: list[ReviewerResult],
    result: ReviewerResult,
    diff_paths: int,
    announce: Callable[[str], None],
) -> None:
    tagged = replace(result, diff_paths=diff_paths) if result.diff_paths is None else result
    _record(request, results, tagged)
    announce_saved_partial(request.repo_dir, request.iteration, tagged, announce)


def announce_saved_partial(
    repo_dir: str, iteration: int, result: ReviewerResult, announce: Callable[[str], None]
) -> None:
    if result.status is not ReviewerStatus.FAILED or not result.report_text:
        return
    saved_path = reviewer_result_path(repo_dir, iteration, result.index)
    if saved_path is not None:
        announce(f"Reviewer {result.index} ({result.agent}) partial output saved to {saved_path}")


# why: a leftover that cannot be removed is logged and left in place; the results already stand.
def remove_leftovers(
    repo_dir: str,
    results: Sequence[ReviewerResult],
    iteration_rel: str,
    remove_scratch: Callable[[str, str], None],
) -> None:
    try:
        remove_scratch(repo_dir, iteration_rel)
    except (OSError, ValueError) as error:
        logger.warning(
            "Could not remove %s after the ensemble (%s); earlier reports may remain.",
            iteration_rel,
            type(error).__name__,
        )
    isolate_earlier_reviewers(repo_dir, results, remove_scratch, consequence="it may remain", level=logging.WARNING)
