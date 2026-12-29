from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest
from sandbox_executor.decomposition_rule import DECISION_DECOMPOSED, DECISION_OVER_BUDGET
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.execution_recovery import (
    RECOVERY_BRANCH_PREFIX,
    RECOVERY_REF_PREFIX,
    _adopt_completed_execution,
    keep_rejected_executions,
    rejected_push_error,
    rejected_push_recovery,
)
from sandbox_executor.flow.github.token_scopes import REFRESH_COMMAND
from sandbox_executor.flow.host_remote import HostRemoteError, publish_new_child_branches, remote_error

from tests.flow.helpers import _configure_identity, _git

PLAN_PREFIX = "I-1-x/P-2-CLA-CO5.5"
EXEC_ID = "E-3-CLA-CO5.5"
EXEC_BRANCH = f"{PLAN_PREFIX}/{EXEC_ID}/_"
WORKFLOW_REFUSAL = (
    "refusing to allow an OAuth App to create or update workflow `.github/workflows/ci.yml` without `workflow` scope"
)
REJECT_EVERYTHING = f"echo '{WORKFLOW_REFUSAL}' >&2\nexit 1"


def _install_hook(origin: Path, body: str) -> None:
    hook = origin / "hooks" / "pre-receive"
    hook.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    # why: the suite's global git config points core.hooksPath at an empty directory; the remote opts back in.
    _git(origin, "config", "core.hooksPath", str(hook.parent))


def _reject_plan_branches(origin: Path) -> None:
    _install_hook(
        origin,
        "while read old new ref; do\n"
        f'  case "$ref" in refs/heads/{PLAN_PREFIX}/*) echo "protected branch" >&2; exit 1;; esac\n'
        "done\nexit 0",
    )


