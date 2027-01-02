from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.host_remote import fetch_base, remote_error
from sandbox_executor.flow.review import ledger_commit
from sandbox_executor.flow.review.carried_findings import deserialize_carried, merge_findings
from sandbox_executor.review_report import FindingDisposition, FindingRow, serialize_finding_disposition


def _commits_on_origin(context: FlowContext, commits: Iterable[str]) -> frozenset[str] | None:
    asked = frozenset(commits)
    if not asked:
        return None
    branch, repo_dir = ledger_commit._ledger_branch(context), context.target_worktree
    if branch is None or not Path(repo_dir, ".git").exists():
        return None
    try:
        error = remote_error(fetch_base, repo_dir, branch)
    except TimeoutError as exc:
        error = str(exc) or "the read timed out"
    if error:
        ledger_commit._warn(context, f"origin was not read, so no fix counts as landed for now: {error}")
        return frozenset()
    published = f"refs/remotes/origin/{branch}"
    return frozenset(sha for sha in asked if ledger_commit._is_ancestor(repo_dir, sha, published))


def _answers_missing_on_origin(context: FlowContext, answers: Sequence[FindingDisposition]) -> list[FindingDisposition]:
    fixed = [d for d in answers if d.disposition == "applied" and d.commit_sha]
    landed = _commits_on_origin(context, [str(d.commit_sha) for d in fixed])
    return [] if landed is None else [d for d in fixed if d.commit_sha not in landed]


def landed_answers(context: FlowContext, state: Any) -> tuple[FindingDisposition, ...]:
    answers = (*state.all_dispositions, *state.pending_dispositions)
    missing = _answers_missing_on_origin(context, answers)
    if missing:
        rows, _action_ids = deserialize_carried([serialize_finding_disposition(d) for d in missing])
        state.carried_rows = merge_findings(rows, state.carried_rows)
    return tuple(d for d in answers if d not in missing)


def publish_and_list_missing(context: FlowContext, answers: Sequence[FindingDisposition]) -> list[dict[str, Any]]:
    if ledger_commit._approved_unpushed_heads(context):
        ledger_commit._push_deferred_ledger_commits(context)
    missing = [serialize_finding_disposition(d) for d in _answers_missing_on_origin(context, answers)]
    if missing:
        context.log(f"[Review Loop] {len(missing)} finding(s) stay open: the commit of the fix is not on origin.")
    return missing


def carried_without_published(context: FlowContext) -> tuple[list[FindingRow], dict[str, str]]:
    saved = list(context.carried_review_findings or [])
    commits = [str(entry.get("commit_sha") or "") if isinstance(entry, dict) else "" for entry in saved]
    landed = _commits_on_origin(context, filter(None, commits)) or frozenset()
    return deserialize_carried([entry for entry, sha in zip(saved, commits, strict=True) if sha not in landed])
