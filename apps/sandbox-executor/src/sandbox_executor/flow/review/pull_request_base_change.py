from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sandbox_executor.acceptance_contract import ACCEPTANCE_RECORD_KEY
from sandbox_executor.flow.context import FlowContext, FlowStage
from sandbox_executor.flow.issue_criteria import resolve_issue_number
from sandbox_executor.flow.review.delta_review_forwarding import discard_forwarded_decision
from sandbox_executor.quota_park import read_quota_stop
from sandbox_executor.review_target import ReviewTarget

_BASE_HANDOVER_REL = os.path.join(".holon", "review", "pr_base.json")
_HALT_KIND_ATTR = "acceptance_halt_kind"
_ACCEPTANCE_FAILURE_KEY = "acceptance_failure"
_WITHDRAWN_CONSENSUS_KEYS = (
    "approval_fingerprint",
    "target_commit",
    "base_branch",
    "gates",
    ACCEPTANCE_RECORD_KEY,
    _ACCEPTANCE_FAILURE_KEY,
    "reviewers",
)
_WITHDRAWN_REVIEW_STATE_KEYS = ("gates", "approved_reviewers", "delta")


@dataclass(frozen=True)
class _ResumeCallbacks:
    run_standalone: Callable[[], dict[str, Any] | None]
    pr_number_of: Callable[[FlowContext, int | None], str]
    with_base: Callable[..., Any]


def _review_consensus(context: FlowContext) -> dict[str, Any]:
    review = context.stage_results.get(FlowStage.REVIEW.value)
    payload = review.payload if review is not None and isinstance(review.payload, dict) else {}
    consensus = payload.get("consensus")
    return consensus if isinstance(consensus, dict) else {}


def _halt_kind_of(failure: str | None, outcome_halt_kind: str | None = None) -> str:
    if isinstance(outcome_halt_kind, str) and outcome_halt_kind:
        return outcome_halt_kind
    return "resourcing" if read_quota_stop(failure) is not None else "code_defect"


def _record_halt_kind(state: Any, halt_kind: str | None) -> None:
    if state is not None:
        setattr(state, _HALT_KIND_ATTR, halt_kind)


def _recorded_halt_kind(state: Any) -> str | None:
    kind = getattr(state, _HALT_KIND_ATTR, None)
    return kind if isinstance(kind, str) and kind else None


def _base_changed(context: FlowContext, target_branch: str, pr_base: str | None) -> bool:
    if not pr_base:
        return False
    return pr_base != str(_review_consensus(context).get("base_branch") or target_branch)


def _withdraw_old_diff_state(context: FlowContext) -> None:
    consensus = _review_consensus(context)
    if consensus:
        consensus["approved"] = False
        consensus["status"] = "base_changed"
        for key in _WITHDRAWN_CONSENSUS_KEYS:
            consensus.pop(key, None)
    if isinstance(context.review_state, dict):
        for key in _WITHDRAWN_REVIEW_STATE_KEYS:
            context.review_state.pop(key, None)
    context.review_scope_paths = []
    discard_forwarded_decision(context)


def _withdraw_if_base_changed(context: FlowContext, target_branch: str, pr_base: str | None) -> bool:
    if not _base_changed(context, target_branch, pr_base):
        return False
    _withdraw_old_diff_state(context)
    return True


def _write_review_base(repo_dir: str, head_branch: str, base_branch: str) -> None:
    path = os.path.join(repo_dir, _BASE_HANDOVER_REL)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # why: a fresh temp file renamed over the target never follows a link planted in the shared worktree.
        fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".pr_base.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"head_branch": head_branch, "base_branch": base_branch}, handle)
            os.replace(tmp_path, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.remove(tmp_path)
            raise
    except OSError:
        return


def _discard_review_base(repo_dir: str) -> None:
    with contextlib.suppress(OSError):
        os.remove(os.path.join(repo_dir, _BASE_HANDOVER_REL))


def _read_review_base(repo_dir: str, head_branch: str) -> str | None:
    if not head_branch:
        return None
    try:
        with open(os.path.join(repo_dir, _BASE_HANDOVER_REL), encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    recorded_head = payload.get("head_branch")
    base_branch = payload.get("base_branch")
    if not isinstance(recorded_head, str) or not isinstance(base_branch, str):
        return None
    if recorded_head != head_branch or not base_branch.strip():
        return None
    return base_branch.strip()


def _apply_container_review_base(rt: Any, state: Any) -> None:
    if state is None or state.resolved_target is None:
        return
    head_branch = state.resolved_target.head_branch or rt.review_target
    base_branch = _read_review_base(rt.repo_dir, head_branch)
    if base_branch:
        state.resolved_target = dataclasses.replace(state.resolved_target, base_branch=base_branch)


def _host_pr_number(rt: Any, state: Any, pr_number_of: Callable[[FlowContext, int | None], str]) -> str:
    target = state.resolved_target
    direct = (target.pr_number if target is not None else None) or state.pr_res.get("pr_number")
    if direct:
        return str(direct)
    if _review_consensus(rt.context).get("status") == "base_changed" or os.path.exists(
        os.path.join(rt.repo_dir, _BASE_HANDOVER_REL)
    ):
        return pr_number_of(rt.context, target.pr_number if target is not None else None)
    return ""


def _prepare_host_review_base(rt: Any, state: Any, callbacks: _ResumeCallbacks) -> None:
    if (
        state is None
        or rt.effective_dry_run
        or state.resolved_target is None
        or resolve_issue_number(rt.context) is None
    ):
        return
    pr_number = _host_pr_number(rt, state, callbacks.pr_number_of)
    if not pr_number or not rt.github.available:
        _discard_review_base(rt.repo_dir)
        return
    based = callbacks.with_base(state.resolved_target, rt.github, pr_number, rt.repo_dir, rt.target_branch)
    if not isinstance(based, ReviewTarget):
        _discard_review_base(rt.repo_dir)
        return
    state.resolved_target = based
    if based.base_branch and based.base_branch != rt.target_branch:
        head_branch = based.head_branch or rt.review_target
        _write_review_base(rt.repo_dir, head_branch, based.base_branch)
    else:
        _discard_review_base(rt.repo_dir)


def _resume_for_runtime(rt: Any, state: Any, in_container: bool, callbacks: _ResumeCallbacks) -> dict[str, Any] | None:
    if in_container:
        _apply_container_review_base(rt, state)
        return None
    had_record = ACCEPTANCE_RECORD_KEY in _review_consensus(rt.context)
    result = callbacks.run_standalone()
    if result is not None:
        return result
    if state is not None and had_record and ACCEPTANCE_RECORD_KEY not in _review_consensus(rt.context):
        state.acceptance_record = None
        state.acceptance_unmet = ()
    _prepare_host_review_base(rt, state, callbacks)
    return None
