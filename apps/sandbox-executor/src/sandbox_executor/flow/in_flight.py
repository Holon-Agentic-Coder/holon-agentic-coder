from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from sandbox_executor.flow.admission_state import BLOCKED_BY_LOCAL_FLOW, BLOCKED_BY_PULL_REQUEST, AdmissionRecord
from sandbox_executor.flow.git_refs import _read_ledger_rows, _resolve_branch_ref
from sandbox_executor.flow.github import merge
from sandbox_executor.flow.pr_changed_files import _pull_request_changed_files
from sandbox_executor.flow.worktree_checkpoints import WorktreeCheckpoint, worktree_checkpoints
from sandbox_executor.git import run_git
from sandbox_executor.plan_paths import is_row_of_plan
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.ref_names import INTENT_SUFFIX
from sandbox_executor.touch_set import TouchSet

GitRunner = Callable[[list[str], str], subprocess.CompletedProcess[str]]

# why: more open flow pull requests than this make discovery fail closed rather than silently truncate
MAX_OPEN_PULL_REQUESTS = 50
MAX_LISTED_PULL_REQUESTS = 1000
MAX_PULL_REQUESTS_OF_BRANCH = 20
PULL_REQUEST_OPEN = "OPEN"
_EXECUTION_HEAD_RE = re.compile(r"^(?P<plan>I-\d+-\S*/P-\d+-[^/]+)/E-\d+-[^/]+/_$")


@dataclass(frozen=True)
class InFlightFlow:
    label: str
    plan_branch: str
    declared: TouchSet | None = None
    changed_files: tuple[str, ...] | None = None
    number: int | None = None
    head: str | None = None
    worktree: str | None = None

    @property
    def kind(self) -> str:
        return BLOCKED_BY_PULL_REQUEST if self.number is not None else BLOCKED_BY_LOCAL_FLOW


@dataclass(frozen=True)
class BlockedWaiter:
    plan_branch: str
    worktree: str
    declared: TouchSet | None
    record: AdmissionRecord


@dataclass(frozen=True)
class AdmissionUnavailable:
    reason: str


@dataclass(frozen=True)
class PullRequestRef:
    number: int
    state: str


