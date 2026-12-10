"""Hermetic tests verifying Stage 3 partial-work and completion commits exclude proxy wire logs and cache databases."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from sandbox_executor.budgets import BudgetBreach
from sandbox_executor.entrypoint import executor
from sandbox_executor.entrypoint.executor import seams
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.partial_salvage import _status_paths, salvage_leftovers
from sandbox_executor.turns import TurnResult

from tests.executor_fixtures import (
    VALID_NOTES,
    _agent_turns_use_run_cmd,  # noqa: F401  (autouse fixture)
    _workspace_is_mounted,  # noqa: F401  (autouse fixture)
)
from tests.test_repository_hygiene import LOCAL_NOTES_DIR


def _write_scratch_tree(workspace: str | Path) -> list[str]:
    """Create untracked wire logs and a cache SQLite database inside ``workspace`` and return their relative paths."""
    root = Path(workspace)
    legacy_wire = root / LOCAL_NOTES_DIR / "mitm_wire_logs" / "wire_log_001.json"
    legacy_cache = root / LOCAL_NOTES_DIR / "cache" / "coherence.db"
    top_wire = root / "mitm_wire_logs" / "wire_log_002.json"
    top_cache = root / "cache" / "cache.sqlite3"
    for target, payload in (
        (legacy_wire, '{"request": "full prompt", "response": "full completion"}\n'),
        (legacy_cache, "sqlite-payload\n"),
        (top_wire, '{"request": "second prompt"}\n'),
        (top_cache, "sqlite3-payload\n"),
    ):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(payload, encoding="utf-8")
    return [
        f"{LOCAL_NOTES_DIR}/mitm_wire_logs/wire_log_001.json",
        f"{LOCAL_NOTES_DIR}/cache/coherence.db",
        "mitm_wire_logs/wire_log_002.json",
        "cache/cache.sqlite3",
    ]


PLAN_BRANCH = "I-456/P-123/_"


class _FakeRunner:
    def validate(self) -> None:
        return None

    def get_version(self) -> str:
        return "1.0.0"

    def build_cmd(self, _model: str, _pf: object, _inf: object, prompt: str) -> list[str]:
        return ["agy", prompt]


class _ScratchHarness:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.root = str(tmp_path)
        self.bare = os.path.join(self.root, "origin.git")
        self.seed = os.path.join(self.root, "seed")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.bare], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", self.seed], check=True)
        for key, val in (("user.email", "t@holon.com"), ("user.name", "T"), ("commit.gpgsign", "false")):
            self.git(self.seed, "config", key, val)
        files = {
            "src/codebase.py": "def app(): pass\n",
            "holon-knowledge/ledger/plans.jsonl": json.dumps(
                {"plan_id": "P-123", "intent_branch": "I-456/_", "entropy": 2.0, "entropy_budget": 5.0}
            )
            + "\n",
            "holon-knowledge/ledger/intents.jsonl": json.dumps({"branch": "I-456/_", "slug": "intent-456"}) + "\n",
        }
        for rel, content in files.items():
            full = os.path.join(self.seed, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as f:
                f.write(content)
        self.git(self.seed, "add", "-A")
        self.git(self.seed, "commit", "-q", "-m", "plan")
        self.git(self.seed, "push", "-q", self.bare, f"HEAD:refs/heads/{PLAN_BRANCH}")
        self.plan_tip = self.git(self.seed, "rev-parse", "HEAD").strip()
        self.runs = 0
        self.workspace = ""

    @staticmethod
    def git(cwd: str, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

    def run_executor(self, first_turn, *, breach=None, returncode: int = 0) -> tuple[int, str, str]:
        self.runs += 1
        workspace = os.path.join(self.root, f"workspace-{self.runs}")
        self.git(self.root, "clone", "-q", "--branch", PLAN_BRANCH, self.bare, workspace)
        self.workspace = workspace

        def fake_run_turn(_cmd, **kwargs):
            first_turn(workspace, kwargs["watch_path"])
            return TurnResult(returncode=returncode, breach=breach)

        runner = _FakeRunner()
        real_time = time.time
        stdout, stderr = io.StringIO(), io.StringIO()
        code = 0
        self.monkeypatch.setenv("HOLON_TARGET_WORKTREE", workspace)
        self.monkeypatch.setattr(seams, "run_turn", fake_run_turn)
        self.monkeypatch.setattr(seams, "get_runner", lambda *_args, **_kwargs: runner)
        self.monkeypatch.setattr(time, "time", lambda: real_time() + 1000 * self.runs)
        self.monkeypatch.setattr(sys, "argv", ["executor.py", PLAN_BRANCH, "antigravity-agent", "gemini-3.5-flash"])
        self.monkeypatch.setattr(sys, "stderr", stderr)
        with contextlib.redirect_stdout(stdout):
            try:
                executor.main()
            except SystemExit as exc:
                code = exc.code
        return code, stdout.getvalue(), stderr.getvalue()

    def exec_branch(self) -> str:
        out = self.git(self.workspace, "for-each-ref", "--format=%(refname:short)", "refs/heads/I-456/P-123/")
        branches = sorted(b for b in out.split() if "/E-" in b)
        assert len(branches) == 1
        return branches[0]


@pytest.fixture
def scratch_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _ScratchHarness:
    return _ScratchHarness(tmp_path, monkeypatch)


def test_completion_commit_excludes_untracked_sidecar_scratch_and_logs_skipped_paths(
    scratch_harness: _ScratchHarness,
) -> None:
    scratch_paths: list[str] = []

    def turn(workspace: str, notes_path: str) -> None:
        with open(os.path.join(workspace, "src/codebase.py"), "a", encoding="utf-8") as f:
            f.write("def feature(): return 42\n")
        scratch_paths.extend(_write_scratch_tree(workspace))
        os.makedirs(os.path.dirname(notes_path), exist_ok=True)
        with open(notes_path, "w", encoding="utf-8") as f:
            f.write(VALID_NOTES)

    code, _stdout, stderr = scratch_harness.run_executor(turn, returncode=0)
    assert code == 0, stderr
    branch = scratch_harness.exec_branch()
    committed_tree = set(
        scratch_harness.git(scratch_harness.workspace, "ls-tree", "-r", "--name-only", branch).splitlines()
    )
    assert "src/codebase.py" in committed_tree
    for scratch in scratch_paths:
        assert scratch not in committed_tree
        assert scratch in stderr
    assert "Skipping sidecar scratch path(s) from Stage 3 commit:" in stderr


def test_completion_commit_does_not_readd_scratch_after_agent_removed_earlier_commit(
    scratch_harness: _ScratchHarness,
) -> None:
    scratch_paths: list[str] = []

    def turn(workspace: str, notes_path: str) -> None:
        with open(os.path.join(workspace, "src/codebase.py"), "a", encoding="utf-8") as f:
            f.write("def step_one(): return 1\n")
        scratch_harness.git(workspace, "add", "src/codebase.py")
        scratch_harness.git(workspace, "commit", "-q", "-m", "Step 1")
        scratch_paths.extend(_write_scratch_tree(workspace))
        os.makedirs(os.path.dirname(notes_path), exist_ok=True)
        with open(notes_path, "w", encoding="utf-8") as f:
            f.write(VALID_NOTES)

    code, _stdout, stderr = scratch_harness.run_executor(turn, returncode=0)
    assert code == 0, stderr
    branch = scratch_harness.exec_branch()
    committed_tree = set(
        scratch_harness.git(scratch_harness.workspace, "ls-tree", "-r", "--name-only", branch).splitlines()
    )
    for scratch in scratch_paths:
        assert scratch not in committed_tree
        assert scratch in stderr


def test_failed_run_partial_work_commit_excludes_sidecar_scratch_and_logs_skipped_paths(
    scratch_harness: _ScratchHarness,
) -> None:
    scratch_paths: list[str] = []

    def turn(workspace: str, notes_path: str) -> None:
        with open(os.path.join(workspace, "src/codebase.py"), "a", encoding="utf-8") as f:
            f.write("def partial_feature(): return 0\n")
        scratch_paths.extend(_write_scratch_tree(workspace))
        os.makedirs(os.path.dirname(notes_path), exist_ok=True)
        with open(notes_path, "w", encoding="utf-8") as f:
            f.write(VALID_NOTES)

    code, _stdout, stderr = scratch_harness.run_executor(
        turn, breach=BudgetBreach("execute", "stage", 2700, 2700), returncode=-15
    )
    assert code == 1
    branch = scratch_harness.exec_branch()
    partial_commit = f"{branch}~1"
    partial_files = set(
        scratch_harness.git(scratch_harness.workspace, "show", "--name-only", "--format=", partial_commit).splitlines()
    )
    assert partial_files == {"src/codebase.py"}
    committed_tree = set(
        scratch_harness.git(scratch_harness.workspace, "ls-tree", "-r", "--name-only", branch).splitlines()
    )
    for scratch in scratch_paths:
        assert scratch not in committed_tree
        assert scratch in stderr
    assert "Skipping sidecar scratch path(s) from Stage 3 commit:" in stderr


def test_host_interrupted_salvage_with_only_scratch_files_makes_no_commit_and_logs_skipped(
    scratch_harness: _ScratchHarness,
) -> None:
    workspace = os.path.join(scratch_harness.root, "workspace-host-salvage")
    scratch_harness.git(scratch_harness.root, "clone", "-q", "--branch", PLAN_BRANCH, scratch_harness.bare, workspace)
    for key, val in (("user.email", "t@holon.com"), ("user.name", "T"), ("commit.gpgsign", "false")):
        scratch_harness.git(workspace, "config", key, val)
    exec_branch = "I-456/P-123/E-999-ANA-G4A/_"
    scratch_harness.git(workspace, "checkout", "-q", "-b", exec_branch)
    head_before = scratch_harness.git(workspace, "rev-parse", "HEAD").strip()

    scratch_paths = _write_scratch_tree(workspace)
    assert _status_paths(workspace)[0] == []

    ctx = FlowContext(
        repo_dir=workspace,
        plan_branch=PLAN_BRANCH,
        intent_data={"slug": "intent-456"},
        agent="antigravity-agent",
        model="gemini-4-argon",
    )
    result = salvage_leftovers(ctx, "I-456/P-123")
    assert result.sha is None
    assert scratch_harness.git(workspace, "rev-parse", "HEAD").strip() == head_before
    joined_logs = "\n".join(ctx.logs)
    for scratch in scratch_paths:
        assert scratch in joined_logs
