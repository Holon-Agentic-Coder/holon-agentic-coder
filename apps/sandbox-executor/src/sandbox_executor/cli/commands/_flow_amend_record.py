from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.exit_errors import CliRefusal
from sandbox_executor.flow.git_refs import (
    DEFAULT_LEDGER_REVISION,
    GIT_REMOTE_TIMEOUT_SECONDS,
    LOCAL_HEAD_REF_PREFIX,
    ORIGIN_REF_PREFIX,
    ORIGIN_REMOTE,
    _append_ledger_row,
    _branch_prefix_refspec,
    _fetch_refspecs_error,
    _parse_ledger_revision,
    fast_forward_local_branch,
)
from sandbox_executor.flow.review.ledger_commit import (
    _push_ledger_only_tip_error,
    _unpushed_tip_refusal,
    _verified_rev,
)
from sandbox_executor.flow.stages.plan_amend import recorded_in_place_amendment
from sandbox_executor.flow.stages.recorded_touch_sets import _record_host_widening
from sandbox_executor.flow.stages.touch_set_guard import _resolve_effective_touch_set
from sandbox_executor.flow.stages.touch_set_widening import readmit_widened_touch_set, widen_touch_set
from sandbox_executor.git import run_git
from sandbox_executor.intent_refresh import listed_expansion_path
from sandbox_executor.ledger import LedgerRewriteError, read_merged_rows_at_ref
from sandbox_executor.ledger.fragments import LEDGER_DIR_REL, pending_rel_dir
from sandbox_executor.ledger.order import utc_now_z
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.ref_names import INTENT_SUFFIX, from_branch_ref
from sandbox_executor.touch_set import TouchSet

logger = logging.getLogger(__name__)

SCOPE_ONLY_FIELDS = frozenset({"scope", "out_of_scope", "reserved", "required_files", "scope_expansion"})
AMENDMENT_WIDENING_STAGE = "amendment"
_INTENT_LEDGER = "intents.jsonl"
_INTENT_LEDGER_PATHS = (f"{LEDGER_DIR_REL}/{_INTENT_LEDGER}", pending_rel_dir(_INTENT_LEDGER))
_ROOT_BRANCH_SUFFIX = INTENT_SUFFIX
_RECORD_FAILURES = (LedgerRewriteError, RuntimeError, TimeoutError, OSError, ValueError)
# why: these keys differ between two attempts to record one amendment, so they never make a retry a new amendment
_ATTEMPT_KEYS = frozenset({"amended_at", "created_at", "ledger_revision"})
_ADDED_TO_SCOPE = "the amendment adds the path to the intent scope"
_REMOVED_FROM_LIST = "the amendment removes the path from the intent {list_name} list"
_EXCLUDING_LISTS = ("out_of_scope", "reserved")
# why: the re-cut guard reads the newest intent row, so an amended sub-intent must still name its parent there
_LINEAGE_KEYS = ("parent_intent_id", "sub_intent_depth", "repairs_base")
_AHEAD_OF_ORIGIN = "the local branch is ahead of origin and "


def _listed_paths(intent: Mapping[str, Any], field: str) -> list[str]:
    raw_list = intent.get(field)
    if not isinstance(raw_list, list):
        return []
    return list(dict.fromkeys(path for path in map(listed_expansion_path, raw_list) if path))


def _widening_entries(paths: Sequence[str], reason: str) -> list[dict[str, str]]:
    return [{"path": path, "reason": reason, "stage": AMENDMENT_WIDENING_STAGE} for path in paths]


def amendment_scope_widening(checkpoint_intent: Mapping[str, Any], amended: Mapping[str, Any]) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    if "scope" in amended:
        before = _listed_paths(checkpoint_intent, "scope")
        added = [path for path in _listed_paths(amended, "scope") if path not in before]
        entries += _widening_entries(added, _ADDED_TO_SCOPE)
    for list_name in (name for name in _EXCLUDING_LISTS if name in amended):
        after = _listed_paths(amended, list_name)
        removed = [path for path in _listed_paths(checkpoint_intent, list_name) if path not in after]
        entries += _widening_entries(removed, _REMOVED_FROM_LIST.format(list_name=list_name))
    return entries


