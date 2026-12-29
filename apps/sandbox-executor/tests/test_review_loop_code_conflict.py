from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import acceptance_request
from sandbox_executor.entrypoint import acceptance_check, review_loop, review_loop_resolver
from sandbox_executor.flow import ConflictResolutionError
from sandbox_executor.turns import TurnResult

from tests.flow.helpers import _git
from tests.flow.sync_boundary_repos import APP, CODE_BASE, FLOW_CODE, LEDGER, TARGET_CODE, sync_work
from tests.git_global_isolation import isolate_git_global_config
from tests.ledger_conflict_repos import FLOW_BRANCH
from tests.review_loop_stubs import _CallSpy

CRITERION = "Change `src/app.py`"
FINDING = {"id": "F-001-1", "severity": "important", "path": APP, "line": 1, "summary": "wrong value"}
APPROVED = {"consensus": {"approved": True, "score": 1.0, "status": "approved"}, "ensemble_verdict": "APPROVED"}


class _FakeRunner:
    def build_command(self, prompt: str, model: str) -> list[str]:
        return ["fake-runner", "--model", model, prompt]


@dataclass
class ReviewContainer:
    monkeypatch: pytest.MonkeyPatch
    work: Path
    directory: Path
    ensemble: _CallSpy
    turns: list[list[str]] = field(default_factory=list)

    @property
    def result_file(self) -> Path:
        return self.directory / "result.json"

    @property
    def head(self) -> str:
        return _git(self.work, "rev-parse", "HEAD")

    @property
    def merge_in_progress(self) -> bool:
        return (self.work / ".git" / "MERGE_HEAD").exists() or bool(_git(self.work, "ls-files", "--unmerged"))

    def take_turn(self, cmd: list[str], cwd: str | None = None, **_kwargs: object) -> TurnResult:
        self.turns.append(cmd)
        verdict = {"criterion": CRITERION, "verdict": "met", "reason": "the diff shows it"}
        reply = self.work / acceptance_check.REPLY_RELATIVE_PATH
        reply.parent.mkdir(parents=True, exist_ok=True)
        reply.write_text(json.dumps({"head_sha": self.head, "criteria": [verdict]}), encoding="utf-8")
        return TurnResult(returncode=0)

    def written(self, name: str, payload: dict[str, Any]) -> Path:
        path = self.directory / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def mode_flags(self, mode: str) -> list[str]:
        if mode == "resolve":
            return ["--resolve", f"--findings-file={self.written('findings.json', {'findings': [FINDING]})}"]
        if mode == "acceptance":
            request = acceptance_request((CRITERION,), "diff --git a/x b/x\n", self.head)
            return ["--acceptance-check", f"--acceptance-request-file={self.written('request.json', request)}"]
        return ["--skip-post"]

    def run(self, *flags: str) -> None:
        argv = ["review_loop", FLOW_BRANCH, "--agent=fake-agent", "--model=fake-model"]
        self.monkeypatch.setattr(sys, "argv", [*argv, f"--target-worktree={self.work}", *flags])
        review_loop.main()


@pytest.fixture
def container(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> ReviewContainer:
    isolate_git_global_config(monkeypatch, tmp_path / "git-config")
    work = sync_work(tmp_path_factory, tmp_path, (TARGET_CODE, FLOW_CODE), CODE_BASE)
    started = ReviewContainer(monkeypatch, work, tmp_path, _CallSpy(return_value=APPROVED))
    monkeypatch.setattr(review_loop, "run_review_loop", started.ensemble)
    monkeypatch.setattr(review_loop_resolver, "get_runner", lambda *_args, **_kwargs: _FakeRunner())
    monkeypatch.setattr(review_loop_resolver, "run_turn", started.take_turn)
    return started


@pytest.mark.parametrize("mode", ["ensemble", "resolve", "acceptance"])
def test_a_mode_started_by_the_host_runs_despite_a_predicted_code_conflict(
    mode: str, container: ReviewContainer, caplog: pytest.LogCaptureFixture
) -> None:
    head = container.head

    with pytest.raises(SystemExit), caplog.at_level("WARNING"):
        container.run(*container.mode_flags(mode), f"--result-file={container.result_file}")

    started = container.ensemble.call_count if mode == "ensemble" else len(container.turns)
    assert started >= 1
    assert container.result_file.is_file()
    assert f"Unresolvable code conflicts detected in stage 'review': {APP}" in caplog.text
    assert "the target sync of the host settles the conflict" in caplog.text
    assert not container.merge_in_progress
    assert container.head == head


def test_without_a_result_file_a_predicted_code_conflict_ends_the_run(container: ReviewContainer) -> None:
    with pytest.raises(ConflictResolutionError, match=f"Unresolvable code conflicts .*: {APP}"):
        container.run()

    assert container.ensemble.call_count == 0


def test_an_unmerged_file_ends_the_run_despite_a_result_file(container: ReviewContainer) -> None:
    merge = ["git", "merge", "--no-commit", "origin/main"]
    subprocess.run(merge, cwd=container.work, capture_output=True, check=False)
    assert container.merge_in_progress

    with pytest.raises(ConflictResolutionError, match=f"Unresolvable code conflicts .*: {APP}"):
        container.run(f"--result-file={container.result_file}")

    assert container.ensemble.call_count == 0


def test_conflict_markers_in_a_ledger_end_the_run_despite_a_result_file(container: ReviewContainer) -> None:
    markers = '<<<<<<< HEAD\n{"execution_id": "E-1"}\n=======\n{"execution_id": "E-2"}\n>>>>>>> main\n'
    (container.work / LEDGER).write_text(markers, encoding="utf-8")

    with pytest.raises(ConflictResolutionError, match="conflict markers"):
        container.run(f"--result-file={container.result_file}")

    assert container.ensemble.call_count == 0
