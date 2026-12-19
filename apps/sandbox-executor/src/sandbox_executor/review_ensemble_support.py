from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from sandbox_executor.redaction import redact_command_args
from sandbox_executor.review_ensemble_serialization import deserialize_reviewer_result, serialize_reviewer_result
from sandbox_executor.review_ensemble_types import ConsensusVerdict, ReviewerResult, ReviewerStatus, ReviewerVerdict
from sandbox_executor.review_failure import missing_report_reason
from sandbox_executor.review_request import ReviewRequest
from sandbox_executor.reviewer_result_store import PassKey, persist_reviewer_result
from sandbox_executor.turns import AuthoringOutcome

REVIEW_ROOT_REL = "tmp/review"
REPORT_NAME = "report.md"
_AGENT_ARG_DISPLAY_LEN = 100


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


def _write_turn_inputs(scratch: str, prompt: str, request: ReviewRequest) -> tuple[str, str]:
    prompt_file = os.path.join(scratch, "prompt.md")
    intent_file = os.path.join(scratch, "request.json")
    with open(prompt_file, "w", encoding="utf-8") as handle:
        handle.write(prompt)
    with open(intent_file, "w", encoding="utf-8") as handle:
        json.dump({"head_sha": request.head_sha, "base_ref": request.base_ref, "iteration": request.iteration}, handle)
    return prompt_file, intent_file


def _read_report(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return None


def _missing_report_reason(outcome: AuthoringOutcome) -> str:
    return missing_report_reason(outcome.last) if outcome.turns else "the reviewer wrote no report"


def _turn_failure(outcome: AuthoringOutcome, *, report_missing: bool = False) -> str | None:
    # why: a breach on any turn fails the reviewer even with a parseable report: a cut-short turn is no finished review.
    breach = outcome.breach
    if breach is not None:
        return f"review turn cut short: {breach.describe()}"
    if report_missing:
        return _missing_report_reason(outcome)
    return None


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


# why: unanimity with no majority vote: a single nit blocks, and unknown mergeability or CI is never clean.
def decide_consensus(
    results: Sequence[ReviewerResult], configured_size: int, mergeable: bool | None, ci_green: bool | None
) -> ConsensusVerdict:
    if _ensemble_failed(results, configured_size):
        return ConsensusVerdict.FAILED
    if _any_reviewer_objects(results) or mergeable is not True or ci_green is False:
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


def _any_reviewer_objects(results: Sequence[ReviewerResult]) -> bool:
    return any(
        result.verdict is not ReviewerVerdict.APPROVED or result.counts.total or result.findings for result in results
    )
