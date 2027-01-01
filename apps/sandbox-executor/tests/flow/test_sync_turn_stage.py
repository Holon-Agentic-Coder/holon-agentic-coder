from __future__ import annotations

import io
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint import conflict_resolver, conflict_resolver_verify
from sandbox_executor.flow import host_remote
from sandbox_executor.flow.conflict_resolver_role import _ConflictCodeResolver
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.target_sync import sync_with_target
from sandbox_executor.flow.target_sync_result import SyncBoundary, SyncRequest
from sandbox_executor.flow_observability import DEFAULT_LOG_RELPATH, NOT_MEASURED, read_observability_rows
from sandbox_executor.turn_identity import RESOLVER_MERGE_CONFLICT
from sandbox_executor.turns import TurnConfig, run_turn

from tests.flow_repo_templates import FlowCommit, flow_history_copy
from tests.ledger_conflict_repos import FLOW_BRANCH

LEDGER = "holon-knowledge/ledger/executions.jsonl"
APP = "src/app.py"
BASE_FILES = {
    LEDGER: json.dumps({"execution_id": "E-base"}) + "\n",
    APP: "x = 0\n",
    ".gitignore": "tmp/\n",
}
APP_CONFLICT = (FlowCommit("main", {APP: "y = 2\n"}, "target"), FlowCommit(FLOW_BRANCH, {APP: "x = 1\n"}, "flow"))


class _FakeProcess:
    def __init__(self, returncode: int = 0) -> None:
        self.stdout = io.BytesIO(b"")
        self.stderr = io.BytesIO(b"")
        self.returncode: int | None = returncode
        self.pid = 4321

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode if self.returncode is not None else 0


class _StubRunner:
    def build_command(self, prompt: str, model: str) -> list[str]:
        return ["claude", "--model", model, prompt]


def _install_conflict_agent(monkeypatch: pytest.MonkeyPatch, on_turn: Callable[[Path], int]) -> None:
    real_run_turn = run_turn

    def wrapped(cmd: Any, *, config: TurnConfig | None = None, **kwargs: Any) -> Any:
        work = Path(kwargs["cwd"])
        code = on_turn(work)
        kwargs.setdefault("popen_factory", lambda *_a, **_kw: _FakeProcess(returncode=code))
        kwargs.setdefault("tool_sampler", None)
        kwargs.setdefault("child_lister", None)
        return real_run_turn(cmd, config=config, **kwargs)

    monkeypatch.setattr(conflict_resolver, "get_runner", lambda _name: _StubRunner())
    monkeypatch.setattr(conflict_resolver, "run_turn", wrapped)
    monkeypatch.setattr(
        conflict_resolver,
        "verify_resolution",
        lambda *_a, **_kw: conflict_resolver_verify.Verdict(conflict_resolver_verify.RESOLVED, reason="ok"),
    )


def _in_process_dispatcher(role: str, runner: str, model: str, positional_args: list[str], **kwargs: Any) -> int:
    assert role == "conflict-resolver"
    transport = kwargs["result_file"]
    work = kwargs["target_worktree"]
    return conflict_resolver.main([transport, runner, model, f"--result-file={transport}", f"--workspace={work}"])


@pytest.fixture
def _capture_push(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    pushed: list[str] = []
    real = host_remote.push_commit
    monkeypatch.setattr(
        "sandbox_executor.flow.target_sync_merge.push_commit",
        lambda worktree, sha, branch: pushed.append(sha) or real(worktree, sha, branch),
    )
    return pushed


def _sync_for_stage(work: Path, stage: str) -> Any:
    context = FlowContext(
        target_worktree=str(work),
        agent="claude-agent",
        model="claude-opus-5-5",
        intent_data={"intent_id": "I-1"},
        plan_branch="I-1-x/P-2-y/_",
        dispatcher=_in_process_dispatcher,
        token_reduce=False,
    )
    request = SyncRequest(
        str(work),
        FLOW_BRANCH,
        "main",
        stage,
        SyncBoundary.STAGE_START,
        str(work / LEDGER),
        "E-3-z",
        code_resolver=_ConflictCodeResolver(context),
    )
    return sync_with_target(request)


@pytest.mark.parametrize("stage", ["plan", "execute", "review", "calibrate"])
def test_sync_conflict_resolver_records_sync_stage_and_kind(
    tmp_path_factory: pytest.TempPathFactory,
    tmp_path: Path,
    _capture_push: list[str],
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    conflict_worktree = flow_history_copy(tmp_path_factory, tmp_path, BASE_FILES, APP_CONFLICT).work

    def resolve_app(work: Path) -> int:
        (work / APP).write_text("x = 1\ny = 2\n", encoding="utf-8")
        return 0

    _install_conflict_agent(monkeypatch, resolve_app)
    result = _sync_for_stage(conflict_worktree, stage)
    assert result.status == "merged"
    rows = read_observability_rows(conflict_worktree / DEFAULT_LOG_RELPATH)
    assert [(r["stage"], r["turn_kind"]) for r in rows] == [(stage, RESOLVER_MERGE_CONFLICT)]


def test_sync_conflict_resolver_keeps_stage_across_tier_retry(
    tmp_path_factory: pytest.TempPathFactory,
    tmp_path: Path,
    _capture_push: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conflict_worktree = flow_history_copy(tmp_path_factory, tmp_path, BASE_FILES, APP_CONFLICT).work
    attempts = 0

    def fail_then_resolve(work: Path) -> int:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return 1
        (work / APP).write_text("x = 1\ny = 2\n", encoding="utf-8")
        return 0

    _install_conflict_agent(monkeypatch, fail_then_resolve)
    result = _sync_for_stage(conflict_worktree, "review")
    assert result.status == "merged" and result.attempts == 2
    rows = read_observability_rows(conflict_worktree / DEFAULT_LOG_RELPATH)
    assert [(r["stage"], r["turn_kind"]) for r in rows] == [
        ("review", RESOLVER_MERGE_CONFLICT),
        ("review", RESOLVER_MERGE_CONFLICT),
    ]


def test_conflict_resolver_omitted_stage_records_not_measured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work = tmp_path / "work"
    (work / "src").mkdir(parents=True)
    (work / APP).write_text("<<<<<<< HEAD\nx = 1\n=======\ny = 2\n>>>>>>> main\n", encoding="utf-8")

    def resolve_app(repo: Path) -> int:
        (repo / APP).write_text("x = 1\ny = 2\n", encoding="utf-8")
        return 0

    _install_conflict_agent(monkeypatch, resolve_app)
    transport = tmp_path / "input.json"
    transport.write_text(json.dumps({"paths": [APP], "tier": "claude-haiku-4-5"}), encoding="utf-8")
    exit_code = conflict_resolver.main(
        [str(transport), "claude-agent", "claude-haiku-4-5", f"--result-file={transport}", f"--workspace={work}"]
    )
    assert exit_code == 0
    rows = read_observability_rows(work / DEFAULT_LOG_RELPATH)
    assert [(r["stage"], r["turn_kind"]) for r in rows] == [(NOT_MEASURED, RESOLVER_MERGE_CONFLICT)]
