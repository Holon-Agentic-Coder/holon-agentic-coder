from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor import workspace_mount
from sandbox_executor.acceptance_contract import ACCEPTANCE_RECORD_KEY, MET, CriterionVerdict, acceptance_record
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.ci_unit_step import _UNIT_JOB_NAME, _UNIT_STEP_NAME
from sandbox_executor.flow.github.pr_halt_classify import HaltRootCause, classify_halt_cause
from sandbox_executor.flow.review import acceptance_check, local_tests, loop_iteration, pull_request_base_change
from sandbox_executor.flow.review import ensemble as review_ensemble
from sandbox_executor.flow.review.approval_fingerprint import approval_fingerprint_of
from sandbox_executor.flow.review.approval_gates import (
    APPROVED_REVIEWERS,
    DiffGate,
    PipelineGate,
    record_diff_gate,
    record_pipeline_gate,
)
from sandbox_executor.flow.review.delta_review_forwarding import FORWARDED_REL
from sandbox_executor.flow.review.loop import _run_engine_review_loop, run_review_loop
from sandbox_executor.flow.review.records import _reviewer_summary
from sandbox_executor.review_request import build_scoped_diff

from tests.review_fakes import FakeEnsemble, clean_reviewer, objecting_reviewer, with_clean_peers

PASSED_CHECK = {
    "name": _UNIT_JOB_NAME,
    "bucket": "pass",
    "state": "SUCCESS",
    "workflow": "CI",
    "link": "https://github.com/o/r/actions/runs/1/job/1",
}
_UNIT_JOB_VIEW = json.dumps(
    {"jobs": [{"name": _UNIT_JOB_NAME, "steps": [{"name": _UNIT_STEP_NAME, "conclusion": "success"}]}]}
)
GREEN_CI = {"all_passed": True, "passed": 1, "failed": 0, "pending": 0, "total": 1, "source": "github_cli"}
CRITERIA = ["Add `feature.py`"]
_REAL_RESOLVE_TARGET = review_ensemble._resolve_reviewed_target
_REAL_REVIEW_BASE_REF = review_ensemble._review_base_ref
_REAL_BUILD_REQUEST = review_ensemble.build_review_request
_REAL_LOCAL_TESTS_GIT = local_tests.run_git


@pytest.fixture(autouse=True)
def _restore_real_review_diff_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(loop_iteration, "_resolve_reviewed_target", _REAL_RESOLVE_TARGET)
    monkeypatch.setattr(review_ensemble, "_review_base_ref", _REAL_REVIEW_BASE_REF)
    monkeypatch.setattr(review_ensemble, "build_review_request", _REAL_BUILD_REQUEST)
    monkeypatch.setattr(local_tests, "run_git", _REAL_LOCAL_TESTS_GIT)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_dual_base_repo(tmp_path: Path) -> tuple[Path, str]:
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "-q", "--bare")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "remote", "add", "origin", str(origin))
    (repo / ".gitignore").write_text(".holon/\nholon-knowledge/.index/\n", encoding="utf-8")
    (repo / "common.py").write_text("v = 1\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "common.py")
    _git(repo, "commit", "-q", "-m", "main base")
    _git(repo, "push", "-q", "-u", "origin", "main")
    _git(repo, "checkout", "-q", "-b", "release")
    (repo / "only_in_main_diff.py").write_text("release_only = 1\n", encoding="utf-8")
    _git(repo, "add", "only_in_main_diff.py")
    _git(repo, "commit", "-q", "-m", "release base")
    _git(repo, "push", "-q", "-u", "origin", "release")
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "feature.py").write_text("feature = 2\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-q", "-m", "feature change")
    _git(repo, "push", "-q", "-u", "origin", "feature")
    return repo, _git(repo, "rev-parse", "HEAD")