def host_git(args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
    return run_git(args, cwd=cwd, check=False)


def read_plan_touch_set(repo_dir: str, plan_branch: str) -> TouchSet | None:
    plan_ref = _resolve_branch_ref(repo_dir, plan_branch)
    if not plan_ref:
        return None
    rows = [row for row in _read_ledger_rows(repo_dir, plan_ref, "plans.jsonl") if is_row_of_plan(row, plan_branch)]
    return TouchSet.from_row(rows[-1].get("touch_set")) if rows else None


def _plan_branch_of_head(head: str) -> str | None:
    match = _EXECUTION_HEAD_RE.match(head)
    return match.group("plan") + INTENT_SUFFIX if match else None


def root_intent(branch: str) -> str:
    return branch.split("/", 1)[0].split("--", 1)[0]


def command_failure(command: str, result: subprocess.CompletedProcess[str]) -> AdmissionUnavailable:
    detail = redact_agent_secrets((result.stderr or "").strip())[:300]
    return AdmissionUnavailable(f"'{command}' failed: {detail or 'no output'}")


def _gh_json(run_gh: merge.GhRunner, args: list[str], repo_dir: str) -> list[dict[str, Any]] | AdmissionUnavailable:
    result = run_gh(args, repo_dir)
    if result.returncode != 0:
        return command_failure(f"gh {' '.join(args[:2])}", result)
    try:
        data = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return AdmissionUnavailable(f"'gh {' '.join(args[:2])}' returned output that is not JSON")
    if not isinstance(data, list):
        return AdmissionUnavailable(f"'gh {' '.join(args[:2])}' returned JSON that is not a list")
    return [item for item in data if isinstance(item, dict)]


def _pull_request_diff(run_gh: merge.GhRunner, number: int, repo_dir: str) -> tuple[str, ...] | AdmissionUnavailable:
    changed = _pull_request_changed_files(run_gh, number, repo_dir)
    return AdmissionUnavailable(changed) if isinstance(changed, str) else changed


def _pr_head_ref(pr: dict[str, Any]) -> str:
    head = pr.get("head")
    if isinstance(head, dict) and isinstance(head.get("ref"), str):
        return head["ref"]
    ref = pr.get("headRefName")
    return ref if isinstance(ref, str) else ""


def _pr_base_ref(pr: dict[str, Any]) -> str:
    base = pr.get("base")
    if isinstance(base, dict) and isinstance(base.get("ref"), str):
        return base["ref"]
    ref = pr.get("baseRefName")
    return ref if isinstance(ref, str) else ""


def _pr_number(pr: dict[str, Any]) -> int | None:
    num = pr.get("number")
    return num if isinstance(num, int) and not isinstance(num, bool) and num > 0 else None


def _pr_changed_paths(files_by_pr: dict[str, Any], pr: dict[str, Any], number: int) -> tuple[str, ...] | None:
    raw = files_by_pr.get(str(number))
    if raw is None and number in files_by_pr:
        raw = files_by_pr.get(number)
    if raw is None:
        raw = pr.get("files")
    if not isinstance(raw, list):
        return None
    paths: list[str] = []
    for entry in raw:
        if isinstance(entry, str) and entry:
            paths.append(entry)
        elif isinstance(entry, dict):
            path = entry.get("filename") or entry.get("path")
            if isinstance(path, str) and path:
                paths.append(path)
    return tuple(paths)


def _build_event_hub_flows(
    others: list[tuple[dict[str, Any], str, str]], files_by_pr: dict[str, Any]
) -> list[InFlightFlow] | None:
    flows: list[InFlightFlow] = []
    for pr, head, plan_branch in others:
        number = _pr_number(pr)
        changed = _pr_changed_paths(files_by_pr, pr, number) if number is not None else None
        if number is None or changed is None:
            return None
        label = f"pull request #{number} (branch {head})"
        flows.append(InFlightFlow(label, plan_branch, None, changed, number=number, head=head))
    return flows


class _EventHubPrLister(Protocol):
    def list_open_prs(self, repo: str | None = None) -> dict[str, Any]: ...


def _is_event_hub_error(exc: BaseException) -> bool:
    # why: flow must not import orchestration (import-cycle ratchet); match EventHubClientError via MRO
    return any(cls.__name__ == "EventHubClientError" for cls in type(exc).__mro__)


def _event_hub_open_flow_prs(
    event_client: _EventHubPrLister, repo: str | None, own_root: str
) -> list[InFlightFlow] | AdmissionUnavailable | None:
    try:
        payload = event_client.list_open_prs(repo=repo)
    except RuntimeError as exc:
        if not _is_event_hub_error(exc):
            raise
        return None
    prs = payload.get("prs") if isinstance(payload, dict) else None
    files_by_pr = payload.get("files_by_pr") if isinstance(payload, dict) else None
    if not isinstance(prs, list) or not isinstance(files_by_pr, dict) or not all(isinstance(p, dict) for p in prs):
        return None
    if len(prs) > MAX_LISTED_PULL_REQUESTS:
        return AdmissionUnavailable(f"more than {MAX_LISTED_PULL_REQUESTS} open pull requests; not all could be listed")
    others = [
        (pr, head, plan_branch)
        for pr in prs
        if (plan_branch := _plan_branch_of_head(head := _pr_head_ref(pr))) is not None and root_intent(head) != own_root
    ]
    if len(others) > MAX_OPEN_PULL_REQUESTS:
        return AdmissionUnavailable(f"more than {MAX_OPEN_PULL_REQUESTS} open flow pull requests; not all compared")
    return _build_event_hub_flows(others, files_by_pr)


def open_flow_pull_requests(
    repo_dir: str,
    own_root: str,
    run_gh: merge.GhRunner | None = None,
    *,
    event_client: _EventHubPrLister | None = None,
    repo: str | None = None,
) -> list[InFlightFlow] | AdmissionUnavailable:
    if event_client is not None:
        hub_result = _event_hub_open_flow_prs(event_client, repo, own_root)
        if hub_result is not None:
            return hub_result
    gh = merge.gh_runner(run_gh)
    limit = str(MAX_LISTED_PULL_REQUESTS + 1)
    fields = ["--state", "open", "--limit", limit, "--json", "number,headRefName,baseRefName"]
    listed = _gh_json(gh, ["pr", "list", *fields], repo_dir)
    if isinstance(listed, AdmissionUnavailable):
        return listed
    if len(listed) > MAX_LISTED_PULL_REQUESTS:
        return AdmissionUnavailable(f"more than {MAX_LISTED_PULL_REQUESTS} open pull requests; not all could be listed")
    others = [
        (pr, head, plan_branch)
        for pr in listed
        if (plan_branch := _plan_branch_of_head(head := str(pr.get("headRefName") or ""))) is not None
        and root_intent(head) != own_root
    ]
    if len(others) > MAX_OPEN_PULL_REQUESTS:
        return AdmissionUnavailable(f"more than {MAX_OPEN_PULL_REQUESTS} open flow pull requests; not all compared")
    flows: list[InFlightFlow] = []
    for pr, head, plan_branch in others:
        changed = _pull_request_diff(gh, int(pr.get("number") or 0), repo_dir)
        if isinstance(changed, AdmissionUnavailable):
            return changed
        number = int(pr.get("number") or 0)
        label = f"pull request #{number} (branch {head})"
        # why: a pull request is compared by the files it changes, never by its planned touch set
        flows.append(InFlightFlow(label, plan_branch, None, changed, number=number, head=head))
    return flows


def pull_request_of_branch(
    repo_dir: str, head: str, run_gh: merge.GhRunner | None = None
) -> PullRequestRef | AdmissionUnavailable | None:
    limit = str(MAX_PULL_REQUESTS_OF_BRANCH)
    fields = ["--state", "all", "--head", head, "--limit", limit, "--json", "number,state,headRefName"]
    listed = _gh_json(merge.gh_runner(run_gh), ["pr", "list", *fields], repo_dir)
    if isinstance(listed, AdmissionUnavailable):
        return listed
    # why: a row without a state is read in the blocking direction
    rows = [
        PullRequestRef(int(row.get("number") or 0), str(row.get("state") or PULL_REQUEST_OPEN).upper())
        for row in listed
        if row.get("headRefName") == head
    ]
    open_rows = [row for row in rows if row.state == PULL_REQUEST_OPEN]
    newest_first = sorted(rows, key=lambda row: row.number, reverse=True)
    ordered = open_rows or newest_first
    return ordered[0] if ordered else None


def _other_worktrees(repo_dir: str, run_git: GitRunner) -> list[str] | AdmissionUnavailable:
    result = run_git(["worktree", "list", "--porcelain"], repo_dir)
    if result.returncode != 0:
        return command_failure("git worktree list", result)
    own = os.path.realpath(repo_dir)
    paths = [line[len("worktree ") :] for line in (result.stdout or "").splitlines() if line.startswith("worktree ")]
    return [path for path in paths if os.path.realpath(path) != own]


def _plan_branch_still_exists(repo_dir: str, plan_branch: str) -> bool:
    return _resolve_branch_ref(repo_dir, plan_branch) is not None


def other_checkpoints(
    repo_dir: str, own_root: str, run_git: GitRunner | None = None
) -> list[WorktreeCheckpoint] | AdmissionUnavailable:
    worktrees = _other_worktrees(repo_dir, run_git or host_git)
    if isinstance(worktrees, AdmissionUnavailable):
        return worktrees
    return [
        checkpoint
        for worktree in worktrees
        for checkpoint in worktree_checkpoints(worktree)
        if checkpoint.in_flight_stage
        and root_intent(checkpoint.plan_branch) != own_root
        and _plan_branch_still_exists(repo_dir, checkpoint.plan_branch)
    ]


def _is_not_blocked(checkpoint: WorktreeCheckpoint) -> bool:
    # why: a checkpoint without a record comes from an older flow and is still in flight
    return checkpoint.record is None or not checkpoint.record.blocked


def local_in_flight_flows(repo_dir: str, checkpoints: list[WorktreeCheckpoint]) -> list[InFlightFlow]:
    return [
        InFlightFlow(
            f"local flow on branch {checkpoint.plan_branch} (worktree {checkpoint.worktree})",
            checkpoint.plan_branch,
            read_plan_touch_set(repo_dir, checkpoint.plan_branch),
            worktree=checkpoint.worktree,
        )
        for checkpoint in checkpoints
        if _is_not_blocked(checkpoint)
    ]


def local_blocked_waiters(repo_dir: str, checkpoints: list[WorktreeCheckpoint]) -> list[BlockedWaiter]:
    return [
        BlockedWaiter(c.plan_branch, c.worktree, read_plan_touch_set(repo_dir, c.plan_branch), c.record)
        for c in checkpoints
        if c.record is not None and c.record.blocked
    ]


def discover_in_flight_flows(
    repo_dir: str,
    own_branch: str,
    run_gh: merge.GhRunner | None = None,
    run_git: GitRunner | None = None,
    checkpoints: list[WorktreeCheckpoint] | None = None,
) -> list[InFlightFlow] | AdmissionUnavailable:
    own_root = root_intent(own_branch)
    pull_requests = open_flow_pull_requests(repo_dir, own_root, run_gh)
    if isinstance(pull_requests, AdmissionUnavailable):
        return pull_requests
    resolved = other_checkpoints(repo_dir, own_root, run_git) if checkpoints is None else checkpoints
    if isinstance(resolved, AdmissionUnavailable):
        return resolved
    flows = list(pull_requests)
    for flow in local_in_flight_flows(repo_dir, resolved):
        if flow.plan_branch not in {known.plan_branch for known in flows}:
            flows.append(flow)
    return flows
