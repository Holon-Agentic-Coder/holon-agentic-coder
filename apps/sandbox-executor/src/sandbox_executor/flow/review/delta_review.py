from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.delta_review_git import DeltaRepo
from sandbox_executor.flow.review.delta_review_limits import (
    SCOPED_REVIEW_CONTEXT_BYTES,
    SCOPED_REVIEW_MAX_LINES,
)
from sandbox_executor.flow.review.delta_review_mode import FULL, SCOPED, ReviewMode, decision_from_dict
from sandbox_executor.flow.review.selective_rereview import (
    SelectiveDeltaScope,
    SelectiveRereviewPlan,
    decide_selective_rereview,
    dissenting_finding_paths,
    is_carriable_approval,
)
from sandbox_executor.git import run_git
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.review_accounting import count_accounting, review_generation
from sandbox_executor.review_ensemble import (
    ReviewerResult,
    ReviewerStatus,
    deserialize_reviewer_result,
    serialize_reviewer_result,
)

SCOPED_CHAIN_LIMIT = 3
ADDRESSED_LIMIT = 50
SUMMARY_CHARS = 300
_HEAD_NOT_MOVED = "head not moved"
_NO_REVIEWABLE_CHANGE = "no reviewable change"
_GIT_TIMEOUT_SECONDS = 60
_RECHECK_REASON = "unchanged diff; recheck"
_ADJUDICATION_SUFFIX = "; adjudication turn"
_RECHECK_NOTE = "Adjudicated without a code change; this recheck diffs from the merge base with the target branch:"
_PRIOR_REVIEWERS = "prior_reviewers"
_SELECTIVE_PLAN = "selective"
_FORWARDED_PLAN = "selective_forwarded"


def delta_state_of(context: FlowContext) -> dict[str, Any]:
    state = context.review_state.get("delta")
    if not isinstance(state, dict):
        state = context.review_state["delta"] = {}
    return state


def _text(state: Mapping[str, Any], key: str) -> str:
    value = state.get(key)
    return value if isinstance(value, str) else ""


def _addressed_row(row: Any) -> dict[str, Any] | None:
    get = row.get if isinstance(row, Mapping) else lambda key: getattr(row, key, None)
    line = get("line")
    fields = {key: str(get(key) or "") for key in ("id", "severity", "path")}
    summary = redact_agent_secrets(str(get("summary") or ""))[:SUMMARY_CHARS]
    return {**fields, "line": line if isinstance(line, int) else None, "summary": summary} if fields["id"] else None


def _addressed_rows(rows: Iterable[Any]) -> list[dict[str, Any]]:
    cleaned = (_addressed_row(row) for row in rows)
    return [row for row in cleaned if row is not None][:ADDRESSED_LIMIT]


def record_addressed_findings(context: FlowContext, rows: Sequence[Any]) -> None:
    delta_state_of(context)["addressed"] = _addressed_rows(rows)


def addressed_findings(context: FlowContext) -> list[dict[str, Any]]:
    current = delta_state_of(context).get("current")
    rows = current.get("addressed") if isinstance(current, Mapping) else None
    cleaned = _addressed_rows(rows if isinstance(rows, list) else [])
    recheck = isinstance(current, Mapping) and _text(current, "reason").startswith(_RECHECK_REASON)
    return [{**row, "summary": f"{_RECHECK_NOTE} {row['summary']}"} for row in cleaned] if recheck else cleaned


def current_decision(context: FlowContext) -> ReviewMode:
    current = delta_state_of(context).get("current")
    return decision_from_dict(current) if isinstance(current, Mapping) else ReviewMode(FULL, "no decision")


def set_current(context: FlowContext, decision: ReviewMode) -> None:
    state = delta_state_of(context)
    addressed = _addressed_rows(state.get("addressed") or []) if decision.scoped else []
    state["current"] = {**decision.to_dict(), "addressed": addressed}


def set_forwarded(context: FlowContext, decision: ReviewMode) -> None:
    delta_state_of(context)["forwarded"] = decision.to_dict()


def set_pass_reviewers(context: FlowContext, reviewers: Sequence[ReviewerResult]) -> None:
    delta_state_of(context)[_PRIOR_REVIEWERS] = [serialize_reviewer_result(reviewer) for reviewer in reviewers]


def prior_pass_reviewers(context: FlowContext) -> list[ReviewerResult]:
    raw = delta_state_of(context).get(_PRIOR_REVIEWERS)
    if not isinstance(raw, list):
        return []
    restored: list[ReviewerResult] = []
    for item in raw:
        try:
            restored.append(deserialize_reviewer_result(item))
        except (AttributeError, KeyError, TypeError, ValueError):
            return []
    return restored