def _fake_github(
    repo: Path,
    *,
    pr_base: str = "release",
    pr_base_response: SimpleNamespace | None = None,
    criteria: list[str] = CRITERIA,
) -> GitHubAdapter:
    body = "## Acceptance\n" + "\n".join(f"- [ ] {c}" for c in criteria) + "\n"
    merge_payload = json.dumps({"mergeStateStatus": "CLEAN", "mergeable": "MERGEABLE", "state": "OPEN", "number": 99})
    static = {
        ("issue", "view"): json.dumps({"body": body, "comments": []}),
        ("pr", "list"): json.dumps([{"number": 99, "url": "https://example.test/pr/99"}]),
        ("pr", "edit"): "https://example.test/pr/99",
        ("pr", "checks"): json.dumps([PASSED_CHECK]),
        ("run", "view"): _UNIT_JOB_VIEW,
    }

    def _run(cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        key = (cmd[1], cmd[2]) if len(cmd) >= 3 else ("", "")
        if key == ("pr", "view"):
            if cmd[-1] == "baseRefName":
                return pr_base_response or SimpleNamespace(
                    returncode=0, stdout=json.dumps({"baseRefName": pr_base}), stderr=""
                )
            stdout = (
                json.dumps({"headRefOid": _git(repo, "rev-parse", "HEAD")})
                if cmd[-1] == "headRefOid"
                else merge_payload
            )
            return SimpleNamespace(returncode=0, stdout=stdout, stderr="")
        return SimpleNamespace(returncode=0, stdout=static.get(key, ""), stderr="")

    return GitHubAdapter(str(repo), run=_run, which=lambda _: "/usr/bin/gh")


def _approved_context(
    repo: Path,
    head: str,
    *,
    base_branch: str | None = "main",
    iterations: tuple[int, int] = (1, 3),
    with_all_stores: bool = True,
) -> FlowContext:
    iterations_done, max_iterations = iterations
    effective_base = base_branch or "main"
    fingerprint = approval_fingerprint_of(str(repo), head, effective_base)
    record = acceptance_record(head, CRITERIA, [CriterionVerdict(CRITERIA[0], MET, "present", ("feature.py",))])
    consensus: dict[str, Any] = {
        "approved": True,
        "status": "approved",
        "target_commit": head,
        "approval_fingerprint": fingerprint,
        "iterations": iterations_done,
        "max_review_iterations": max_iterations,
        ACCEPTANCE_RECORD_KEY: record,
        "reviewers": [_reviewer_summary(clean_reviewer(i)) for i in (1, 2, 3)],
    }
    if base_branch is not None:
        consensus["base_branch"] = base_branch
    context = FlowContext(
        intent_data={"slug": "base-change", "target_branch": "main", "work_item": 42},
        target_worktree=str(repo),
        execution_branch="feature",
        review_iterations_done=iterations_done,
        max_review_iterations=max_iterations,
    )
    context.stage_results[FlowStage.REVIEW.value] = StageResult(
        stage=FlowStage.REVIEW,
        status=StageStatus.APPROVED,
        payload={"consensus": consensus, "pr": {"pr_number": 99}, "review_package": {"ci_checks": GREEN_CI}},
    )
    if with_all_stores:
        record_diff_gate(
            context,
            DiffGate(True, head, fingerprint, effective_base, iterations_done, "full", ("APPROVED",) * 3),
        )
        record_pipeline_gate(context, PipelineGate(head, "green"))
        context.review_state[APPROVED_REVIEWERS] = [_reviewer_summary(clean_reviewer(i)) for i in (1, 2, 3)]
        context.review_state["delta"] = {
            "last_full_head": head,
            "current": {"mode": "delta", "reason": "prior", "head": head, "base": head},
        }
        context.review_scope_paths = ["only_in_main_diff.py"]
        forwarded = repo / FORWARDED_REL
        forwarded.parent.mkdir(parents=True, exist_ok=True)
        forwarded.write_text(json.dumps({"mode": "delta", "head": head, "base": head}), encoding="utf-8")
    return context


def _recording_check(seen: list[tuple[str, str]]) -> Any:
    def _check(ctx: FlowContext, target: Any, asked: list[str], base: str) -> dict[str, Any]:
        diff, _scoped = build_scoped_diff(ctx.target_worktree, base, target.head_sha)
        seen.append((base, diff))
        return {
            "status": "ok",
            "head_sha": target.head_sha,
            "verdicts": [
                {"criterion": c, "verdict": MET, "reason": "present", "evidence": ["feature.py"]} for c in asked
            ],
        }

    return _check


def test_changed_base_withdraws_all_stores_and_reviews_new_diff_in_full(tmp_path: Path) -> None:
    repo, head = _init_dual_base_repo(tmp_path)
    context = _approved_context(repo, head, base_branch="main", with_all_stores=True)
    ensemble = FakeEnsemble()
    seen_checks: list[tuple[str, str]] = []

    result = run_review_loop(
        context,
        target="feature",
        max_iterations=2,
        ensemble_size=3,
        auto_pr=False,
        skip_post=True,
        github=_fake_github(repo, pr_base="release"),
        run_ensemble_fn=ensemble,
        run_acceptance_check_fn=_recording_check(seen_checks),
    )

    assert result["approved"] is True
    assert len(ensemble.calls) == 1
    assert ensemble.calls[0]["size"] == 3
    reviewer_diff = ensemble.calls[0]["request"].diff_text
    assert "feature.py" in reviewer_diff
    assert "only_in_main_diff.py" not in reviewer_diff
    assert len(seen_checks) == 1
    assert seen_checks[0][0] == "release"
    assert "feature.py" in seen_checks[0][1]
    assert "only_in_main_diff.py" not in seen_checks[0][1]
    assert not (repo / FORWARDED_REL).exists()
    assert result["consensus"]["base_branch"] == "release"
    assert result["consensus"]["approval_fingerprint"] == approval_fingerprint_of(str(repo), head, "release")


def test_changed_base_at_exhausted_budget_without_saved_gate_ends_unapproved(tmp_path: Path) -> None:
    repo, head = _init_dual_base_repo(tmp_path)
    context = _approved_context(repo, head, iterations=(3, 3), with_all_stores=False)

    result = _run_engine_review_loop(context, github=_fake_github(repo, pr_base="release"))

    assert result["consensus"]["approved"] is False
    assert context.max_review_iterations == 3
    assert ACCEPTANCE_RECORD_KEY not in result["consensus"]
    assert context.stage_results[FlowStage.REVIEW.value].payload["consensus"]["status"] == "base_changed"


def test_container_mode_reads_host_handover_and_leaves_git_status_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _head = _init_dual_base_repo(tmp_path)
    pull_request_base_change._write_review_base(str(repo), "feature", "release")
    assert _git(repo, "status", "--porcelain") == ""

    context = FlowContext(
        intent_data={"slug": "base-change", "target_branch": "main", "work_item": 42},
        target_worktree=str(repo),
        execution_branch="feature",
    )
    ensemble = FakeEnsemble()
    monkeypatch.setattr(workspace_mount, "workspace_mounted", lambda: True)

    result = run_review_loop(
        context,
        target="feature",
        max_iterations=1,
        ensemble_size=3,
        auto_pr=False,
        skip_post=True,
        github=_fake_github(repo, pr_base="main"),
        run_ensemble_fn=ensemble,
        run_acceptance_check_fn=_recording_check([]),
    )

    assert result["approved"] is True
    assert len(ensemble.calls) == 1
    reviewer_diff = ensemble.calls[0]["request"].diff_text
    assert "feature.py" in reviewer_diff
    assert "only_in_main_diff.py" not in reviewer_diff
    assert _git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("case", ["missing", "other_branch", "corrupt"])
def test_container_mode_falls_back_to_intent_target_on_invalid_handover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    repo, _head = _init_dual_base_repo(tmp_path)
    handover = repo / pull_request_base_change._BASE_HANDOVER_REL
    if case == "other_branch":
        pull_request_base_change._write_review_base(str(repo), "other-feature", "release")
    elif case == "corrupt":
        handover.parent.mkdir(parents=True, exist_ok=True)
        handover.write_text("{not valid json", encoding="utf-8")

    context = FlowContext(
        intent_data={"slug": "base-change", "target_branch": "main", "work_item": 42},
        target_worktree=str(repo),
        execution_branch="feature",
    )
    ensemble = FakeEnsemble()
    monkeypatch.setattr(workspace_mount, "workspace_mounted", lambda: True)

    run_review_loop(
        context,
        target="feature",
        max_iterations=1,
        ensemble_size=3,
        auto_pr=False,
        skip_post=True,
        github=_fake_github(repo, pr_base="main"),
        run_ensemble_fn=ensemble,
        run_acceptance_check_fn=_recording_check([]),
    )

    assert len(ensemble.calls) == 1
    assert "only_in_main_diff.py" in ensemble.calls[0]["request"].diff_text


def test_stop_mid_review_never_reuses_old_approval_and_persists_base_across_iterations(tmp_path: Path) -> None:
    repo, head = _init_dual_base_repo(tmp_path)
    context = _approved_context(repo, head, base_branch="main", with_all_stores=True)
    github = _fake_github(repo, pr_base="release")

    first = run_review_loop(
        context,
        target="feature",
        max_iterations=1,
        ensemble_size=3,
        auto_pr=True,
        skip_post=True,
        github=github,
        run_ensemble_fn=FakeEnsemble(lambda _size: with_clean_peers([objecting_reviewer(1)])),
    )
    assert first["approved"] is False
    context.stage_results[FlowStage.REVIEW.value] = StageResult(
        stage=FlowStage.REVIEW, status=StageStatus.FAILED, payload=first
    )

    pass_count = 0

    def _two_pass_results(_size: int) -> list[Any]:
        nonlocal pass_count
        pass_count += 1
        return with_clean_peers([objecting_reviewer(1)]) if pass_count == 1 else [clean_reviewer(i) for i in (1, 2, 3)]

    def _resolver(*, findings: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "dispositions": [
                {
                    "id": f.id,
                    "severity": f.severity,
                    "path": f.path,
                    "line": f.line,
                    "summary": f.summary,
                    "disposition": "rejected",
                    "rejection_reason": "inaccurate",
                    "evidence": "feature.py:1",
                }
                for f in findings
            ],
            "pushed": False,
        }

    second_ensemble = FakeEnsemble(_two_pass_results)
    seen_checks: list[tuple[str, str]] = []
    second = run_review_loop(
        context,
        target="feature",
        max_iterations=2,
        ensemble_size=3,
        auto_pr=True,
        skip_post=True,
        github=github,
        run_ensemble_fn=second_ensemble,
        run_resolver_fn=_resolver,
        run_acceptance_check_fn=_recording_check(seen_checks),
    )

    assert second["approved"] is True
    assert len(second_ensemble.calls) == 2
    assert all("only_in_main_diff.py" not in call["request"].diff_text for call in second_ensemble.calls)
    assert second["consensus"]["base_branch"] == "release"
    context.stage_results[FlowStage.REVIEW.value] = StageResult(
        stage=FlowStage.REVIEW, status=StageStatus.APPROVED, payload=second
    )

    third_ensemble = FakeEnsemble()
    third_checks: list[tuple[str, str]] = []
    third = run_review_loop(
        context,
        target="feature",
        max_iterations=2,
        ensemble_size=3,
        auto_pr=True,
        skip_post=True,
        github=github,
        run_ensemble_fn=third_ensemble,
        run_acceptance_check_fn=_recording_check(third_checks),
    )

    assert third["approved"] is True
    assert third_ensemble.calls == []
    assert third_checks == []


def test_base_changed_back_to_main_before_new_review_ends_uses_main(tmp_path: Path) -> None:
    repo, head = _init_dual_base_repo(tmp_path)
    context = _approved_context(repo, head, base_branch="main", with_all_stores=True)

    first = run_review_loop(
        context,
        target="feature",
        max_iterations=1,
        ensemble_size=3,
        auto_pr=True,
        skip_post=True,
        github=_fake_github(repo, pr_base="release"),
        run_ensemble_fn=FakeEnsemble(lambda _size: with_clean_peers([objecting_reviewer(1)])),
    )
    assert first["approved"] is False
    assert (repo / pull_request_base_change._BASE_HANDOVER_REL).exists()
    context.stage_results[FlowStage.REVIEW.value] = StageResult(
        stage=FlowStage.REVIEW, status=StageStatus.FAILED, payload=first
    )

    ensemble = FakeEnsemble()
    seen_checks: list[tuple[str, str]] = []
    second = run_review_loop(
        context,
        target="feature",
        max_iterations=1,
        ensemble_size=3,
        auto_pr=True,
        skip_post=True,
        github=_fake_github(repo, pr_base="main"),
        run_ensemble_fn=ensemble,
        run_acceptance_check_fn=_recording_check(seen_checks),
    )

    assert second["approved"] is True
    assert not (repo / pull_request_base_change._BASE_HANDOVER_REL).exists()
    assert "only_in_main_diff.py" in ensemble.calls[0]["request"].diff_text
    assert second["consensus"]["base_branch"] == "main"


@pytest.mark.parametrize(
    ("recorded_base", "pr_base_response"),
    [
        ("main", None),
        (None, None),
        ("main", SimpleNamespace(returncode=0, stdout=json.dumps({}), stderr="")),
    ],
    ids=["recorded_base", "legacy_without_base", "empty_pr_base_answer"],
)
def test_unchanged_base_reuses_approval_without_reviewers_or_check(
    tmp_path: Path, recorded_base: str | None, pr_base_response: SimpleNamespace | None
) -> None:
    repo, head = _init_dual_base_repo(tmp_path)
    context = _approved_context(repo, head, base_branch=recorded_base, with_all_stores=True)
    ensemble = FakeEnsemble()
    seen_checks: list[tuple[str, str]] = []

    result = run_review_loop(
        context,
        target="feature",
        max_iterations=2,
        ensemble_size=3,
        auto_pr=False,
        skip_post=True,
        github=_fake_github(repo, pr_base="main", pr_base_response=pr_base_response),
        run_ensemble_fn=ensemble,
        run_acceptance_check_fn=_recording_check(seen_checks),
    )

    assert result["approved"] is True
    assert ensemble.calls == []
    assert seen_checks == []


def _base_failure_github(repo: Path, mode: str, monkeypatch: pytest.MonkeyPatch) -> GitHubAdapter:
    if mode == "gh_failed":
        return _fake_github(repo, pr_base_response=SimpleNamespace(returncode=1, stdout="", stderr="api down"))
    if mode == "unreadable_json":
        return _fake_github(repo, pr_base_response=SimpleNamespace(returncode=0, stdout="not-json", stderr=""))
    if mode == "missing_branch":
        return _fake_github(repo, pr_base="does-not-exist")
    monkeypatch.setattr(
        acceptance_check, "_fetched_branch_ref", lambda *_a, **_k: (_ for _ in ()).throw(OSError("no git"))
    )
    return _fake_github(repo, pr_base="release")


@pytest.mark.parametrize("mode", ["gh_failed", "unreadable_json", "missing_branch", "git_oserror"])
def test_unreadable_or_unfetchable_base_halts_with_resourcing_in_standalone_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    repo, head = _init_dual_base_repo(tmp_path)
    context = _approved_context(repo, head, base_branch="main", with_all_stores=False)
    github = _base_failure_github(repo, mode, monkeypatch)

    result = _run_engine_review_loop(context, github=github)

    assert result["approved"] is False
    assert "base branch" in result["error"]
    assert result["consensus"]["halt_kind"] == "resourcing"
    context.stage_results[FlowStage.REVIEW.value] = StageResult(
        stage=FlowStage.REVIEW, status=StageStatus.FAILED, payload=result, error=result["error"]
    )
    assert classify_halt_cause(context, "review-failed", result["error"]).root_cause is HaltRootCause.RESOURCING


@pytest.mark.parametrize("mode", ["gh_failed", "unreadable_json", "missing_branch", "git_oserror"])
def test_unreadable_or_unfetchable_base_halts_with_resourcing_in_review_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    repo, _head = _init_dual_base_repo(tmp_path)
    context = FlowContext(
        intent_data={"slug": "base-change", "target_branch": "main", "work_item": 42},
        target_worktree=str(repo),
        execution_branch="feature",
    )
    context.stage_results[FlowStage.REVIEW.value] = StageResult(
        stage=FlowStage.REVIEW, status=StageStatus.FAILED, payload={"pr": {"pr_number": 99}}
    )
    github = _base_failure_github(repo, mode, monkeypatch)

    result = run_review_loop(
        context,
        target="feature",
        max_iterations=1,
        ensemble_size=3,
        auto_pr=True,
        skip_post=True,
        github=github,
        run_ensemble_fn=FakeEnsemble(),
    )

    assert result["approved"] is False
    assert "base branch" in result["error"]
    assert result["consensus"]["halt_kind"] == "resourcing"
    context.stage_results[FlowStage.REVIEW.value] = StageResult(
        stage=FlowStage.REVIEW, status=StageStatus.FAILED, payload=result, error=result["error"]
    )
    assert classify_halt_cause(context, "review-failed", result["error"]).root_cause is HaltRootCause.RESOURCING


@pytest.mark.parametrize("place", ["standalone", "loop"])
@pytest.mark.parametrize("case", ["judge_crash_mentioning_base_branch", "quota_limit"])
def test_other_failure_kinds_preserved_in_standalone_and_loop(tmp_path: Path, place: str, case: str) -> None:
    repo, head = _init_dual_base_repo(tmp_path)
    github = _fake_github(repo, pr_base="main")

    def _failing_check(_ctx: FlowContext, _target: Any, _asked: list[str], _base: str) -> dict[str, Any]:
        if case == "judge_crash_mentioning_base_branch":
            raise RuntimeError("judge crashed while reading base branch")
        return {"status": "failed", "cause": "You have hit your usage limit; resets in 10 minutes", "quota_stop": True}

    if place == "standalone":
        context = _approved_context(repo, head, base_branch="main", with_all_stores=False)
        context.stage_results[FlowStage.REVIEW.value].payload["consensus"].pop(ACCEPTANCE_RECORD_KEY, None)
        result = _run_engine_review_loop(context, github=github, run_acceptance_check_fn=_failing_check)
    else:
        context = FlowContext(
            intent_data={"slug": "base-change", "target_branch": "main", "work_item": 42},
            target_worktree=str(repo),
            execution_branch="feature",
        )
        result = run_review_loop(
            context,
            target="feature",
            max_iterations=1,
            ensemble_size=3,
            auto_pr=False,
            skip_post=True,
            github=github,
            run_ensemble_fn=FakeEnsemble(),
            run_acceptance_check_fn=_failing_check,
        )

    expected = HaltRootCause.CODE_DEFECT if case == "judge_crash_mentioning_base_branch" else HaltRootCause.RESOURCING
    assert result["approved"] is False
    assert result["consensus"]["halt_kind"] == expected.value
    context.stage_results[FlowStage.REVIEW.value] = StageResult(
        stage=FlowStage.REVIEW, status=StageStatus.FAILED, payload=result, error=result["error"]
    )
    assert classify_halt_cause(context, "review-failed", result["error"]).root_cause is expected