def amendment_row(
    intent_branch: str, checkpoint_intent: Mapping[str, Any], user_fields: Mapping[str, Any], amended_at: str
) -> dict[str, Any]:
    recorded_branch = checkpoint_intent.get("branch")
    if not isinstance(recorded_branch, str) or not recorded_branch.strip():
        recorded_branch = from_branch_ref(intent_branch)
    lineage = {key: checkpoint_intent[key] for key in _LINEAGE_KEYS if key in checkpoint_intent}
    row = {**user_fields, **lineage, "status": "amended", "amended_at": amended_at, "branch": recorded_branch}
    if widening := amendment_scope_widening(checkpoint_intent, user_fields):
        row["scope_widening"] = widening
    return row


def _is_same_amendment(recorded: Mapping[str, Any], row: Mapping[str, Any]) -> bool:
    return {key: value for key, value in recorded.items() if key not in _ATTEMPT_KEYS} == {
        key: value for key, value in row.items() if key not in _ATTEMPT_KEYS
    }


def _unpushable_tip_failure(context: Any, branch: str) -> str | None:
    try:
        refusal = _unpushed_tip_refusal(context, branch)
    except _RECORD_FAILURES as exc:
        return redact_agent_secrets(str(exc)) or type(exc).__name__
    return f"{_AHEAD_OF_ORIGIN}{refusal}" if refusal else None


def _kept_intent_rows(context: Any, branch: str, row: Mapping[str, Any]) -> list[dict[str, Any]]:
    intent_names = {row["branch"], context.intent_branch}
    origin_rows = read_merged_rows_at_ref(context.target_worktree, f"{ORIGIN_REF_PREFIX}{branch}", _INTENT_LEDGER)
    return [origin_row for origin_row in origin_rows if origin_row.get("branch") in intent_names]


def _recorded_intent_rows(
    context: Any, branches: Sequence[str], row: Mapping[str, Any]
) -> dict[str, list[dict[str, Any]]]:
    recorded_by_branch: dict[str, list[dict[str, Any]]] = {}
    for branch in branches:
        try:
            recorded_by_branch[branch] = _kept_intent_rows(context, branch, row)
        except _RECORD_FAILURES as exc:
            raise _record_refusal(branch, redact_agent_secrets(str(exc)) or type(exc).__name__, []) from exc
    return recorded_by_branch


def _numbered_amendment(
    row: Mapping[str, Any], recorded_by_branch: Mapping[str, list[dict[str, Any]]]
) -> dict[str, Any]:
    for recorded in recorded_by_branch.values():
        if not recorded or not _is_same_amendment(recorded[-1], row):
            continue
        # why: a reused revision held by another row on any branch would collide on every retry, so it is renumbered
        if _revision_taken_by_other_row(recorded[-1], recorded_by_branch) is None:
            return dict(recorded[-1])
    kept_rows = [kept for recorded in recorded_by_branch.values() for kept in recorded]
    highest = max(map(_parse_ledger_revision, kept_rows), default=DEFAULT_LEDGER_REVISION)
    # why: the merged ledger reader drops a row whose branch and revision equal an earlier row's.
    return {**row, "ledger_revision": highest + 1, "created_at": utc_now_z()}


def _holds_other_row_at(recorded: Sequence[dict[str, Any]], numbered: dict[str, Any]) -> bool:
    revision = _parse_ledger_revision(numbered)
    return any(_parse_ledger_revision(kept) == revision and not _is_same_amendment(kept, numbered) for kept in recorded)


def _revision_taken_by_other_row(
    numbered: dict[str, Any], recorded_by_branch: Mapping[str, list[dict[str, Any]]]
) -> str | None:
    return next(
        (branch for branch, recorded in recorded_by_branch.items() if _holds_other_row_at(recorded, numbered)), None
    )


def _revision_taken_cause(numbered: dict[str, Any]) -> str:
    return (
        f"ledger revision {_parse_ledger_revision(numbered)} of '{numbered['branch']}' is already held there by a "
        "different intent row, so the merged ledger reader would drop the amendment row"
    )