def store_selective_plan(context: FlowContext, plan: SelectiveRereviewPlan, *, forwarded: bool = False) -> None:
    state = delta_state_of(context)
    state[_SELECTIVE_PLAN] = serialize_plan(plan) if plan.selective else None
    state[_FORWARDED_PLAN] = forwarded and plan.selective


def take_selective_plan(context: FlowContext) -> SelectiveRereviewPlan | None:
    state = delta_state_of(context)
    state.pop(_FORWARDED_PLAN, None)
    return deserialize_plan(state.pop(_SELECTIVE_PLAN, None))


def selective_rereview_plan(context: FlowContext, iteration: int) -> SelectiveRereviewPlan:
    decision = current_decision(context)
    prior = prior_pass_reviewers(context)
    scope = SelectiveDeltaScope(decision.delta_lines, decision.paths, dissenting_finding_paths(prior))
    plan = decide_selective_rereview(iteration, prior, scope)
    store_selective_plan(context, plan)
    return plan


def serialize_plan(plan: SelectiveRereviewPlan) -> dict[str, Any]:
    return {
        "selective": plan.selective,
        "kept_reviewers": [serialize_reviewer_result(reviewer) for reviewer in plan.kept_reviewers],
        "rerun_indices": list(plan.rerun_indices),
        "reason": plan.reason,
    }


def deserialize_plan(data: Any) -> SelectiveRereviewPlan | None:
    if not isinstance(data, dict) or data.get("selective") is not True:
        return None
    try:
        kept = tuple(deserialize_reviewer_result(item) for item in data.get("kept_reviewers") or [])
        rerun_indices = tuple(int(index) for index in data.get("rerun_indices") or ())
        reason = str(data.get("reason") or "")
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    slots = {reviewer.index for reviewer in kept}
    if not kept or len(slots) != len(kept) or not all(is_carriable_approval(reviewer) for reviewer in kept):
        return None
    return SelectiveRereviewPlan(True, kept, rerun_indices, reason)


def _precheck(state: Mapping[str, Any], head: str, limit: int) -> str | None:
    last = _text(state, "last_reviewed_head")
    chain = state.get("scoped_chain")
    if limit == 0:
        return "disabled"
    if not last or not _text(state, "anchor_head"):
        return "last reviewed head unknown"
    if last == head:
        return _HEAD_NOT_MOVED
    if state.get("last_critical") is not False:
        return "critical finding on last pass"
    if not isinstance(chain, int) or chain >= SCOPED_CHAIN_LIMIT:
        return "scoped chain limit"
    return None


def _decide_from_git(repo_dir: str, base: str, head: str, scope_paths: Sequence[str], limit: int) -> ReviewMode:
    git = DeltaRepo(repo_dir)
    if not git.is_ancestor(base, head):
        return ReviewMode(FULL, "history rewritten", head)
    if git.has_merge_commits(base, head):
        if not scope_paths:
            return ReviewMode(FULL, "target merge in delta", head)
        candidates = sorted({*git.own_commit_paths(base, head), *scope_paths})
        paths = git.changed_paths(base, head, candidates)
    else:
        paths = git.changed_paths(base, head)
    if not paths:
        return ReviewMode(FULL, _NO_REVIEWABLE_CHANGE, head)
    lines = git.changed_line_count(base, head, paths)
    if lines is None or lines > limit:
        return ReviewMode(FULL, f"delta {'binary' if lines is None else lines} lines over limit {limit}", head)
    return ReviewMode(SCOPED, f"delta {lines} lines", head, base, tuple(paths), lines)


def _finding_paths(state: Mapping[str, Any]) -> list[str]:
    addressed = state.get("addressed")
    rows = _addressed_rows(addressed if isinstance(addressed, list) else [])
    if not rows or any(not row["path"] for row in rows):
        return []
    return sorted({row["path"] for row in rows})


def _pull_request_base(repo_dir: str, target_branch: str, head: str) -> str:
    for ref in (f"refs/remotes/origin/{target_branch}", f"refs/heads/{target_branch}"):
        proc = run_git(["merge-base", ref, head], cwd=repo_dir, check=False, timeout=_GIT_TIMEOUT_SECONDS)
        base = (proc.stdout or "").strip()
        if proc.returncode == 0 and base:
            return base
    raise RuntimeError(f"no merge base with target branch {target_branch}")


def _recheck_refused(state: Mapping[str, Any], limit: int, adjudication_turn: bool) -> bool:
    chain = state.get("scoped_chain")
    if state.get("last_critical") is not False:
        return True
    if adjudication_turn:
        return limit <= 0
    return not isinstance(chain, int) or chain >= SCOPED_CHAIN_LIMIT


