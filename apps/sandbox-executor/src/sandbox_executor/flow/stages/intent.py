from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sandbox_executor import flow_authorisation
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult
from sandbox_executor.flow.dispatch import _dispatch_role, _stage_failure
from sandbox_executor.flow.git_refs import (
    GIT_REMOTE_TIMEOUT_SECONDS,
    LOCAL_HEAD_REF_PREFIX,
    ORIGIN_REF_PREFIX,
    ORIGIN_REMOTE,
    _branch_prefix_refspec,
    _fetch_refspecs_error,
    _origin_has_branch,
    _track_local_branch,
)
from sandbox_executor.flow.github.issues import (
    GitHubIssues,
    load_open_issue,
    release_work_item,
    work_item_validation_error,
)
from sandbox_executor.flow.host_remote import fetch_base, push_commit, remote_error
from sandbox_executor.flow.intent_questions import validate_intent_questions
from sandbox_executor.flow.recut_guard import (
    has_parent_intent,
    newest_intent_row,
    origin_intent_refs,
    recut_refusal,
    unfinished_intent_ids,
    unsuperseded_intent_rows,
)
from sandbox_executor.flow.review.proxy_env import review_proxy_env
from sandbox_executor.flow.stages.flow_start_record import (
    _failure_marked_record_missing,
    _failure_noting_a_missing_record,
    _flow_start_record_error,
    _record_noted_missing,
)
from sandbox_executor.flow.stages.stage_support import consult_knowledge, intent_payload_file, stage_success
from sandbox_executor.flow.target_sync_hooks import at_stage_boundary
from sandbox_executor.flow.target_sync_result import SyncBoundary
from sandbox_executor.flow_guard import SKIP_PUSH_DISPATCH_ERROR
from sandbox_executor.git import run_git
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.naming import MissingTickerError
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.ref_names import RefTooLongError, SlugTooLongError, resolve_root_intent_branch, root_intent_slug

logger = logging.getLogger(__name__)

_INTENT_LEDGER = "intents.jsonl"
_EARLIER_INTENT_READ_FAILURES = (RuntimeError, TimeoutError, OSError, ValueError)


def _reused_intent_conflict(repo_dir: str, intent_branch: str, branch: str, intent_data: dict[str, Any]) -> str | None:
    rows = [
        r
        for r in read_merged_rows_at_ref(repo_dir, f"origin/{intent_branch}", "intents.jsonl")
        if r.get("branch") == branch
    ]
    if not rows:
        return (
            f"Intent stage failed: '{intent_branch}' already exists on origin but records no intent row for "
            f"'{branch}'; refusing to reuse it. Delete that branch or give this intent a different branch."
        )
    # why: a re-plan that changes a child at the same position and slug must never inherit the earlier intent
    recorded = rows[-1]
    if recorded.get("goal") == intent_data.get("goal") and recorded.get("description") == intent_data.get(
        "description"
    ):
        return None
    return (
        f"Intent stage failed: '{intent_branch}' already exists on origin for a different intent (its recorded goal or "
        "description differs from this one); refusing to reuse it. Delete that branch or give this intent a different "
        "branch."
    )


class _EarlierIntentReadError(RuntimeError):
    pass


def _origin_branch_names(repo_dir: str) -> list[str]:
    listing = run_git(
        ["ls-remote", "--heads", ORIGIN_REMOTE], cwd=repo_dir, check=False, timeout=GIT_REMOTE_TIMEOUT_SECONDS
    )
    if listing.returncode != 0:
        stderr = listing.stderr.strip() if isinstance(listing.stderr, str) else ""
        cause = stderr or f"git ls-remote exited with code {listing.returncode}"
        raise _EarlierIntentReadError(f"the origin branches could not be listed: {cause}")
    refs = (line.partition("\t")[2].strip() for line in listing.stdout.splitlines())
    return [ref.removeprefix(LOCAL_HEAD_REF_PREFIX) for ref in refs if ref.startswith(LOCAL_HEAD_REF_PREFIX)]


def _unfinished_intent_rows(context: FlowContext, intent_id: str, target_branch: str) -> dict[str, dict[str, Any]]:
    repo_dir = context.target_worktree
    refs = origin_intent_refs(_origin_branch_names(repo_dir))
    if not _origin_has_branch(repo_dir, target_branch):
        raise _EarlierIntentReadError(f"the target branch ref 'origin/{target_branch}' does not resolve to a commit")
    target_rows = read_merged_rows_at_ref(repo_dir, f"{ORIGIN_REF_PREFIX}{target_branch}", _INTENT_LEDGER)
    branches = {candidate: f"{candidate}/_" for candidate in unfinished_intent_ids(refs, intent_id, target_rows)}
    if not branches:
        return {}
    refspecs = [f"+{LOCAL_HEAD_REF_PREFIX}{branch}:{ORIGIN_REF_PREFIX}{branch}" for branch in branches.values()]
    if (fetch_error := _fetch_refspecs_error(repo_dir, refspecs)) is not None:
        raise _EarlierIntentReadError(f"the unfinished intent branches could not be fetched: {fetch_error}")
    earlier_rows: dict[str, dict[str, Any]] = {}
    for candidate, branch in branches.items():
        if not _origin_has_branch(repo_dir, branch):
            raise _EarlierIntentReadError(f"the fetched ref 'origin/{branch}' does not resolve to a commit")
        recorded = read_merged_rows_at_ref(repo_dir, f"{ORIGIN_REF_PREFIX}{branch}", _INTENT_LEDGER)
        if (row := newest_intent_row(recorded, candidate)) is None:
            context.log(f"Re-cut guard skipped '{branch}': its ledger records no intent row for '{candidate}'.")
        else:
            earlier_rows[candidate] = row
    return unsuperseded_intent_rows(earlier_rows, target_rows)


