from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import workspace_mount
from sandbox_executor.acceptance_contract import ACCEPTANCE_RECORD_KEY, MET
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.review import ensemble, loop_iteration
from sandbox_executor.flow.review import loop as review_loop_mod
from sandbox_executor.flow.review.acceptance_check import ACCEPTANCE_FAILURE_KEY
from sandbox_executor.flow.review.approval_fingerprint import approval_fingerprint_of
from sandbox_executor.flow.review.loop import _run_engine_review_loop, run_review_loop
from sandbox_executor.review_ensemble_serialization import serialize_reviewer_result
from sandbox_executor.review_target import ReviewTarget

from tests.flow.review.test_acceptance_check import (
    CRITERIA,
    AdvancingClock,
    RecordingResolver,
    ScriptedCheck,
    failed_reply,
    verdicts_reply,
)
from tests.review_fakes import with_clean_peers

BRANCH = "feature/host-after-container"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "base.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "base.py", "src/app.py")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", BRANCH)
    (repo / "feature.py").write_text("y = 2\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-q", "-m", "feature")
    return repo, _git(repo, "rev-parse", "HEAD")


def _green_forge(repo: Path, head_sha: str) -> GitHubAdapter:
    issue_body = "## Acceptance\n\n" + "\n".join(f"- [ ] {line}" for line in CRITERIA) + "\n"
    pr_payload = {
        "number": 99,
        "url": "https://github.com/org/repo/pull/99",
        "state": "OPEN",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "headRefOid": head_sha,
        "statusCheckRollup": [{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}],
    }
    checks_payload = [{"name": "ci", "state": "SUCCESS", "bucket": "pass"}]

    def _run(cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        sub = cmd[1:3]
        if sub == ["issue", "view"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps({"body": issue_body, "comments": []}), stderr="")
        if sub == ["pr", "view"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps(pr_payload), stderr="")
        if sub == ["pr", "checks"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps(checks_payload), stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return GitHubAdapter(str(repo), run=_run, which=lambda _: "/usr/bin/gh")


def _container_approved_payload(head_sha: str) -> dict[str, Any]:
    reviewers = [serialize_reviewer_result(r) for r in with_clean_peers([])]
    return {
        "target": BRANCH,
        "approved": True,
        "ensemble_verdict": "APPROVED",
        "consensus": {
            "approved": True,
            "score": 1.0,
            "iterations": 1,
            "passes": 1,
            "status": "approved",
            "target_commit": head_sha,
            "base_branch": "main",
        },
        "reviewers": reviewers,
        "findings": [],
    }


def _run_host_after_container(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    check: ScriptedCheck,
    *,
    max_iterations: int = 1,
    resolver: RecordingResolver | None = None,
) -> tuple[dict[str, Any], list[list[str]], str]:
    repo, head_sha = _init_repo(tmp_path)
    container_dispatches: list[list[str]] = []
    payload = _container_approved_payload(head_sha)
    assert ACCEPTANCE_RECORD_KEY not in payload["consensus"]
    assert ACCEPTANCE_FAILURE_KEY not in payload["consensus"]

    def _fake_container_dispatch(
        _ctx: FlowContext, role: str, container_args: list[str], result_file: str | None = None
    ) -> int:
        assert role == "review-loop"
        container_dispatches.append(list(container_args))
        assert result_file is not None
        Path(result_file).write_text(json.dumps(payload), encoding="utf-8")
        return 0

    monkeypatch.setattr(workspace_mount, "workspace_mounted", lambda *_a, **_k: False)
    monkeypatch.setattr(loop_iteration, "harness_detection_disabled", lambda: False)
    monkeypatch.setattr(review_loop_mod, "harness_detection_disabled", lambda: False)
    monkeypatch.setattr(
        loop_iteration,
        "_resolve_reviewed_target",
        lambda *_a, **_k: (ReviewTarget(raw=BRANCH, head_branch=BRANCH, head_sha=head_sha), None),
    )
    monkeypatch.setattr(ensemble, "_dispatch_role", _fake_container_dispatch)

    context = FlowContext(
        intent_data={"slug": "host-after-container", "target_branch": "main", "work_item": 42},
        target_worktree=str(repo),
        execution_branch=BRANCH,
        agent="claude",
        model="opus",
        max_review_iterations=max_iterations,
    )
    timing = AdvancingClock()
    result = run_review_loop(
        context,
        target=BRANCH,
        max_iterations=max_iterations,
        ensemble_size=3,
        auto_pr=False,
        skip_post=True,
        defer_ci_settle=True,
        ledger_file=str(tmp_path / "scratch-ledger.jsonl"),
        github=_green_forge(repo, head_sha),
        run_ensemble_fn=None,
        run_resolver_fn=resolver or RecordingResolver(),
        run_acceptance_check_fn=check,
        clock=timing.clock,
        sleep=timing.sleep,
        ci_wait_budget=30.0,
    )
    return result, container_dispatches, head_sha


def test_host_loop_runs_acceptance_check_after_approved_container_result_when_met(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    check = ScriptedCheck(verdicts_reply())

    result, dispatches, head_sha = _run_host_after_container(tmp_path, monkeypatch, check)

    assert len(dispatches) == 1
    assert [call["head_sha"] for call in check.calls] == [head_sha]
    assert result["approved"] is True
    assert result["consensus"]["approved"] is True
    assert result["consensus"][ACCEPTANCE_RECORD_KEY]["head_sha"] == head_sha
    assert ACCEPTANCE_FAILURE_KEY not in result["consensus"]


def test_host_loop_withdraws_consensus_when_criteria_unmet_after_container_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    check = ScriptedCheck(verdicts_reply(CRITERIA[0]))

    result, dispatches, head_sha = _run_host_after_container(tmp_path, monkeypatch, check, max_iterations=1)

    assert len(dispatches) == 1
    assert [call["head_sha"] for call in check.calls] == [head_sha]
    assert result["approved"] is False
    assert result["consensus"]["approved"] is False
    assert result["consensus"][ACCEPTANCE_RECORD_KEY]["head_sha"] == head_sha


def test_host_loop_hands_unmet_acceptance_findings_to_resolver_after_container_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    check = ScriptedCheck(verdicts_reply(CRITERIA[1]))
    resolver = RecordingResolver(disposition="rejected")

    result, dispatches, head_sha = _run_host_after_container(
        tmp_path, monkeypatch, check, max_iterations=2, resolver=resolver
    )

    assert len(dispatches) >= 1
    assert [call["head_sha"] for call in check.calls] == [head_sha]
    assert result["approved"] is False
    assert any(row.id.startswith("ACC-") for batch in resolver.findings for row in batch)


def test_host_loop_halts_when_acceptance_check_fails_after_container_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    check = ScriptedCheck(failed_reply)

    result, dispatches, head_sha = _run_host_after_container(tmp_path, monkeypatch, check)

    assert len(dispatches) == 1
    assert [call["head_sha"] for call in check.calls] == [head_sha]
    assert result["approved"] is False
    assert result["consensus"]["approved"] is False
    assert result["consensus"][ACCEPTANCE_FAILURE_KEY] == "the judge wrote no reply"
    assert "the judge wrote no reply" in result["error"]


def test_host_resume_path_still_runs_standalone_acceptance_check_without_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head_sha = _init_repo(tmp_path)
    monkeypatch.setattr(workspace_mount, "workspace_mounted", lambda *_a, **_k: False)

    consensus = {
        "approved": True,
        "status": "approved",
        "target_commit": head_sha,
        "approval_fingerprint": approval_fingerprint_of(str(repo), head_sha, "main"),
        "base_branch": "main",
        "iterations": 1,
        "max_review_iterations": 3,
    }
    context = FlowContext(
        intent_data={"slug": "host-after-container", "target_branch": "main", "work_item": 42},
        target_worktree=str(repo),
        execution_branch=BRANCH,
        review_iterations_done=1,
        max_review_iterations=3,
    )
    context.stage_results["review"] = StageResult(
        stage=FlowStage.REVIEW,
        status=StageStatus.APPROVED,
        payload={"consensus": consensus, "pr": {"pr_number": 99}},
    )
    asked_calls: list[list[str]] = []

    def _check(_ctx: FlowContext, target: Any, asked: list[str], _base: str) -> dict[str, Any]:
        asked_calls.append(list(asked))
        return {
            "status": "ok",
            "head_sha": target.head_sha,
            "verdicts": [
                {"criterion": c, "verdict": MET, "reason": "present in diff", "evidence": ["src/app.py"]} for c in asked
            ],
        }

    result = _run_engine_review_loop(context, github=_green_forge(repo, head_sha), run_acceptance_check_fn=_check)

    assert result["approved"] is True
    assert asked_calls == [list(CRITERIA)]
    assert result["consensus"][ACCEPTANCE_RECORD_KEY]["head_sha"] == head_sha