def _finding_recheck(
    context: FlowContext, repo_dir: str, head: str, limit: int, *, adjudication_turn: bool = False
) -> ReviewMode | None:
    state = delta_state_of(context)
    finding_paths = _finding_paths(state)
    if not finding_paths or _recheck_refused(state, limit, adjudication_turn):
        return None
    base = _pull_request_base(repo_dir, str(context.intent_data.get("target_branch") or "main"), head)
    git = DeltaRepo(repo_dir)
    paths = git.changed_paths(base, head, finding_paths)
    lines = git.changed_line_count(base, head, paths) if paths else None
    if lines is None or lines > limit:
        return None
    suffix = _ADJUDICATION_SUFFIX if adjudication_turn else ""
    reason = f"{_RECHECK_REASON} {len(paths)} finding file(s), {lines} lines{suffix}"
    return ReviewMode(SCOPED, reason, head, base, tuple(paths), lines)


def _recheck_unchanged(
    context: FlowContext, repo_dir: str, decision: ReviewMode, limit: int, *, adjudication_turn: bool = False
) -> ReviewMode:
    if not adjudication_turn and decision.reason not in (_HEAD_NOT_MOVED, _NO_REVIEWABLE_CHANGE):
        return decision
    # why: a failed recheck keeps today's full decision, so a scoped approval never rests on an unread base.
    try:
        recheck = _finding_recheck(context, repo_dir, decision.head, limit, adjudication_turn=adjudication_turn)
        return recheck or decision
    except (RuntimeError, OSError, TimeoutError, ValueError):
        return decision


def decide_review_mode(
    context: FlowContext,
    repo_dir: str,
    head: str,
    *,
    env: Mapping[str, str] | None = None,
    adjudication_turn: bool = False,
) -> ReviewMode:
    state = delta_state_of(context)
    forwarded = state.pop("forwarded", None)
    if forwarded is not None:
        decision = decision_from_dict(forwarded)
        return decision if decision.head == head else ReviewMode(FULL, "forwarded head mismatch", head)
    limit = SCOPED_REVIEW_MAX_LINES.read(env)
    reason = _precheck(state, head, limit)
    # why: any failed delta check decides full, so a scoped approval never covers code no completed pass reviewed.
    try:
        decision = (
            ReviewMode(FULL, reason, head)
            if reason
            else _decide_from_git(repo_dir, _text(state, "last_reviewed_head"), head, context.review_scope_paths, limit)
        )
    except (RuntimeError, OSError, TimeoutError, ValueError):
        return ReviewMode(FULL, "delta check failed", head)
    decision = _recheck_unchanged(context, repo_dir, decision, limit, adjudication_turn=adjudication_turn)
    if reason and not decision.scoped:
        return decision
    return replace(decision, context_bytes=SCOPED_REVIEW_CONTEXT_BYTES.read(env))


def begin_review_pass(context: FlowContext, repo_dir: str, head: str, iteration: int) -> ReviewMode:
    state = delta_state_of(context)
    forwarded = state.get("forwarded")
    decision = decide_review_mode(context, repo_dir, head)
    set_current(context, decision)
    # why: a forwarded plan belongs to this pass only while decide_review_mode honoured the forwarded decision.
    # why: a refusal (e.g. a moved head) makes the carried approvals stale, so the plan goes too; others are leftovers.
    forwarded_head = decision_from_dict(forwarded).head if isinstance(forwarded, Mapping) else ""
    if not (state.pop(_FORWARDED_PLAN, False) and forwarded_head == head):
        state.pop(_SELECTIVE_PLAN, None)
    count_accounting(
        context,
        "scoped_reviews" if decision.scoped else "full_reviews",
        event=f"review:{review_generation(context)}:{head}:{iteration}",
    )
    context.log(f"[Review Loop] Review mode at iteration {iteration}: {decision.mode} ({decision.reason}).")
    return decision


def end_review_pass(context: FlowContext, head: str, reviewers: Sequence[ReviewerResult], ensemble_size: int) -> None:
    state = delta_state_of(context)
    completed = len(reviewers) >= max(1, ensemble_size)
    if not completed or any(r.status is not ReviewerStatus.COMPLETED for r in reviewers):
        state["last_reviewed_head"] = ""
        return
    set_pass_reviewers(context, reviewers)
    if current_decision(context).scoped:
        chain = state.get("scoped_chain")
        state["scoped_chain"] = (chain if isinstance(chain, int) else SCOPED_CHAIN_LIMIT) + 1
    else:
        state["anchor_head"], state["scoped_chain"] = head, 0
    state["last_critical"] = any(r.counts.critical > 0 for r in reviewers)
    state["last_reviewed_head"], state["addressed"] = head, []


def adopt_reviewed_head(context: FlowContext, head: str) -> None:
    # why: called only while the diff approval holds on head, so a later fix delta is the resolver's change alone.
    state = delta_state_of(context)
    state["last_reviewed_head"], state["anchor_head"], state["scoped_chain"] = head, head, 0