def _recut_guard_refusal(context: FlowContext, intent_data: dict[str, Any], target_branch: str) -> str | None:
    if intent_data.get("work_item") is None or has_parent_intent(intent_data):
        return None
    try:
        earlier_rows = _unfinished_intent_rows(context, str(intent_data.get("branch") or ""), target_branch)
    except _EARLIER_INTENT_READ_FAILURES as exc:
        cause = redact_agent_secrets(str(exc)) or type(exc).__name__
        return (
            f"the earlier intents of work item #{intent_data['work_item']} could not be read, so an unfinished "
            f"earlier intent cannot be ruled out: {cause}"
        )
    return recut_refusal(intent_data, earlier_rows, maintainer_authorised=flow_authorisation.maintainer_authorised())


@dataclass
class IntentStage:
    context: FlowContext
    start_time: str
    intent_data: dict[str, Any]
    branch: str = ""
    slug: str = ""
    target_branch: str = "main"
    dispatched: bool = False

    @property
    def intent_branch(self) -> str:
        return f"{self.branch}/_"

    def validation_error(self) -> str | None:
        if not self.intent_data.get("goal") and not self.intent_data.get("description"):
            return "Validation failed: Intent must have at least 'goal' or 'description'."
        if (work_item_error := work_item_validation_error(self.intent_data.get("work_item"))) is not None:
            return f"Validation failed: {work_item_error}"
        valid_questions, unresolved = validate_intent_questions(
            self.intent_data,
            worktree=self.context.repo_dir or None,
        )
        if valid_questions:
            return None
        unresolved_list_str = "; ".join(unresolved)
        return (
            f"Validation failed: Unresolved questions or intent rule violations detected in intent payload. "
            "All clarifying questions and intent rules must be resolved prior to completing Stage 1. "
            f"Unresolved: {unresolved_list_str}"
        )

    def resolve_branch(self) -> StageResult | None:
        goal = self.intent_data.get("goal")
        description = self.intent_data.get("description") or goal or "No description provided"
        target_branch = self.intent_data.get("target_branch", "main")
        # why: the intent creator expects the bare branch prefix and appends '/_' itself; an over-long slug fails first.
        try:
            self.slug = root_intent_slug(self.intent_data, goal or description or "task")
            self.branch = resolve_root_intent_branch(
                self.intent_data, self.slug, int(time.time()), self.context.agent, self.context.model
            )
        except (RefTooLongError, MissingTickerError, SlugTooLongError) as e:
            return _stage_failure(self.context, FlowStage.INTENT, self.start_time, f"Intent stage failed: {e}")
        self.intent_data["branch"] = self.branch
        self.intent_data["target_branch"] = self.target_branch = target_branch
        self.context.intent_branch = self.intent_branch
        self.context.intent_data = self.intent_data
        return None

    def load_work_item(self, issues: GitHubIssues | None = None) -> StageResult | None:
        work_item = self.intent_data.get("work_item")
        if work_item is None:
            return None
        issues = issues or GitHubIssues(self.context.target_worktree, review_proxy_env(self.context))
        issue_context, failure = load_open_issue(issues, work_item)
        if failure is not None:
            return _stage_failure(self.context, FlowStage.INTENT, self.start_time, f"Intent stage failed: {failure}")
        if issue_context is not None:
            self.intent_data["work_item_context"] = issue_context
        return None

    def establish_branch(self) -> StageResult | None:
        if self.context.skip_push:
            return _stage_failure(self.context, FlowStage.INTENT, self.start_time, SKIP_PUSH_DISPATCH_ERROR)
        if (record_error := _flow_start_record_error(self.context, self.context.target_branch)) is not None:
            failure_text = f"Intent stage failed: {record_error}"
            refused = _stage_failure(self.context, FlowStage.INTENT, self.start_time, failure_text)
            return _failure_marked_record_missing(self.context, refused)
        repo_dir = self.context.target_worktree
        if (failure := at_stage_boundary(self.context, FlowStage.INTENT, SyncBoundary.STAGE_START)) is not None:
            return failure
        fetch_error = _fetch_refspecs_error(repo_dir, [_branch_prefix_refspec(self.branch)])
        if fetch_error is not None:
            return _stage_failure(
                self.context,
                FlowStage.INTENT,
                self.start_time,
                f"Intent stage failed: could not fetch origin branches under {self.branch} before dispatching the "
                f"intent creator: {fetch_error}",
                intent_branch=self.intent_branch,
            )
        if not _origin_has_branch(repo_dir, self.intent_branch):
            failure = self.create_branch()
        elif (conflict := _reused_intent_conflict(repo_dir, self.intent_branch, self.branch, self.intent_data)) is None:
            self.context.log(
                f"Intent branch '{self.intent_branch}' already exists on origin; reusing it without re-dispatching."
            )
            failure = None
        else:
            failure = _stage_failure(
                self.context, FlowStage.INTENT, self.start_time, conflict, intent_branch=self.intent_branch
            )
        if failure is None:
            _track_local_branch(self.context, self.intent_branch)
            failure = at_stage_boundary(self.context, FlowStage.INTENT, SyncBoundary.STAGE_END)
        return failure

    def create_branch(self) -> StageResult | None:
        base_error = remote_error(fetch_base, self.context.target_worktree, self.target_branch)
        if base_error is not None:
            return _stage_failure(
                self.context,
                FlowStage.INTENT,
                self.start_time,
                f"Intent stage failed: {base_error}",
                intent_branch=self.intent_branch,
            )
        if (refusal := _recut_guard_refusal(self.context, self.intent_data, self.target_branch)) is not None:
            return _stage_failure(
                self.context,
                FlowStage.INTENT,
                self.start_time,
                f"Intent stage failed: {refusal}",
                intent_branch=self.intent_branch,
            )
        with intent_payload_file(self.intent_data) as intent_file:
            exit_code = _dispatch_role(self.context, "intent-creator", [], intent_file=intent_file)
        self.dispatched = True
        if exit_code != 0:
            return _stage_failure(
                self.context,
                FlowStage.INTENT,
                self.start_time,
                f"Intent stage failed: intent-creator agent exited with code {exit_code}.",
                intent_branch=self.intent_branch,
            )
        return self.publish_branch()

    def publish_branch(self) -> StageResult | None:
        repo_dir = self.context.target_worktree
        push_error = remote_error(push_commit, repo_dir, f"refs/heads/{self.intent_branch}", self.intent_branch)
        if push_error is not None:
            return _stage_failure(
                self.context,
                FlowStage.INTENT,
                self.start_time,
                f"Intent stage failed: {push_error}",
                intent_branch=self.intent_branch,
            )
        fetch_error = _fetch_refspecs_error(repo_dir, [_branch_prefix_refspec(self.branch)])
        if fetch_error is not None:
            return _stage_failure(
                self.context,
                FlowStage.INTENT,
                self.start_time,
                f"Intent stage failed: the intent-creator agent exited 0 but origin branches under {self.branch} "
                f"could not be fetched to verify '{self.intent_branch}': {fetch_error}",
                intent_branch=self.intent_branch,
            )
        if not _origin_has_branch(repo_dir, self.intent_branch):
            return _stage_failure(
                self.context,
                FlowStage.INTENT,
                self.start_time,
                f"Intent stage failed: the intent-creator agent exited cleanly but '{self.intent_branch}' "
                "was not found on origin.",
                intent_branch=self.intent_branch,
            )
        return None


