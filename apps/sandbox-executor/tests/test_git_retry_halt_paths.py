from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import git_object_retry
from sandbox_executor.entrypoint import execution_workspace, review_loop
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.review import loop_resolver_step
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.git import GitRepository, run_git
from sandbox_executor.git_object_retry import (
    BASELINE_WAIT_FLOOR_SECONDS,
    BASELINE_WAITS_SECONDS,
    EXTENDED_WAIT_LIMIT_SECONDS,
    RETRY_WAIT_LIMIT_SECONDS,
    RETRY_WAITS_SECONDS,
    WaitBudget,
    run_with_object_retry,
)
from sandbox_executor.resolver_result import read_container_resolver_result
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _git
from tests.flow.review.test_loop_state import _finding_row

OBJECT_ID = "ce013625030ba8dba906f756967f9e9ca394464a"
UNREADABLE_STDERR = (
    f"error: unable to open loose object {OBJECT_ID}: Permission denied\nfatal: unable to read {OBJECT_ID}\n"
)
FULL_WAIT_TEXT = f"waited {sum(RETRY_WAITS_SECONDS):g}s"
EXEC_BRANCH = "I-1-demo/P-1-demo/E-1-demo/_"
PLAN_BRANCH = "I-1-demo/P-1-demo/_"


@pytest.fixture(autouse=True)
def fresh_wait_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WaitBudget:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    budget = WaitBudget()
    monkeypatch.setattr(git_object_retry, "retry_wait_budget", budget)
    return budget


@pytest.fixture(autouse=True)
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(git_object_retry, "wait_before_retry", recorded.append)
    return recorded


def _seed_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "tracked.py").write_text("value = 1\n", encoding="utf-8")
    _git(repo, "add", "tracked.py")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", EXEC_BRANCH)
    _git(repo, "update-ref", f"refs/remotes/origin/{PLAN_BRANCH}", "HEAD")
    return repo, _git(repo, "rev-parse", "HEAD").strip()


def _resolver_args(repo: Path, findings_file: Path, result_file: Path) -> argparse.Namespace:
    return argparse.Namespace(
        target=EXEC_BRANCH,
        target_worktree=str(repo),
        findings_file=str(findings_file),
        result_file=str(result_file),
        iteration=1,
        dry_run=False,
        json=False,
        resolve=True,
        targeted_review_tests=False,
    )


def _write_findings(tmp_path: Path) -> tuple[Path, Path]:
    findings_file = tmp_path / "findings.json"
    result_file = tmp_path / "result.json"
    findings_file.write_text(
        json.dumps([{"id": "FIND-001", "severity": "important", "path": "tracked.py", "line": 1, "summary": "fix"}]),
        encoding="utf-8",
    )
    return findings_file, result_file


def _install_persistent_denial(
    monkeypatch: pytest.MonkeyPatch, should_deny: Callable[[list[str]], bool], stderr: str = UNREADABLE_STDERR
) -> None:
    real_run = subprocess.run

    def wrapped(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, list) and cmd[:1] == ["git"] and should_deny(cmd):
            return subprocess.CompletedProcess(cmd, 128, "", stderr)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", wrapped)


def _fake_agent_editing_repo(repo: Path) -> Callable[..., list[dict[str, Any]]]:
    def _run(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        (repo / "tracked.py").write_text("value = 99\n", encoding="utf-8")
        (repo / "added.py").write_text("created = True\n", encoding="utf-8")
        return [{"id": "FIND-001", "disposition": "applied", "rationale": "edited tracked.py and added added.py"}]

    return _run


def _assert_halt_names_object_wait_and_resumable(message: str) -> None:
    assert OBJECT_ID in message
    assert "waited " in message
    assert "resumable" in message


def test_failed_git_status_in_resolver_never_reads_as_no_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head = _seed_repo(tmp_path)
    findings_file, result_file = _write_findings(tmp_path)
    monkeypatch.setattr(review_loop, "_run_resolver_agent", _fake_agent_editing_repo(repo))
    monkeypatch.setattr(review_loop, "_verify_before_push", lambda *_a, **_kw: (True, True, None))
    _install_persistent_denial(monkeypatch, lambda cmd: "status" in cmd)

    with pytest.raises(SystemExit) as exc_info:
        args = _resolver_args(repo, findings_file, result_file)
        review_loop._run_resolver_mode(args, str(repo), EXEC_BRANCH, "a", "m")

    exit_code = int(exc_info.value.code or 0)
    assert exit_code != 0
    payload = json.loads(result_file.read_text(encoding="utf-8"))
    parsed = read_container_resolver_result(payload, exit_code, head)
    assert parsed.error is not None
    assert "produced no resolver result" not in parsed.error
    _assert_halt_names_object_wait_and_resumable(parsed.error)
    assert FULL_WAIT_TEXT in parsed.error
    assert _git(repo, "rev-parse", "HEAD").strip() == head
    assert (repo / "tracked.py").read_text(encoding="utf-8") == "value = 99\n"
    assert (repo / "added.py").read_text(encoding="utf-8") == "created = True\n"


def _is_the_status_read_that_looks_for_resolver_edits(command: list[str]) -> bool:
    return command[:3] == ["git", "status", "--porcelain"] and "." in command and "-z" not in command


@pytest.mark.parametrize("stderr", [UNREADABLE_STDERR, "fatal: index file corrupt\n"], ids=["denied", "corrupt"])
def test_a_failed_look_for_resolver_edits_is_reported_and_never_read_as_no_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stderr: str
) -> None:
    repo, head = _seed_repo(tmp_path)
    findings_file, result_file = _write_findings(tmp_path)
    monkeypatch.setattr(review_loop, "_run_resolver_agent", _fake_agent_editing_repo(repo))
    monkeypatch.setattr(review_loop, "_verify_before_push", lambda *_a, **_kw: (True, True, None))
    _install_persistent_denial(monkeypatch, _is_the_status_read_that_looks_for_resolver_edits, stderr)

    with pytest.raises(SystemExit) as exc_info:
        args = _resolver_args(repo, findings_file, result_file)
        review_loop._run_resolver_mode(args, str(repo), EXEC_BRANCH, "a", "m")

    exit_code = int(exc_info.value.code or 0)
    assert exit_code != 0
    parsed = read_container_resolver_result(json.loads(result_file.read_text(encoding="utf-8")), exit_code, head)
    assert "Resolver status failed" in str(parsed.error)
    assert stderr.splitlines()[-1] in str(parsed.error)
    assert _git(repo, "rev-parse", "HEAD").strip() == head
    assert (repo / "tracked.py").read_text(encoding="utf-8") == "value = 99\n"