def _same_revision(recorded: dict[str, Any], numbered: dict[str, Any]) -> bool:
    return _parse_ledger_revision(recorded) == _parse_ledger_revision(numbered)


def _branches_holding_amendment(context: Any, branches: Sequence[str], row: Mapping[str, Any]) -> list[str]:
    try:
        recorded_by_branch = {branch: _kept_intent_rows(context, branch, row) for branch in branches}
    except _RECORD_FAILURES:
        return []
    return [
        branch for branch, recorded in recorded_by_branch.items() if recorded and _is_same_amendment(recorded[-1], row)
    ]


def _append_failure(context: Any, branch: str, numbered: dict[str, Any]) -> str | None:
    try:
        recorded = _kept_intent_rows(context, branch, numbered)
        # why: a branch holding an earlier attempt's row at another revision still needs the renumbered row
        if recorded and _is_same_amendment(recorded[-1], numbered) and _same_revision(recorded[-1], numbered):
            logger.info("Branch '%s' already holds the intent amendment row; nothing appended.", branch)
            return None
        if _revision_taken_by_other_row(numbered, {branch: recorded}) is not None:
            return _revision_taken_cause(numbered)
        message = f"intent: record amendment row for {numbered['branch']}"
        return _append_ledger_row(context, branch, _INTENT_LEDGER, numbered, message)
    except _RECORD_FAILURES as exc:
        return redact_agent_secrets(str(exc)) or type(exc).__name__


def _ledger_tip_push_failure(context: Any, branch: str) -> str | None:
    try:
        push_error = _push_ledger_only_tip_error(context, branch)
    except _RECORD_FAILURES as exc:
        push_error = redact_agent_secrets(str(exc)) or type(exc).__name__
    return f"{_AHEAD_OF_ORIGIN}its ledger commits could not be pushed: {push_error}" if push_error else None


def _record_refusal(branch: str, cause: str, recorded_on: Sequence[str]) -> CliRefusal:
    if recorded_on:
        progress = (
            f"'{recorded_on[0]}' already holds the amendment row; run the same command again to record it on the "
            "remaining branch."
        )
    else:
        progress = "No amendment row was recorded."
    return CliRefusal(
        f"Error: could not commit and push the intent amendment row on '{branch}': {cause}. {progress} "
        "The checkpoint is unchanged and no stage ran."
    )


def _refuse_unsynced_local_branch(context: Any, branch: str) -> None:
    repo_dir = context.target_worktree
    try:
        local_tip = _verified_rev(repo_dir, f"{LOCAL_HEAD_REF_PREFIX}{branch}")
        origin_tip = _verified_rev(repo_dir, f"{ORIGIN_REF_PREFIX}{branch}")
        is_synced = not local_tip or not origin_tip or fast_forward_local_branch(context, branch, origin_tip)
    except _RECORD_FAILURES:
        is_synced = False
    if not is_synced:
        raise CliRefusal(
            f"Error: the intent amendment row is committed and pushed on '{branch}', but the local branch could not "
            "be fast-forwarded to it. Bring the local branch to the origin head and run the same command again. "
            "The checkpoint is unchanged and no stage ran."
        )


def _fetch_failure(repo_dir: str, intent_prefix: str) -> str | None:
    try:
        return _fetch_refspecs_error(repo_dir, [_branch_prefix_refspec(intent_prefix)])
    except _RECORD_FAILURES as exc:
        return redact_agent_secrets(str(exc)) or type(exc).__name__


# why: a fetch writes under .git, so a dry run lists origin instead and names the branches a fetch would move
def _unfetched_branches(repo_dir: str, intent_prefix: str) -> list[str]:
    pattern = f"{LOCAL_HEAD_REF_PREFIX}{intent_prefix}/*"
    listed = run_git(["ls-remote", ORIGIN_REMOTE, pattern], cwd=repo_dir, timeout=GIT_REMOTE_TIMEOUT_SECONDS)
    heads = [line.split() for line in listed.stdout.splitlines() if LOCAL_HEAD_REF_PREFIX in line]
    branches = [(ref.removeprefix(LOCAL_HEAD_REF_PREFIX), tip) for tip, ref in heads]
    return [branch for branch, tip in branches if _verified_rev(repo_dir, f"{ORIGIN_REF_PREFIX}{branch}") != tip]