def run_intent_stage(context: FlowContext) -> StageResult:
    start_time = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    context.log("Starting Stage 1: Intent Creation")
    record_noted_missing = _record_noted_missing(context)
    stage = IntentStage(context, start_time, dict(context.intent_data))

    consulted_ids = consult_knowledge(context, stage.intent_data, match="all", purpose="intent", log=logger)
    if consulted_ids:
        stage.intent_data["consulted_knowledge_ids"] = consulted_ids

    error = stage.validation_error()
    if error is not None:
        failure = _stage_failure(stage.context, FlowStage.INTENT, stage.start_time, error)
        return _failure_noting_a_missing_record(context, failure, record_noted_missing)
    failure = None if context.dry_run else stage.load_work_item()
    if failure is None:
        failure = stage.resolve_branch()
    if failure is None and not context.dry_run:
        failure = stage.establish_branch()
    if failure is not None:
        return _failure_noting_a_missing_record(context, failure, record_noted_missing)

    context.log(f"Stage 1 completed: Intent branch '{stage.intent_branch}' established.")
    payload = {
        "intent_branch": stage.intent_branch,
        "branch": stage.branch,
        "slug": stage.slug,
        "consulted_knowledge_ids": consulted_ids,
        "dispatched": stage.dispatched,
        "intent": stage.intent_data,
    }
    return stage_success(context, FlowStage.INTENT, "intent", start_time, payload)


def release_flow_work_item(context: FlowContext) -> bool:
    work_item = (context.intent_data or {}).get("work_item")
    if work_item is None or work_item_validation_error(work_item) is not None:
        return False
    return release_work_item(GitHubIssues(context.target_worktree, review_proxy_env(context)), work_item)
