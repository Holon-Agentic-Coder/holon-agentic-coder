from __future__ import annotations

import functools
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, NoReturn

from sandbox_executor.entrypoint.execution_args import CONTINUE_EXECUTION_TOKEN, ExecutionArgs, recorded_amended_fields
from sandbox_executor.entrypoint.execution_workspace import _resume_refusal
from sandbox_executor.entrypoint.partial_resume import _is_ancestor, _stdout
from sandbox_executor.entrypoint.taken_ids import taken_child_ids
from sandbox_executor.git import GitRepository
from sandbox_executor.ledger import build_execution_id
from sandbox_executor.merge_commit_guard import recorded_merge, settle_leftover_merge
from sandbox_executor.naming import parse_stage_id
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.ref_names import execution_id_of, from_branch_ref, to_branch_ref

_LOCAL_REF_PREFIX = "refs/heads/"
_ORIGIN_REF_PREFIX = "refs/remotes/origin/"


@dataclass(frozen=True)
class ExecutionIdentity:
    seq: int
    exec_id: str
    branch: str


def _branch_tips(repo: GitRepository, branch: str) -> tuple[str | None, str | None]:
    local_tip, origin_tip = (
        _stdout(repo, ["rev-parse", "--verify", "--quiet", f"{ref_prefix}{branch}^{{commit}}"]) or None
        for ref_prefix in (_LOCAL_REF_PREFIX, _ORIGIN_REF_PREFIX)
    )
    return local_tip, origin_tip


def _refuse(message: str) -> NoReturn:
    print(f"Error: {redact_agent_secrets(message)}", file=sys.stderr)
    sys.exit(1)


def _continued_identity(repo: GitRepository, branch: str, plan_prefix: str) -> ExecutionIdentity:
    parent, _separator, _leaf = from_branch_ref(branch).rpartition("/")
    exec_id = execution_id_of(branch)
    parsed = parse_stage_id(exec_id) if _resume_refusal(branch, plan_prefix) is None else None
    # why: the token is repository-controlled input, so only an execution branch directly under this plan passes
    if parsed is None or parent != from_branch_ref(plan_prefix):
        _refuse(
            f"'{branch}' is not an execution branch of the plan '{to_branch_ref(plan_prefix)}'; "
            f"{CONTINUE_EXECUTION_TOKEN}<execution branch> names the existing execution branch that is continued"
        )
    if not any(_branch_tips(repo, branch)):
        _refuse(
            f"the execution branch '{branch}' named by {CONTINUE_EXECUTION_TOKEN} does not resolve in the mounted "
            "workspace; the host fetches it before dispatch"
        )
    return ExecutionIdentity(parsed.epoch, exec_id, branch)


def execution_identity(repo: GitRepository, args: ExecutionArgs, plan_prefix: str) -> ExecutionIdentity:
    if args.continued_branch is not None:
        return _continued_identity(repo, args.continued_branch, plan_prefix)
    seq = int(time.time())
    exec_id = build_execution_id(
        seq, plan_prefix, args.agent_name, args.model_name, taken=taken_child_ids(repo, plan_prefix, "E")
    )
    return ExecutionIdentity(seq, exec_id, to_branch_ref(f"{from_branch_ref(plan_prefix)}/{exec_id}"))


def _settle_leftover_merge_on(repo: GitRepository, branch: str) -> bool:
    git = functools.partial(repo.run, check=False)
    if recorded_merge(git, branch) is None:
        return False
    repo.run(["checkout", branch])
    settle_leftover_merge(git)
    return True


def _check_out_continued_branch(repo: GitRepository, branch: str) -> None:
    # why: a stray commit without a parent looks diverged from origin, so it is put back before the tips are compared
    is_settled = _settle_leftover_merge_on(repo, branch)
    local_tip, origin_tip = _branch_tips(repo, branch)
    if local_tip is None:
        repo.run(["checkout", "--no-track", "-b", branch, str(origin_tip)])
        return
    is_behind = origin_tip is not None and origin_tip != local_tip and _is_ancestor(repo, local_tip, origin_tip)
    if origin_tip is not None and not is_behind and not _is_ancestor(repo, origin_tip, local_tip):
        # why: a flow branch only ever gains commits, so a diverged local branch is reported and never reset
        untouched = "only its leftover merge was settled" if is_settled else "nothing was reset, merged or checked out"
        _refuse(
            f"the local execution branch '{branch}' and its fetched tip have diverged "
            f"({local_tip} and {origin_tip}); {untouched}"
        )
    repo.run(["checkout", branch])
    if is_behind:
        repo.run(["merge", "--ff-only", str(origin_tip)])


def start_continued_branch(
    repo: GitRepository, branch: str, plan_tip: str | None, merge: Callable[[str], str | None]
) -> str | None:
    _check_out_continued_branch(repo, branch)
    print(f"Continuing the existing execution branch '{branch}' after an intent amendment.")
    merge_error = merge(plan_tip) if plan_tip else None
    if merge_error:
        _refuse(f"the revised plan does not merge into the existing execution branch '{branch}': {merge_error}")
    # why: the amended run is measured from the tip it starts on, so the work of the earlier run is not counted as its
    return _stdout(repo, ["rev-parse", "HEAD"]) or plan_tip


def amendment_note(branch: str, intent_row: Mapping[str, Any] | None, notes_rel: str) -> str:
    named = ", ".join(recorded_amended_fields(intent_row)) or "not recorded; compare the intent with the revised plan"
    return (
        f"Amendment: the intent was amended after the earlier run of this execution on '{branch}'. "
        f"Amended intent field(s): {named}. "
        "The branch already holds the commits of the earlier run, and the revised plan is merged into it. "
        "Implement only what the revised plan needs for the amendment; do not redo the steps that the earlier run "
        f"already delivered. The execution notes of the earlier run are in `{notes_rel}`: add the steps and the "
        "test runs of this run to those notes instead of replacing them."
    )


def with_amendment_note(prompt: str, args: object, intent_row: Mapping[str, Any] | None, notes_rel: str) -> str:
    # why: a run built without the token reads as a run on a new execution branch
    branch = getattr(args, "continued_branch", None)
    if branch is None:
        return prompt
    return f"{prompt}\n\n{amendment_note(branch, intent_row, notes_rel)}"