def _uncommitted_ledger_paths(repo_dir: str) -> list[str]:
    status = run_git(["status", "--porcelain", "--", *_INTENT_LEDGER_PATHS], cwd=repo_dir).stdout
    return [line[3:].strip() for line in status.splitlines() if line.strip()]


def _refuse_uncommitted_ledger(repo_dir: str) -> None:
    try:
        uncommitted = _uncommitted_ledger_paths(repo_dir)
    except _RECORD_FAILURES as exc:
        raise CliRefusal(
            f"Error: could not check the intent ledger in '{repo_dir}' for uncommitted changes after recording the "
            f"intent amendment: {redact_agent_secrets(str(exc))}. The checkpoint is unchanged and no stage ran."
        ) from exc
    if uncommitted:
        raise CliRefusal(
            f"Error: the flow worktree '{repo_dir}' holds an uncommitted intent ledger change in "
            f"{', '.join(uncommitted)}. The amendment row is committed and pushed; commit or discard the change and "
            "run the same command again. The checkpoint is unchanged and no stage ran."
        )


def record_amendment_row(context: Any, row: Mapping[str, Any]) -> None:
    intent_branch = context.intent_branch
    if not intent_branch:
        logger.info("Recorded no intent amendment row: the checkpoint names no intent branch yet.")
        return
    repo_dir = context.target_worktree or "."
    intent_prefix = from_branch_ref(intent_branch)
    if (fetch_error := _fetch_failure(repo_dir, intent_prefix)) is not None:
        raise CliRefusal(
            f"Error: could not fetch the origin branches under '{intent_prefix}' before recording the intent "
            f"amendment: {fetch_error}. No amendment row was recorded, the checkpoint is unchanged and no stage ran."
        )
    in_place = recorded_in_place_amendment(row)
    # why: the planner reads the intent on the plan branch, so a plan revised in place must find the amendment there
    revised_plan_branch = in_place.plan_branch if in_place is not None else None
    flow_branches = (intent_branch, revised_plan_branch, context.execution_branch)
    branches = list(dict.fromkeys(name for name in flow_branches if name))
    # why: every branch is checked before the first push, so a refusal here adds the row to no branch.
    for branch in branches:
        if (unpushable := _unpushable_tip_failure(context, branch)) is not None:
            raise _record_refusal(branch, unpushable, _branches_holding_amendment(context, branches, row))
    # why: the row is numbered from and appended on the origin heads, so deferred ledger commits must reach them first.
    for branch in branches:
        if (push_error := _ledger_tip_push_failure(context, branch)) is not None:
            raise _record_refusal(branch, push_error, _branches_holding_amendment(context, branches, row))
    recorded_on: list[str] = []
    numbered = _numbered_amendment(row, _recorded_intent_rows(context, branches, row))
    for branch in branches:
        if (failure := _append_failure(context, branch, numbered)) is not None:
            raise _record_refusal(branch, failure, recorded_on)
        _refuse_unsynced_local_branch(context, branch)
        recorded_on.append(branch)
    _refuse_uncommitted_ledger(repo_dir)
    logger.info("Committed and pushed the intent amendment row on %s.", ", ".join(recorded_on))


def take_over_amended_scope(context: Any, row: Mapping[str, Any]) -> None:
    added = [entry["path"] for entry in row.get("scope_widening", []) if entry["reason"] == _ADDED_TO_SCOPE]
    if not added or not context.plan_branch or not context.target_worktree:
        return
    declared = _resolve_effective_touch_set(context) or TouchSet(())
    decision = readmit_widened_touch_set(context, widen_touch_set(declared, added))
    if not decision.admitted:
        context.log(f"The plan keeps its files: the amended scope was not admitted ({decision.reason}).")
        return
    if error := _record_host_widening(context, str(context.plan_branch), added, _ADDED_TO_SCOPE):
        context.log(f"Warning: {error}; Stage 5 will not see the files the amendment adds.")
