import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor.entrypoint import executor
from sandbox_executor.entrypoint.executor import seams, sync_and_reconcile_pre_push

from tests.executor_fixtures import (
    _agent_turns_use_run_cmd,  # noqa: F401
    _remote_git_cmds,
    _workspace_is_mounted,  # noqa: F401
)
from tests.process_helpers import checked_git


@pytest.fixture
def pre_push_repo(tmp_path: Path) -> SimpleNamespace:
    root = str(tmp_path)
    remote_dir = os.path.join(root, "remote.git")
    work_dir = os.path.join(root, "work")

    subprocess.run(["git", "init", "--bare", "-b", "main", remote_dir], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main", work_dir], check=True, capture_output=True)

    checked_git(work_dir, "config", "user.email", "test@holon.com")
    checked_git(work_dir, "config", "user.name", "Test User")
    ledger_dir = os.path.join(work_dir, "holon-knowledge", "ledger")
    os.makedirs(ledger_dir, exist_ok=True)
    exec_file = os.path.join(ledger_dir, "executions.jsonl")
    with open(exec_file, "w", encoding="utf-8") as f:
        f.write(json.dumps({"execution_id": "E-base", "created_at": "2026-10-06T09:00:00Z"}) + "\n")
    checked_git(work_dir, "add", "-A")
    checked_git(work_dir, "commit", "-m", "initial commit")
    checked_git(work_dir, "remote", "add", "origin", remote_dir)
    checked_git(work_dir, "push", "-u", "origin", "main")
    return SimpleNamespace(root=root, remote_dir=remote_dir, work_dir=work_dir)


def test_pre_push_sync_reconciles_ledger_only_conflicts(pre_push_repo: SimpleNamespace) -> None:
    checked_git(pre_push_repo.work_dir, "checkout", "-b", "feature")
    ledger_file = os.path.join(pre_push_repo.work_dir, "holon-knowledge", "ledger", "executions.jsonl")
    with open(ledger_file, "a", encoding="utf-8") as f:
        f.write(json.dumps({"execution_id": "E-feature", "created_at": "2026-10-06T10:00:00Z"}) + "\n")
    checked_git(pre_push_repo.work_dir, "commit", "-am", "feature commit")

    peer_dir = os.path.join(pre_push_repo.root, "peer")
    subprocess.run(["git", "clone", pre_push_repo.remote_dir, peer_dir], check=True, capture_output=True)
    checked_git(peer_dir, "config", "user.email", "peer@holon.com")
    checked_git(peer_dir, "config", "user.name", "Peer User")
    peer_ledger = os.path.join(peer_dir, "holon-knowledge", "ledger", "executions.jsonl")
    with open(peer_ledger, "a", encoding="utf-8") as f:
        f.write(json.dumps({"execution_id": "E-remote", "created_at": "2026-10-06T09:30:00Z"}) + "\n")
    checked_git(peer_dir, "commit", "-am", "peer commit")
    checked_git(peer_dir, "push", "origin", "main")
    checked_git(pre_push_repo.work_dir, "fetch", "-q", "origin")

    success, msg = sync_and_reconcile_pre_push(pre_push_repo.work_dir, target_branch="main")
    assert success, f"Pre-push sync failed: {msg}"
    assert "Successfully reconciled" in msg

    with open(ledger_file, encoding="utf-8") as f:
        rows = [json.loads(line) for line in f if line.strip()]
    assert len(rows) == 3
    assert rows[0]["execution_id"] == "E-base"
    assert rows[1]["execution_id"] == "E-remote"
    assert rows[2]["execution_id"] == "E-feature"


def test_pre_push_sync_aborts_loudly_on_non_ledger_conflict(pre_push_repo: SimpleNamespace) -> None:
    checked_git(pre_push_repo.work_dir, "checkout", "-b", "feature-conflict")
    code_file = os.path.join(pre_push_repo.work_dir, "code.py")
    with open(code_file, "w", encoding="utf-8") as f:
        f.write("x = 1\n")
    checked_git(pre_push_repo.work_dir, "add", "code.py")
    checked_git(pre_push_repo.work_dir, "commit", "-m", "feature code")

    peer_dir = os.path.join(pre_push_repo.root, "peer2")
    subprocess.run(["git", "clone", pre_push_repo.remote_dir, peer_dir], check=True, capture_output=True)
    checked_git(peer_dir, "config", "user.email", "peer@holon.com")
    checked_git(peer_dir, "config", "user.name", "Peer User")
    peer_code = os.path.join(peer_dir, "code.py")
    with open(peer_code, "w", encoding="utf-8") as f:
        f.write("x = 2\n")
    checked_git(peer_dir, "add", "code.py")
    checked_git(peer_dir, "commit", "-m", "peer conflicting code")
    checked_git(peer_dir, "push", "origin", "main")
    checked_git(pre_push_repo.work_dir, "fetch", "-q", "origin")

    success, msg = sync_and_reconcile_pre_push(pre_push_repo.work_dir, target_branch="main")
    assert not success
    assert "Non-ledger merge conflicts detected" in msg

    status = checked_git(pre_push_repo.work_dir, "status", "--porcelain")
    assert status == ""


def test_pre_push_sync_without_a_fetched_target_ref_is_a_no_op(pre_push_repo: SimpleNamespace) -> None:
    checked_git(pre_push_repo.work_dir, "remote", "remove", "origin")
    success, msg = sync_and_reconcile_pre_push(pre_push_repo.work_dir, target_branch="main")
    assert success
    assert msg == "Remote branch origin/main not found"


def test_pre_push_sync_never_contacts_the_remote(
    pre_push_repo: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    peer_dir = os.path.join(pre_push_repo.root, "peer-unfetched")
    subprocess.run(["git", "clone", pre_push_repo.remote_dir, peer_dir], check=True, capture_output=True)
    checked_git(peer_dir, "config", "user.email", "peer@holon.com")
    checked_git(peer_dir, "config", "user.name", "Peer User")
    checked_git(peer_dir, "commit", "--allow-empty", "-m", "peer")
    checked_git(peer_dir, "push", "origin", "main")
    commands: list[list[str]] = []
    real_run_cmd = executor.run_cmd

    def recording(args, **kwargs):
        commands.append(list(args))
        return real_run_cmd(args, **kwargs)

    monkeypatch.setattr(seams, "run_cmd", recording)
    success, msg = sync_and_reconcile_pre_push(pre_push_repo.work_dir, target_branch="main")
    assert success, msg
    assert "up to date" in msg
    assert _remote_git_cmds(commands) == []


def test_pre_push_sync_multi_ledger_conflicts(pre_push_repo: SimpleNamespace) -> None:
    checked_git(pre_push_repo.work_dir, "checkout", "-b", "feature-multi")
    ledger_dir = os.path.join(pre_push_repo.work_dir, "holon-knowledge", "ledger")
    plan_file = os.path.join(ledger_dir, "plans.jsonl")
    exec_file = os.path.join(ledger_dir, "executions.jsonl")

    with open(plan_file, "a", encoding="utf-8") as f:
        f.write(json.dumps({"plan_id": "P-feat", "created_at": "2026-10-06T10:00:00Z"}) + "\n")
    with open(exec_file, "a", encoding="utf-8") as f:
        f.write(json.dumps({"execution_id": "E-feat", "created_at": "2026-10-06T10:05:00Z"}) + "\n")
    checked_git(pre_push_repo.work_dir, "add", "-A")
    checked_git(pre_push_repo.work_dir, "commit", "-m", "feature multi ledger")

    peer_dir = os.path.join(pre_push_repo.root, "peer-multi")
    subprocess.run(["git", "clone", pre_push_repo.remote_dir, peer_dir], check=True, capture_output=True)
    checked_git(peer_dir, "config", "user.email", "peer@holon.com")
    checked_git(peer_dir, "config", "user.name", "Peer User")
    peer_ledger_dir = os.path.join(peer_dir, "holon-knowledge", "ledger")
    peer_plan_file = os.path.join(peer_ledger_dir, "plans.jsonl")
    peer_exec_file = os.path.join(peer_ledger_dir, "executions.jsonl")

    with open(peer_plan_file, "a", encoding="utf-8") as f:
        f.write(json.dumps({"plan_id": "P-peer", "created_at": "2026-10-06T09:30:00Z"}) + "\n")
    with open(peer_exec_file, "a", encoding="utf-8") as f:
        f.write(json.dumps({"execution_id": "E-peer", "created_at": "2026-10-06T09:35:00Z"}) + "\n")
    checked_git(peer_dir, "add", "-A")
    checked_git(peer_dir, "commit", "-m", "peer multi ledger")
    checked_git(peer_dir, "push", "origin", "main")
    checked_git(pre_push_repo.work_dir, "fetch", "-q", "origin")

    success, msg = sync_and_reconcile_pre_push(pre_push_repo.work_dir, target_branch="main")
    assert success, f"Pre-push sync failed: {msg}"

    with open(plan_file, encoding="utf-8") as f:
        p_rows = [json.loads(line) for line in f if line.strip()]
    assert len(p_rows) == 2
    assert p_rows[0]["plan_id"] == "P-peer"
    assert p_rows[1]["plan_id"] == "P-feat"

    with open(exec_file, encoding="utf-8") as f:
        e_rows = [json.loads(line) for line in f if line.strip()]
    assert len(e_rows) == 3


def test_pre_push_sync_recognizes_expanded_unmerged_prefixes(
    pre_push_repo: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = (
        ("remote get-url", 0, "origin"),
        ("rev-parse --verify origin/main", 0, "origin/main"),
        ("rev-parse origin/main", 0, "tip123"),
        ("merge-base HEAD origin/main", 0, "base123"),
        ("merge origin/main", 1, "CONFLICT"),
        ("diff --name-only --diff-filter=U", 0, ""),
        ("status --porcelain", 0, "AU non_ledger_conflict.txt\n"),
        ("merge --abort", 0, ""),
        ("rev-parse", 0, "head123"),
        ("symbolic-ref", 0, "feature"),
    )

    commands: list[str] = []

    def fake_run_cmd(args, **_kwargs):
        cmd_str = " ".join(args)
        commands.append(cmd_str)
        if "MERGE_HEAD" in cmd_str and not any("merge origin/main" in command for command in commands):
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        for pattern, returncode, stdout in responses:
            if pattern in cmd_str:
                return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(seams, "run_cmd", fake_run_cmd)
    success, msg = sync_and_reconcile_pre_push(pre_push_repo.work_dir, target_branch="main")
    assert not success
    assert "Non-ledger merge conflicts detected" in msg
    assert "non_ledger_conflict.txt" in msg