def _commit_execution(host: Path) -> str:
    _configure_identity(host)
    _git(host, "checkout", "-q", "-B", EXEC_BRANCH, "main")
    (host / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (host / ".github" / "workflows" / "ci.yml").write_text("name: ci\n", encoding="utf-8")
    _git(host, "add", "-A")
    _git(host, "commit", "-q", "-m", "execution work")
    tip = _git(host, "rev-parse", "HEAD")
    _git(host, "checkout", "-q", "main")
    return tip


def test_a_workflow_scope_refusal_keeps_the_commits_on_a_local_recovery_ref(flow_repos):
    host, origin = flow_repos
    tip = _commit_execution(host)
    _install_hook(origin, REJECT_EVERYTHING)

    with pytest.raises(HostRemoteError):
        publish_new_child_branches(str(host), PLAN_PREFIX, "E", set())
    recovered = keep_rejected_executions(str(host), PLAN_PREFIX, set())

    assert len(recovered) == 1
    kept = recovered[0]
    assert kept.local_ref == f"{RECOVERY_REF_PREFIX}{EXEC_ID}" and kept.sha == tip
    # why: the content-based refusal refuses the recovery branch too
    assert kept.remote_branch is None
    assert _git(host, "rev-parse", kept.local_ref) == tip
    error = rejected_push_error(WORKFLOW_REFUSAL, recovered)
    assert kept.local_ref in error and REFRESH_COMMAND in error
    assert f"git push origin {kept.local_ref}:refs/heads/{EXEC_BRANCH}" in error


def test_a_branch_specific_refusal_also_reaches_the_remote_recovery_branch(flow_repos, host_push_waits):
    host, origin = flow_repos
    tip = _commit_execution(host)
    _reject_plan_branches(origin)

    push_error = remote_error(publish_new_child_branches, str(host), PLAN_PREFIX, "E", set())
    assert push_error is not None
    assert host_push_waits == [1.0, 2.0]
    recovery = rejected_push_recovery(str(host), PLAN_PREFIX, set(), push_error)

    assert recovery is not None
    error, payload = recovery
    remote_branch = f"{RECOVERY_BRANCH_PREFIX}{EXEC_ID}"
    assert payload == {"recovery_refs": [f"{RECOVERY_REF_PREFIX}{EXEC_ID}"], "recovery_pushed": True}
    assert _git(origin, "rev-parse", f"refs/heads/{remote_branch}") == tip
    assert f"pushed to origin {remote_branch}" in error and REFRESH_COMMAND not in error


def test_the_commits_stay_reachable_after_the_execution_branch_is_deleted(flow_repos):
    host, origin = flow_repos
    tip = _commit_execution(host)
    _install_hook(origin, REJECT_EVERYTHING)

    recovered = keep_rejected_executions(str(host), PLAN_PREFIX, set())
    _git(host, "branch", "-q", "-D", EXEC_BRANCH)

    assert _git(host, "cat-file", "-t", tip) == "commit"
    assert _git(host, "rev-parse", recovered[0].local_ref) == tip


def test_branches_in_the_before_snapshot_are_not_kept(flow_repos):
    host, origin = flow_repos
    _commit_execution(host)
    _install_hook(origin, REJECT_EVERYTHING)

    assert keep_rejected_executions(str(host), PLAN_PREFIX, {EXEC_BRANCH}) == []


def test_a_successful_push_needs_no_recovery(flow_repos):
    host, _origin = flow_repos
    assert rejected_push_recovery(str(host), PLAN_PREFIX, set(), None) is None


def _flow_context(host: Path, execution_branch: str | None = None) -> FlowContext:
    return FlowContext(
        intent_data={"target_branch": "main"},
        target_worktree=str(host),
        plan_branch=f"{PLAN_PREFIX}/_",
        execution_branch=execution_branch,
    )


def _commit_execution_with_summary(
    host: Path,
    exec_id: str = EXEC_ID,
    status: str | None = "success",
    push: bool = False,
    plan_prefix: str = PLAN_PREFIX,
) -> str:
    branch = f"{plan_prefix}/{exec_id}/_"
    _configure_identity(host)
    _git(host, "checkout", "-q", "-B", branch, "main")
    (host / "work.py").write_text(f"# {exec_id}\n", encoding="utf-8")
    if status is not None:
        ledger = host / "holon-knowledge" / "ledger" / "executions.jsonl"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        row = {"entry_type": "summary", "execution_id": exec_id, "plan_branch": f"{plan_prefix}/_", "status": status}
        with ledger.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")
    _git(host, "add", "-A")
    _git(host, "commit", "-q", "-m", f"execution {exec_id}")
    if push:
        _git(host, "push", "-q", "origin", branch)
    _git(host, "checkout", "-q", "main")
    return branch


def test_adopt_completed_execution_adopts_origin_branch_without_recorded_branch(flow_repos):
    host, _origin = flow_repos
    branch = _commit_execution_with_summary(host, EXEC_ID, "success", push=True)
    ctx = _flow_context(host, execution_branch=None)

    adopted, error = _adopt_completed_execution(ctx, PLAN_PREFIX, {branch})

    assert adopted == branch and error is None
    assert any(f"adopting completed execution branch {branch} from origin" in line for line in ctx.logs)


def test_adopt_completed_execution_republishes_local_only_completed_branch(flow_repos):
    host, origin = flow_repos
    branch = _commit_execution_with_summary(host, EXEC_ID, "success", push=False)
    ctx = _flow_context(host, execution_branch=None)

    adopted, error = _adopt_completed_execution(ctx, PLAN_PREFIX, set())

    assert adopted == branch and error is None
    assert _git(origin, "rev-parse", f"refs/heads/{branch}") == _git(host, "rev-parse", f"refs/heads/{branch}")


@pytest.mark.parametrize("status", [DECISION_OVER_BUDGET, DECISION_DECOMPOSED])
def test_adopt_completed_execution_adopts_terminal_statuses(flow_repos, status: str):
    host, _origin = flow_repos
    branch = _commit_execution_with_summary(host, EXEC_ID, status, push=True)
    ctx = _flow_context(host, execution_branch=None)

    adopted, error = _adopt_completed_execution(ctx, PLAN_PREFIX, {branch})

    assert adopted == branch and error is None


@pytest.mark.parametrize("status", ["failure", None])
def test_adopt_completed_execution_skips_non_completed_branch(flow_repos, status: str | None):
    host, origin = flow_repos
    branch = _commit_execution_with_summary(host, EXEC_ID, status, push=False)
    ctx = _flow_context(host, execution_branch=None)

    adopted, error = _adopt_completed_execution(ctx, PLAN_PREFIX, set())

    assert adopted is None and error is None
    assert _git(origin, "branch", "--list", branch) == ""


def test_adopt_completed_execution_only_inspects_newest_branch(flow_repos):
    host, _origin = flow_repos
    older = _commit_execution_with_summary(host, "E-3-CLA-CO5.5", "success", push=True)
    newer = _commit_execution_with_summary(host, "E-4-CLA-CO5.5", "failure", push=True)
    ctx = _flow_context(host, execution_branch=older)

    adopted, error = _adopt_completed_execution(ctx, PLAN_PREFIX, {older, newer})

    assert adopted is None and error is None


@pytest.mark.parametrize(
    ("status", "expected_reason"),
    [
        ("failure", "non-completed status 'failure'"),
        (None, "missing execution summary row"),
    ],
)
@pytest.mark.parametrize("push", [False, True])
def test_adopt_completed_execution_logs_rejection_reason_for_non_completed_candidate(
    flow_repos, status: str | None, expected_reason: str, push: bool
):
    host, _origin = flow_repos
    branch = _commit_execution_with_summary(host, EXEC_ID, status, push=push)
    ctx = _flow_context(host, execution_branch=None)

    adopted, error = _adopt_completed_execution(ctx, PLAN_PREFIX, {branch} if push else set())

    assert adopted is None and error is None
    assert any(branch in line and expected_reason in line for line in ctx.logs)


def test_adopt_completed_execution_logs_missing_local_and_recovery_ref(flow_repos):
    host, _origin = flow_repos
    missing = f"{PLAN_PREFIX}/E-7-CLA-CO5.5/_"
    ctx = _flow_context(host, execution_branch=missing)

    adopted, error = _adopt_completed_execution(ctx, PLAN_PREFIX, set())

    assert adopted is None and error is None
    assert any(missing in line and "refs/holon/recovery/" in line for line in ctx.logs)


def test_adopt_completed_execution_logs_invalid_execution_sequence(flow_repos):
    host, _origin = flow_repos
    invalid = f"{PLAN_PREFIX}/E-notaseq/_"
    ctx = _flow_context(host, execution_branch=invalid)

    adopted, error = _adopt_completed_execution(ctx, PLAN_PREFIX, set())

    assert adopted is None and error is None
    assert any(invalid in line and "invalid execution sequence" in line for line in ctx.logs)


def test_adopt_completed_execution_discovers_recovery_ref_and_ignores_other_plans(flow_repos):
    host, origin = flow_repos
    branch = _commit_execution_with_summary(host, EXEC_ID, "success", push=False)
    tip = _git(host, "rev-parse", f"refs/heads/{branch}")
    _git(host, "update-ref", f"{RECOVERY_REF_PREFIX}{EXEC_ID}", tip)
    _git(host, "branch", "-q", "-D", branch)

    other_plan = "I-9-other/P-9-CLA-CO5.5"
    other_exec = "E-9-CLA-CO5.5"
    other_branch = _commit_execution_with_summary(host, other_exec, "success", push=False, plan_prefix=other_plan)
    other_tip = _git(host, "rev-parse", f"refs/heads/{other_branch}")
    _git(host, "update-ref", f"{RECOVERY_REF_PREFIX}{other_exec}", other_tip)
    _git(host, "branch", "-q", "-D", other_branch)

    ctx = _flow_context(host, execution_branch=None)

    adopted, error = _adopt_completed_execution(ctx, PLAN_PREFIX, set())

    assert adopted == branch and error is None
    assert _git(origin, "rev-parse", f"refs/heads/{branch}") == tip
    assert not any(other_exec in line for line in ctx.logs)


def test_adopt_completed_execution_logs_superseded_branches_and_cleanup_summary_when_newest_adopted(flow_repos):
    host, _origin = flow_repos
    e2 = _commit_execution_with_summary(host, "E-2-CLA-CO5.5", "failure", push=True)
    e3 = _commit_execution_with_summary(host, "E-3-CLA-CO5.5", "success", push=True)
    e4 = _commit_execution_with_summary(host, "E-4-CLA-CO5.5", "success", push=True)
    ctx = _flow_context(host, execution_branch=None)

    adopted, error = _adopt_completed_execution(ctx, PLAN_PREFIX, {e2, e3, e4})

    assert adopted == e4 and error is None
    assert any(e2 in line and f"superseded by {e4}" in line for line in ctx.logs)
    assert any(e3 in line and f"superseded by {e4}" in line for line in ctx.logs)
    assert any(
        "superseded execution branches eligible for cleanup" in line and f"{e2}, {e3}" in line for line in ctx.logs
    )


def test_adopt_completed_execution_logs_superseded_branches_and_cleanup_summary_when_newest_failed(flow_repos):
    host, _origin = flow_repos
    e2 = _commit_execution_with_summary(host, "E-2-CLA-CO5.5", "failure", push=True)
    e3 = _commit_execution_with_summary(host, "E-3-CLA-CO5.5", "success", push=True)
    e4 = _commit_execution_with_summary(host, "E-4-CLA-CO5.5", "failure", push=True)
    ctx = _flow_context(host, execution_branch=None)

    adopted, error = _adopt_completed_execution(ctx, PLAN_PREFIX, {e2, e3, e4})

    assert adopted is None and error is None
    assert any(e2 in line and f"superseded by {e4}" in line for line in ctx.logs)
    assert any(e3 in line and f"superseded by {e4}" in line for line in ctx.logs)
    assert any(e4 in line and "non-completed status 'failure'" in line for line in ctx.logs)
    assert any(
        "superseded execution branches eligible for cleanup" in line and f"{e2}, {e3}" in line for line in ctx.logs
    )