def test_planner_lasting_denial_of_intent_tip_names_object_wait_and_resumable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _head = _seed_repo(tmp_path)
    monkeypatch.setattr(execution_workspace, "workspace_mounted", lambda _path: True)
    _install_persistent_denial(monkeypatch, lambda cmd: "rev-parse" in cmd and PLAN_BRANCH in " ".join(cmd))

    with pytest.raises(RuntimeError) as exc_info:
        execution_workspace.start_branch_from_host_fetch(
            GitRepository(str(repo)), str(repo), PLAN_BRANCH, "I-1-demo/P-2-demo/_"
        )

    message = str(exc_info.value)
    _assert_halt_names_object_wait_and_resumable(message)
    assert FULL_WAIT_TEXT in message


@pytest.mark.parametrize("denied_op", ["add", "status", "head_rev_parse"])
def test_resolver_lasting_denial_on_add_status_or_head_writes_structured_halt(
    denied_op: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head = _seed_repo(tmp_path)
    findings_file, result_file = _write_findings(tmp_path)
    monkeypatch.setattr(review_loop, "_run_resolver_agent", _fake_agent_editing_repo(repo))
    monkeypatch.setattr(review_loop, "_verify_before_push", lambda *_a, **_kw: (True, True, None))

    def should_deny(cmd: list[str]) -> bool:
        if denied_op == "add":
            return cmd[:2] == ["git", "add"]
        if denied_op == "status":
            return "status" in cmd
        return cmd[:3] == ["git", "rev-parse", "HEAD"]

    _install_persistent_denial(monkeypatch, should_deny)

    with pytest.raises(SystemExit) as exc_info:
        args = _resolver_args(repo, findings_file, result_file)
        review_loop._run_resolver_mode(args, str(repo), EXEC_BRANCH, "a", "m")

    exit_code = int(exc_info.value.code or 0)
    assert exit_code != 0
    payload = json.loads(result_file.read_text(encoding="utf-8"))
    parsed = read_container_resolver_result(payload, exit_code, head)
    assert parsed.error is not None
    assert "produced no resolver result" not in parsed.error
    _assert_halt_names_object_wait_and_resumable(parsed.error)
    assert FULL_WAIT_TEXT in parsed.error


def test_resolver_main_lasting_denial_on_head_preparation_preserves_halt_through_result_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head = _seed_repo(tmp_path)
    findings_file, result_file = _write_findings(tmp_path)
    argv = [
        "review_loop",
        "--resolve",
        "--target-worktree",
        str(repo),
        "--findings-file",
        str(findings_file),
        "--result-file",
        str(result_file),
        "--agent",
        "fake-agent",
        "--model",
        "fake-model",
        EXEC_BRANCH,
    ]
    monkeypatch.setattr(sys, "argv", argv)
    _install_persistent_denial(monkeypatch, lambda cmd: "rev-parse" in cmd and "HEAD^{commit}" in cmd)

    with pytest.raises(SystemExit) as exc_info:
        review_loop.main()

    exit_code = int(exc_info.value.code or 0)
    assert exit_code == 1
    payload = json.loads(result_file.read_text(encoding="utf-8"))
    parsed = read_container_resolver_result(payload, exit_code, head)
    assert parsed.error is not None
    assert "produced no resolver result" not in parsed.error
    _assert_halt_names_object_wait_and_resumable(parsed.error)
    assert FULL_WAIT_TEXT in parsed.error


def _drive_dispatch_with_persistent_denial(
    repo: Path,
    head: str,
    monkeypatch: pytest.MonkeyPatch,
    should_deny: Callable[[list[str]], bool],
    failing_cmd: list[str],
) -> _ReviewLoopState:
    _install_persistent_denial(monkeypatch, should_deny)

    def fake_resolver_pass(*_args: Any) -> ResolverOutcome:
        (repo / "tracked.py").write_text("value = 42\n", encoding="utf-8")
        (repo / "added.py").write_text("new_file = True\n", encoding="utf-8")
        res = run_git(failing_cmd, cwd=str(repo), check=False)
        return ResolverOutcome(head_sha=head, pushed=False, error=res.stderr)

    context = FlowContext(repo_dir=str(repo), execution_branch=EXEC_BRANCH)
    monkeypatch.setattr(loop_resolver_step, "_invoke_resolver_pass", fake_resolver_pass)
    monkeypatch.setattr(loop_resolver_step, "_record_rejected_attempt", lambda *_args: None)
    rt: Any = SimpleNamespace(
        resolver_enabled=True,
        effective_dry_run=False,
        repo_dir=str(repo),
        context=context,
        run_resolver_fn=None,
        ci_seams=None,
        exec_file="",
        review_target=EXEC_BRANCH,
    )
    state = _ReviewLoopState.create(1, 5, False)
    state.iteration = 1
    state.resolved_target = ReviewTarget(raw=EXEC_BRANCH, head_branch=EXEC_BRANCH, head_sha=head)
    assert loop_resolver_step._dispatch_and_apply(rt, state, [_finding_row()]) is None
    return state


def test_stopped_resolver_saves_tracked_and_new_edits_while_non_head_object_stays_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head = _seed_repo(tmp_path)
    state = _drive_dispatch_with_persistent_denial(
        repo, head, monkeypatch, lambda cmd: cmd[:2] == ["git", "show"], ["show", "HEAD"]
    )

    patches = list((repo / ".git" / "holon-resolver-partial").glob("iter-1-*.patch"))
    assert len(patches) == 1
    patch_path = str(patches[0])
    assert _git(repo, "status", "--porcelain", "--untracked-files=all").strip() == ""
    assert _git(repo, "rev-parse", "HEAD").strip() == head
    assert (repo / "tracked.py").read_text(encoding="utf-8") == "value = 1\n"
    assert not (repo / "added.py").exists()

    assert patch_path in state.resolver_error
    assert "git apply" in state.resolver_error
    _assert_halt_names_object_wait_and_resumable(state.resolver_error)
    assert FULL_WAIT_TEXT in state.resolver_error

    _git(repo, "apply", patch_path)
    assert (repo / "tracked.py").read_text(encoding="utf-8") == "value = 42\n"
    assert (repo / "added.py").read_text(encoding="utf-8") == "new_file = True\n"


def test_unreadable_head_tree_leaves_edits_in_worktree_and_names_worktree_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head = _seed_repo(tmp_path)
    state = _drive_dispatch_with_persistent_denial(
        repo,
        head,
        monkeypatch,
        lambda cmd: any(sub in cmd for sub in ("status", "read-tree", "ls-tree")),
        ["ls-tree", "HEAD"],
    )

    partial_dir = repo / ".git" / "holon-resolver-partial"
    assert not list(partial_dir.glob("*.patch")) if partial_dir.exists() else True
    assert (repo / "tracked.py").read_text(encoding="utf-8") == "value = 42\n"
    assert (repo / "added.py").read_text(encoding="utf-8") == "new_file = True\n"
    assert "edits are still in the worktree" in state.resolver_error
    assert str(repo) in state.resolver_error
    _assert_halt_names_object_wait_and_resumable(state.resolver_error)


def test_later_denial_in_same_process_still_waits_baseline_floor_and_recovers_within_cap(
    fresh_wait_budget: WaitBudget, waits: list[float]
) -> None:
    denied = subprocess.CompletedProcess(["git", "log", "-1"], 128, "", UNREADABLE_STDERR)
    for _ in range(3):
        run_with_object_retry(["git", "log", "-1"], lambda: denied)
    assert fresh_wait_budget.extended_spent_seconds == EXTENDED_WAIT_LIMIT_SECONDS
    waits.clear()

    attempts = 0

    def recover_on_fourth() -> subprocess.CompletedProcess[str]:
        nonlocal attempts
        attempts += 1
        if attempts <= len(BASELINE_WAITS_SECONDS):
            return denied
        return subprocess.CompletedProcess(["git", "log", "-1"], 0, "ok\n", "")

    recovered = run_with_object_retry(["git", "log", "-1"], recover_on_fourth)
    assert recovered.outcome.returncode == 0
    assert waits == list(BASELINE_WAITS_SECONDS)
    assert sum(waits) == BASELINE_WAIT_FLOOR_SECONDS

    for _ in range(30):
        run_with_object_retry(["git", "log", "-1"], lambda: denied)
    assert fresh_wait_budget.spent_seconds <= RETRY_WAIT_LIMIT_SECONDS
