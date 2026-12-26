from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import workspace_mount
from sandbox_executor.acceptance_contract import ACCEPTANCE_RECORD_KEY, MET, CriterionVerdict, acceptance_record
from sandbox_executor.entrypoint import review_loop as review_loop_entrypoint
from sandbox_executor.flow import dispatch as flow_dispatch
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.review import acceptance_check, loop_iteration
from sandbox_executor.flow.review import loop as review_loop_mod
from sandbox_executor.flow.review.acceptance_check import ACCEPTANCE_FAILURE_KEY
from sandbox_executor.flow.review.approval_fingerprint import approval_fingerprint_of
from sandbox_executor.flow.review.loop import _run_engine_review_loop, run_review_loop

from tests.review_fakes import FakeEnsemble, with_clean_peers

CRITERIA = ("The container review approves without nesting", "The host loop still runs the check")
BRANCH = "feature/container-acceptance"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo_with_intent(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "base.py").write_text("value = 1\n", encoding="utf-8")
    _git(repo, "add", "base.py")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", BRANCH)
    (repo / "feature.py").write_text("value = 2\n", encoding="utf-8")
    intents_path = repo / "holon-knowledge" / "ledger" / "intents.jsonl"
    intents_path.parent.mkdir(parents=True, exist_ok=True)
    intent_row = {"branch": BRANCH, "slug": "container-acceptance", "target_branch": "main", "work_item": 42}
    intents_path.write_text(json.dumps(intent_row) + "\n", encoding="utf-8")
    _git(repo, "add", "feature.py", "holon-knowledge/ledger/intents.jsonl")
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


def _unexpected_dispatch(*_args: Any, **_kwargs: Any) -> int:
    raise AssertionError("unexpected container dispatch")


def _run_container_entrypoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, mounted: bool
) -> tuple[int, dict[str, Any]]:
    repo, head_sha = _init_repo_with_intent(tmp_path)
    result_file = tmp_path / "review_result.json"
    forge = _green_forge(repo, head_sha)

    monkeypatch.setenv("HOLON_IN_SANDBOX", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setattr(workspace_mount, "workspace_mounted", lambda *_a, **_k: mounted)
    monkeypatch.setattr(loop_iteration, "run_ensemble", FakeEnsemble(lambda _size: with_clean_peers([])))
    monkeypatch.setattr(review_loop_mod, "GitHubAdapter", lambda *_a, **_k: forge)
    monkeypatch.setattr(acceptance_check, "_dispatch_role", _unexpected_dispatch)
    monkeypatch.setattr(flow_dispatch, "_dispatch_role", _unexpected_dispatch)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "review_loop",
            BRANCH,
            "claude",
            "opus",
            f"--target-worktree={repo}",
            "--max-iterations=1",
            "--iteration=1",
            "--ensemble-size=3",
            "--no-auto-pr",
            "--skip-post",
            f"--result-file={result_file}",
        ],
    )

    with pytest.raises(SystemExit) as exc_info:
        review_loop_entrypoint.main()
    code = int(exc_info.value.code) if isinstance(exc_info.value.code, int) else 1
    payload = json.loads(result_file.read_text(encoding="utf-8"))
    return code, payload


def test_container_entrypoint_approves_without_dispatching_acceptance_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exit_code, result = _run_container_entrypoint(tmp_path, monkeypatch, mounted=True)

    assert exit_code == 0
    assert result["approved"] is True
    assert result["consensus"]["approved"] is True
    assert result["consensus"]["status"] == "approved"
    assert ACCEPTANCE_RECORD_KEY not in result["consensus"]
    assert ACCEPTANCE_FAILURE_KEY not in result["consensus"]


def test_entrypoint_dispatch_guard_fails_when_not_mounted_as_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(AssertionError, match="unexpected container dispatch"):
        _run_container_entrypoint(tmp_path, monkeypatch, mounted=False)


def _approved_resume_context(repo: Path, head_sha: str, *, include_prior_record: bool) -> FlowContext:
    consensus: dict[str, Any] = {
        "approved": True,
        "status": "approved",
        "target_commit": head_sha,
        "approval_fingerprint": approval_fingerprint_of(str(repo), head_sha, "main"),
        "base_branch": "main",
        "iterations": 1,
        "max_review_iterations": 3,
    }
    if include_prior_record:
        verdicts = [CriterionVerdict(c, MET, "present") for c in CRITERIA]
        consensus[ACCEPTANCE_RECORD_KEY] = acceptance_record(head_sha, CRITERIA, verdicts)
    context = FlowContext(
        intent_data={"slug": "container-acceptance", "target_branch": "main", "work_item": 42},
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
    return context


@pytest.mark.parametrize("include_prior_record", [False, True])
def test_container_resume_path_skips_acceptance_check_and_strips_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, include_prior_record: bool
) -> None:
    repo, head_sha = _init_repo_with_intent(tmp_path)
    context = _approved_resume_context(repo, head_sha, include_prior_record=include_prior_record)
    forge = _green_forge(repo, head_sha)

    monkeypatch.setenv("HOLON_IN_SANDBOX", "1")
    monkeypatch.setattr(workspace_mount, "workspace_mounted", lambda *_a, **_k: True)
    monkeypatch.setattr(acceptance_check, "_dispatch_role", _unexpected_dispatch)
    monkeypatch.setattr(flow_dispatch, "_dispatch_role", _unexpected_dispatch)

    def _fail_check(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("unexpected acceptance check inside container")

    result = run_review_loop(
        context,
        target=BRANCH,
        max_iterations=1,
        ensemble_size=3,
        auto_pr=False,
        skip_post=True,
        defer_ci_settle=True,
        ledger_file=str(tmp_path / "scratch-ledger.jsonl"),
        github=forge,
        run_ensemble_fn=FakeEnsemble(lambda _size: with_clean_peers([])),
        run_acceptance_check_fn=_fail_check,
    )

    assert result["approved"] is True, result
    assert result["consensus"]["approved"] is True
    assert ACCEPTANCE_RECORD_KEY not in result["consensus"]
    assert ACCEPTANCE_FAILURE_KEY not in result["consensus"]


def test_engine_loop_in_container_skips_resume_and_prior_record_on_budget_exhaustion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, head_sha = _init_repo_with_intent(tmp_path)
    context = _approved_resume_context(repo, head_sha, include_prior_record=True)
    context.review_iterations_done = 3
    context.max_review_iterations = 3
    forge = _green_forge(repo, head_sha)

    monkeypatch.setattr(workspace_mount, "workspace_mounted", lambda *_a, **_k: True)
    monkeypatch.setattr(acceptance_check, "_dispatch_role", _unexpected_dispatch)
    monkeypatch.setattr(flow_dispatch, "_dispatch_role", _unexpected_dispatch)

    def _fail_check(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("unexpected acceptance check inside container")

    result = _run_engine_review_loop(context, github=forge, run_acceptance_check_fn=_fail_check)

    assert result["consensus"]["approved"] is False
    assert ACCEPTANCE_RECORD_KEY not in result["consensus"]
    assert ACCEPTANCE_FAILURE_KEY not in result["consensus"]
