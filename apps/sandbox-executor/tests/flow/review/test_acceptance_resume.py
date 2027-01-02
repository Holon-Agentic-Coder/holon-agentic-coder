from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import (
    ACCEPTANCE_RECORD_KEY,
    MET,
    NOT_SHOWN_BY_DIFF,
    CriterionVerdict,
    acceptance_record,
    unmet_in_record,
)
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.github.ci_unit_step import _UNIT_JOB_NAME, _UNIT_STEP_NAME
from sandbox_executor.flow.review import ensemble as review_ensemble
from sandbox_executor.flow.review import local_tests, loop_iteration
from sandbox_executor.flow.review.acceptance_resume import acceptance_record_covers_head
from sandbox_executor.flow.review.approval_fingerprint import approval_fingerprint_of
from sandbox_executor.flow.review.loop import _run_engine_review_loop, run_review_loop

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
FAILED_CHECK = {"name": "unit", "bucket": "fail", "state": "FAILURE", "workflow": "CI"}
PENDING_CHECK = {"name": "unit", "bucket": "pending", "state": "IN_PROGRESS", "workflow": "CI"}
GREEN_CI = {"all_passed": True, "passed": 1, "failed": 0, "pending": 0, "total": 1, "source": "github_cli"}
CARRIED_OVER_CI = {"measured": False, "reason": "approval carried over to the merged head"}
_REAL_RESOLVE_TARGET = review_ensemble._resolve_reviewed_target
_REAL_REVIEW_BASE_REF = review_ensemble._review_base_ref
_REAL_BUILD_REQUEST = review_ensemble.build_review_request
_REAL_LOCAL_TESTS_GIT = local_tests.run_git


def _restore_real_review_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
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


def _init_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "base.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "base.py")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "feature.py").write_text("y = 2\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-q", "-m", "feature")
    return repo, _git(repo, "rev-parse", "HEAD")


def _fake_github(
    repo: Path,
    criteria: list[str],
    *,
    checks: list[dict[str, str]] | None = None,
    pr_head: str | None = None,
    pr_base: str = "main",
) -> GitHubAdapter:
    head = pr_head or _git(repo, "rev-parse", "HEAD")
    listed_checks = [PASSED_CHECK] if checks is None else checks
    body = "## Acceptance\n" + "\n".join(f"- [ ] {c}" for c in criteria) + "\n"

    merge_json = json.dumps({"mergeStateStatus": "CLEAN", "mergeable": "MERGEABLE", "state": "OPEN", "number": 99})
    static = {
        ("issue", "view"): json.dumps({"body": body, "comments": []}),
        ("pr", "checks"): json.dumps(listed_checks),
        ("run", "view"): _UNIT_JOB_VIEW,
    }
    pr_views = {
        "headRefOid": json.dumps({"headRefOid": head}),
        "baseRefName": json.dumps({"baseRefName": pr_base}),
    }

    def _run(cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        key = (cmd[1], cmd[2]) if len(cmd) >= 3 else ("", "")
        if key == ("pr", "view"):
            return SimpleNamespace(returncode=0, stdout=pr_views.get(cmd[-1], merge_json), stderr="")
        return SimpleNamespace(returncode=0, stdout=static.get(key, ""), stderr="")

    return GitHubAdapter(str(repo), run=_run, which=lambda _: "/usr/bin/gh")


def _approved_context(
    repo: Path,
    head_sha: str,
    *,
    record: dict[str, Any] | None = None,
    iterations_done: int = 3,
    max_iterations: int = 3,
) -> FlowContext:
    fingerprint = approval_fingerprint_of(str(repo), head_sha, "main")
    consensus: dict[str, Any] = {
        "approved": True,
        "status": "approved",
        "target_commit": head_sha,
        "approval_fingerprint": fingerprint,
        "base_branch": "main",
        "iterations": iterations_done,
        "max_review_iterations": max_iterations,
    }
    if record is not None:
        consensus[ACCEPTANCE_RECORD_KEY] = record
    context = FlowContext(
        intent_data={"slug": "rule-a", "target_branch": "main", "work_item": 42},
        target_worktree=str(repo),
        execution_branch="feature",
        review_iterations_done=iterations_done,
        max_review_iterations=max_iterations,
    )
    context.stage_results["review"] = StageResult(
        stage=FlowStage.REVIEW,
        status=StageStatus.APPROVED,
        payload={
            "consensus": consensus,
            "pr": {"pr_number": 99},
            "review_package": {"ci_checks": GREEN_CI},
        },
    )
    return context


def test_approved_head_without_record_runs_standalone_check_even_at_iteration_cap(tmp_path: Path) -> None:
    repo, head = _init_repo(tmp_path)
    criteria = ["Add `feature.py`"]
    context = _approved_context(repo, head, record=None, iterations_done=5, max_iterations=5)
    asked_calls: list[list[str]] = []

    def _check(_ctx: FlowContext, target: Any, asked: list[str], _base: str) -> dict[str, Any]:
        asked_calls.append(list(asked))
        return {
            "status": "ok",
            "head_sha": target.head_sha,
            "verdicts": [
                {"criterion": c, "verdict": MET, "reason": "present in diff", "evidence": ["feature.py"]} for c in asked
            ],
        }

    result = _run_engine_review_loop(context, github=_fake_github(repo, criteria), run_acceptance_check_fn=_check)

    assert result["approved"] is True
    assert asked_calls == [criteria]
    assert result["consensus"][ACCEPTANCE_RECORD_KEY]["head_sha"] == head
    assert context.review_iterations_done == 5


def test_edited_criteria_after_approval_reruns_standalone_check_without_reviewers(tmp_path: Path) -> None:
    repo, head = _init_repo(tmp_path)
    old_criteria = ["Add `feature.py`"]
    new_criteria = ["Add `feature.py` with value 2"]
    old_record = acceptance_record(head, old_criteria, [CriterionVerdict(old_criteria[0], MET, "present")])
    context = _approved_context(repo, head, record=old_record, iterations_done=2, max_iterations=5)
    ensemble_calls: list[int] = []
    check_calls: list[list[str]] = []

    def _ensemble(*_args: Any, **_kwargs: Any) -> list[Any]:
        ensemble_calls.append(1)
        return []

    def _check(_ctx: FlowContext, target: Any, asked: list[str], _base: str) -> dict[str, Any]:
        check_calls.append(list(asked))
        return {
            "status": "ok",
            "head_sha": target.head_sha,
            "verdicts": [
                {"criterion": c, "verdict": MET, "reason": "updated", "evidence": ["feature.py"]} for c in asked
            ],
        }

    result = run_review_loop(
        context,
        target="feature",
        auto_pr=False,
        skip_post=True,
        github=_fake_github(repo, new_criteria),
        run_ensemble_fn=_ensemble,
        run_acceptance_check_fn=_check,
    )

    assert result["approved"] is True
    assert ensemble_calls == []
    assert check_calls == [new_criteria]
    assert result["consensus"][ACCEPTANCE_RECORD_KEY]["criteria"] == new_criteria


def test_not_shown_by_diff_approves_pure_ci_on_green_ci_and_leaves_non_ci_for_a_person(tmp_path: Path) -> None:
    repo, head = _init_repo(tmp_path)
    ci_only = ["`uv run pytest` passes"]
    context = _approved_context(repo, head, record=None, iterations_done=3, max_iterations=3)

    def _check(_ctx: FlowContext, target: Any, asked: list[str], _base: str) -> dict[str, Any]:
        return {
            "status": "ok",
            "head_sha": target.head_sha,
            "verdicts": [
                {"criterion": c, "verdict": NOT_SHOWN_BY_DIFF, "reason": "requires runtime execution"} for c in asked
            ],
        }

    approved = _run_engine_review_loop(context, github=_fake_github(repo, ci_only), run_acceptance_check_fn=_check)
    assert approved["approved"] is True

    non_ci = ["An interrupted re-run is never recorded as passed by CI"]
    non_ci_ctx = _approved_context(repo, head, record=None, iterations_done=3, max_iterations=3)
    left_open = _run_engine_review_loop(non_ci_ctx, github=_fake_github(repo, non_ci), run_acceptance_check_fn=_check)
    open_entry = (non_ci[0], "open for a person: requires runtime execution")
    assert left_open["approved"] is True
    assert unmet_in_record(left_open["consensus"][ACCEPTANCE_RECORD_KEY]) == [open_entry]
    assert any(f"1 left open for a person: {open_entry[0]} ({open_entry[1]})" in line for line in non_ci_ctx.logs)


CI_ONLY_CRITERION = "`uv run pytest` passes"
RESUMED_CI_CASES = {
    "green": (GREEN_CI, [PASSED_CHECK], None, True),
    "failed_after_a_stored_green": (GREEN_CI, [FAILED_CHECK], None, False),
    "green_after_a_carry_over": (CARRIED_OVER_CI, [PASSED_CHECK], None, True),
    "failed_after_a_carry_over": (CARRIED_OVER_CI, [FAILED_CHECK], None, False),
    "pending_is_left_to_the_merge_gate": (CARRIED_OVER_CI, [PENDING_CHECK], None, True),
    "unregistered_is_left_to_the_merge_gate": (CARRIED_OVER_CI, [], None, True),
    "failure_of_another_head_does_not_count": (CARRIED_OVER_CI, [FAILED_CHECK], "b" * 40, True),
}


@pytest.mark.parametrize(
    ("stored_ci", "checks", "pr_head", "approved"), RESUMED_CI_CASES.values(), ids=RESUMED_CI_CASES.keys()
)
def test_a_resume_decides_a_ci_only_criterion_from_the_ci_of_the_resumed_head(
    tmp_path: Path, stored_ci: dict[str, Any], checks: list[dict[str, str]], pr_head: str | None, approved: bool
) -> None:
    repo, head = _init_repo(tmp_path)
    judged = CriterionVerdict(CI_ONLY_CRITERION, NOT_SHOWN_BY_DIFF, "requires runtime execution")
    record = acceptance_record(head, [CI_ONLY_CRITERION], [judged])
    context = _approved_context(repo, head, record=record)
    context.stage_results["review"].payload["review_package"]["ci_checks"] = stored_ci
    github = _fake_github(repo, [CI_ONLY_CRITERION], checks=checks, pr_head=pr_head)

    assert acceptance_record_covers_head(context, str(repo), head, github=github) is approved
    result = _run_engine_review_loop(context, github=github)

    assert result["approved"] is approved
    assert ("ci_not_green" in result.get("error", "")) is not approved


def test_a_resume_with_an_unreadable_diff_fails_the_check_instead_of_reporting_unmet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox_executor.flow.review import acceptance_check

    repo, head = _init_repo(tmp_path)
    criteria = ["Add `feature.py`"]
    record = acceptance_record(head, criteria, [CriterionVerdict(criteria[0], MET, "present", ("feature.py",))])
    context = _approved_context(repo, head, record=record)
    monkeypatch.setattr(acceptance_check, "changed_paths_at_head", lambda *_a, **_k: None)

    result = _run_engine_review_loop(context, github=_fake_github(repo, criteria))

    assert result["approved"] is False
    assert f"the changed paths of {head} against main could not be read" in result["error"]
    assert "unmet" not in result["error"]


@pytest.mark.parametrize(
    ("resolved_base", "recorded_base"),
    [("release", "main"), (None, "main"), (None, "release")],
    ids=["base_of_a_pull_request_target", "branch_target_recorded_against_main", "branch_target_recorded_at_the_base"],
)
@pytest.mark.parametrize("has_record", [True, False], ids=["reused_record", "fresh_check"])
def test_a_resume_reads_the_changed_paths_against_the_pull_request_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved_base: str | None, recorded_base: str, has_record: bool
) -> None:
    from sandbox_executor.flow.review import acceptance_resume
    from sandbox_executor.review_target import ReviewTarget

    repo, release_head = _init_repo(tmp_path)
    _git(repo, "branch", "release", release_head)
    (repo / "change.py").write_text("z = 3\n", encoding="utf-8")
    _git(repo, "add", "change.py")
    _git(repo, "commit", "-q", "-m", "change")
    head = _git(repo, "rev-parse", "HEAD")
    criteria = ["Add `change.py`", "Add `feature.py`"]
    judged = [CriterionVerdict(text, MET, "present", ("change.py",)) for text in criteria]
    context = _approved_context(repo, head, record=acceptance_record(head, criteria, judged) if has_record else None)
    context.stage_results["review"].payload["consensus"]["base_branch"] = recorded_base
    reviewed = ReviewTarget(raw="feature", head_branch="feature", head_sha=head, base_branch=resolved_base)
    monkeypatch.setattr(acceptance_resume, "_resolve_reviewed_target", lambda *_a, **_k: (reviewed, None))
    judged_bases: list[str] = []

    def _check(_ctx: FlowContext, target: Any, asked: list[str], base: str) -> dict[str, Any]:
        judged_bases.append(base)
        return {
            "status": "ok",
            "head_sha": target.head_sha,
            "verdicts": [{"criterion": c, "verdict": MET, "reason": "ok", "evidence": ["change.py"]} for c in asked],
        }

    result = _run_engine_review_loop(
        context, github=_fake_github(repo, criteria, pr_base="release"), run_acceptance_check_fn=_check
    )

    if recorded_base == "release":
        left_open = [(criteria[1], "open for a person: feature.py")]
        assert unmet_in_record(result["consensus"][ACCEPTANCE_RECORD_KEY]) == left_open and result["approved"] is True
        assert judged_bases == ([] if has_record else ["release"])
        assert result["consensus"]["base_branch"] == "release"
    else:
        assert result["consensus"]["approved"] is False
        assert judged_bases == []
        assert ACCEPTANCE_RECORD_KEY not in result["consensus"]
        assert context.stage_results["review"].payload["consensus"]["status"] == "base_changed"


@pytest.mark.parametrize("has_record", [True, False], ids=["reused_record", "fresh_check"])
def test_an_approved_resume_records_the_base_it_evaluated_against(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_record: bool
) -> None:
    from tests.review_fakes import FakeEnsemble

    _restore_real_review_helpers(monkeypatch)

    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "-q", "--bare")
    repo, release_head = _init_repo(tmp_path)
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "branch", "release", release_head)
    (repo / "change.py").write_text("z = 3\n", encoding="utf-8")
    _git(repo, "add", "change.py")
    _git(repo, "commit", "-q", "-m", "change")
    _git(repo, "push", "-q", "origin", "main", "release", "feature")
    head = _git(repo, "rev-parse", "HEAD")
    criteria = ["Add `change.py`"]
    record = acceptance_record(head, criteria, [CriterionVerdict(criteria[0], MET, "present", ("change.py",))])
    context = _approved_context(repo, head, record=record if has_record else None, iterations_done=1, max_iterations=3)
    github = _fake_github(repo, criteria, pr_base="release")
    ensemble = FakeEnsemble()

    def _check(_ctx: FlowContext, target: Any, asked: list[str], _base: str) -> dict[str, Any]:
        return {
            "status": "ok",
            "head_sha": target.head_sha,
            "verdicts": [{"criterion": c, "verdict": MET, "reason": "ok", "evidence": ["change.py"]} for c in asked],
        }

    assert acceptance_record_covers_head(context, str(repo), head, github=github) is False
    result = run_review_loop(
        context,
        target="feature",
        max_iterations=2,
        auto_pr=False,
        skip_post=True,
        github=github,
        run_ensemble_fn=ensemble,
        run_acceptance_check_fn=_check,
    )

    assert result["approved"] is True
    assert len(ensemble.calls) == 1
    assert result["consensus"]["base_branch"] == "release"
    against_main = approval_fingerprint_of(str(repo), head, "main")
    against_release = approval_fingerprint_of(str(repo), head, "release")
    assert result["consensus"]["approval_fingerprint"] == against_release != against_main
    context.stage_results["review"].payload["consensus"] = result["consensus"]
    assert acceptance_record_covers_head(context, str(repo), head, github=github) is True


def test_a_resume_after_a_merge_of_main_checks_again_against_the_release_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox_executor.cli.commands._flow_terminal_record import recorded_verdicts

    from tests.review_fakes import FakeEnsemble

    _restore_real_review_helpers(monkeypatch)

    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "-q", "--bare")
    repo, checked = _init_repo(tmp_path)
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "branch", "release", "main")
    _git(repo, "checkout", "-q", "main")
    (repo / "landed.py").write_text("w = 4\n", encoding="utf-8")
    _git(repo, "add", "landed.py")
    _git(repo, "commit", "-q", "-m", "landed on main")
    _git(repo, "checkout", "-q", "feature")
    _git(repo, "merge", "-q", "--no-edit", "main")
    _git(repo, "push", "-q", "origin", "main", "release", "feature")
    merged = _git(repo, "rev-parse", "HEAD")
    criteria = ["Add `feature.py`"]
    record = acceptance_record(checked, criteria, [CriterionVerdict(criteria[0], MET, "present", ("feature.py",))])
    context = _approved_context(repo, checked, record=record, iterations_done=1, max_iterations=3)
    checked_heads: list[str] = []
    ensemble = FakeEnsemble()

    def _check(_ctx: FlowContext, target: Any, asked: list[str], _base: str) -> dict[str, Any]:
        checked_heads.append(target.head_sha)
        return {
            "status": "ok",
            "head_sha": target.head_sha,
            "verdicts": [{"criterion": c, "verdict": MET, "reason": "ok", "evidence": ["feature.py"]} for c in asked],
        }

    result = run_review_loop(
        context,
        target="feature",
        max_iterations=2,
        auto_pr=False,
        skip_post=True,
        github=_fake_github(repo, criteria, pr_base="release"),
        run_ensemble_fn=ensemble,
        run_acceptance_check_fn=_check,
    )

    assert result["approved"] is True
    assert len(ensemble.calls) == 1
    assert result["consensus"]["base_branch"] == "release"
    assert checked_heads == [merged]
    context.stage_results["review"].payload["consensus"] = result["consensus"]
    assert recorded_verdicts(context, str(repo), merged, criteria).missing_cause is None


@pytest.mark.parametrize("has_record", [True, False], ids=["with_record", "without_record"])
def test_standalone_resume_refuses_unreadable_pr_base_with_and_without_record(tmp_path: Path, has_record: bool) -> None:
    repo, head = _init_repo(tmp_path)
    criteria = ["Add `feature.py`"]
    record = acceptance_record(head, criteria, [CriterionVerdict(criteria[0], MET, "present", ("feature.py",))])
    context = _approved_context(repo, head, record=record if has_record else None)
    body = "## Acceptance\n" + "\n".join(f"- [ ] {c}" for c in criteria) + "\n"

    def _run(cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        if cmd[1:3] == ["issue", "view"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps({"body": body, "comments": []}), stderr="")
        if cmd[1:3] == ["pr", "view"] and cmd[-1] == "baseRefName":
            return SimpleNamespace(returncode=1, stdout="", stderr="gh api error")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    github = GitHubAdapter(str(repo), run=_run, which=lambda _: "/usr/bin/gh")
    result = _run_engine_review_loop(context, github=github)

    assert result["approved"] is False
    assert result["consensus"]["halt_kind"] == "resourcing"
    assert "base branch" in result["error"]


def test_standalone_resume_rejects_empty_evidence_and_rechecks_legacy_record(tmp_path: Path) -> None:
    repo, head = _init_repo(tmp_path)
    criteria = ["Add `feature.py`"]
    legacy_record = {
        "head_sha": head,
        "criteria": criteria,
        "verdicts": [{"criterion": criteria[0], "verdict": MET, "reason": "present"}],
    }
    context = _approved_context(repo, head, record=legacy_record, iterations_done=3, max_iterations=3)
    calls: list[list[str]] = []

    def _empty_evidence_check(_ctx: FlowContext, target: Any, asked: list[str], _base: str) -> dict[str, Any]:
        calls.append(list(asked))
        return {
            "status": "ok",
            "head_sha": target.head_sha,
            "verdicts": [{"criterion": c, "verdict": MET, "reason": "ok", "evidence": []} for c in asked],
        }

    halted = _run_engine_review_loop(
        context, github=_fake_github(repo, criteria), run_acceptance_check_fn=_empty_evidence_check
    )
    assert calls == [criteria]
    assert halted["approved"] is False
    assert "met verdict cited no evidence" in halted["error"]


def test_run_review_loop_preserves_prior_acceptance_record_when_halting_before_check(tmp_path: Path) -> None:
    from sandbox_executor.acceptance_contract import UNMET

    from tests.review_fakes import FakeEnsemble, objecting_reviewer, with_clean_peers
    from tests.review_loop_stubs import _LoopStubs

    repo, head = _init_repo(tmp_path)
    criteria = ["Add `feature.py`"]
    prior_record = acceptance_record(head, criteria, [CriterionVerdict(criteria[0], UNMET, "missing branch")])
    context = _approved_context(repo, head, record=prior_record, iterations_done=1, max_iterations=2)
    context.stage_results["review"].status = StageStatus.FAILED
    context.stage_results["review"].payload["consensus"]["approved"] = False
    stubs = _LoopStubs()
    stubs.github.available = True

    with stubs:
        result = run_review_loop(
            context,
            target="feature",
            max_iterations=1,
            auto_pr=False,
            skip_post=True,
            github=_fake_github(repo, criteria),
            run_ensemble_fn=FakeEnsemble(lambda _size: with_clean_peers([objecting_reviewer(1)])),
        )

    assert result["approved"] is False
    assert result["consensus"][ACCEPTANCE_RECORD_KEY] == prior_record


def test_engine_review_loop_preserves_acceptance_record_on_budget_exhaustion(tmp_path: Path) -> None:
    from sandbox_executor.acceptance_contract import UNMET

    repo, head = _init_repo(tmp_path)
    criteria = ["Add `feature.py`"]
    prior_record = acceptance_record(head, criteria, [CriterionVerdict(criteria[0], UNMET, "still unmet")])
    context = _approved_context(repo, head, record=prior_record, iterations_done=3, max_iterations=3)
    context.stage_results["review"].status = StageStatus.FAILED
    context.stage_results["review"].payload["consensus"]["approved"] = False
    context.stage_results["review"].payload["consensus"].pop("approval_fingerprint", None)

    result = _run_engine_review_loop(context, github=_fake_github(repo, criteria))

    assert result["consensus"]["approved"] is False
    assert result["consensus"][ACCEPTANCE_RECORD_KEY] == prior_record


def test_engine_review_loop_forwards_run_acceptance_check_fn_to_run_review_loop(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from sandbox_executor.flow.review import loop as loop_mod

    repo, head = _init_repo(tmp_path)
    criteria = ["Add `feature.py`"]
    context = _approved_context(repo, head, record=None, iterations_done=0, max_iterations=2)
    context.stage_results["review"].status = StageStatus.FAILED
    context.stage_results["review"].payload["consensus"]["approved"] = False
    context.stage_results["review"].payload["consensus"].pop("approval_fingerprint", None)
    captured: dict[str, Any] = {}

    def _fake_check(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "ok", "head_sha": head, "verdicts": []}

    def _fake_run_review_loop(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        captured["run_acceptance_check_fn"] = kwargs.get("run_acceptance_check_fn")
        return {"consensus": {"approved": True, "iterations": 1, "passes": 1}, "total_iterations": 1}

    monkeypatch.setattr(loop_mod, "run_review_loop", _fake_run_review_loop)

    _run_engine_review_loop(context, github=_fake_github(repo, criteria), run_acceptance_check_fn=_fake_check)

    assert captured["run_acceptance_check_fn"] is _fake_check


def test_drop_stale_unmet_resolves_head_from_resolved_target_when_reviewed_head_missing() -> None:
    from sandbox_executor.acceptance_contract import UNMET
    from sandbox_executor.flow.review.acceptance_check import drop_stale_unmet
    from sandbox_executor.review_report import FindingRow

    record = acceptance_record("old-head", ["Add feature"], [CriterionVerdict("Add feature", UNMET, "no")])
    state = SimpleNamespace(
        acceptance_record=record,
        acceptance_unmet=(("Add feature", "no"),),
        resolved_target=SimpleNamespace(head_sha="new-head"),
        carried_rows=[
            FindingRow("ACC-001-1", "important", "", None, (), "Acceptance criterion unmet: Add feature", "fix"),
            FindingRow("R1-F1", "important", "feature.py", 1, (1,), "Other finding", "fix"),
        ],
    )

    drop_stale_unmet(state)

    assert state.acceptance_unmet == ()
    assert [row.id for row in state.carried_rows] == ["R1-F1"]


def test_resume_drops_stale_carried_acceptance_findings_before_pre_pass(tmp_path: Path, monkeypatch: Any) -> None:
    from sandbox_executor.acceptance_contract import UNMET
    from sandbox_executor.flow.review import loop_iteration
    from sandbox_executor.review_target import ReviewTarget

    from tests.flow.review.test_acceptance_check import AdvancingClock, _issue_cli
    from tests.review_fakes import FakeEnsemble, with_clean_peers
    from tests.review_loop_stubs import _LoopStubs

    repo, old_head = _init_repo(tmp_path)
    (repo / "feature.py").write_text("y = 3\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-q", "-m", "new head")
    new_head = _git(repo, "rev-parse", "HEAD")
    reviewed = ReviewTarget(raw="feature", head_branch="feature", head_sha=new_head)
    monkeypatch.setattr(loop_iteration, "_resolve_reviewed_target", lambda *_a, **_k: (reviewed, None))

    criteria = ["Add `feature.py`"]
    prior_record = acceptance_record(old_head, criteria, [CriterionVerdict(criteria[0], UNMET, "missing value")])
    context = _approved_context(repo, old_head, record=prior_record, iterations_done=1, max_iterations=2)
    context.stage_results["review"].status = StageStatus.FAILED
    context.stage_results["review"].payload["consensus"]["approved"] = False
    context.carried_review_findings = [
        {
            "id": "ACC-001-1",
            "severity": "important",
            "path": "",
            "line": None,
            "reviewers": [],
            "summary": f"Acceptance criterion unmet: {criteria[0]}",
            "recommendation": "fix it",
        },
        {
            "id": "R1-F1",
            "severity": "important",
            "path": "feature.py",
            "line": 1,
            "reviewers": [1],
            "summary": "Check edge case",
            "recommendation": "handle it",
        },
    ]
    resolver_batches: list[list[str]] = []

    def _resolver(*, findings: Any, **_kwargs: Any) -> dict[str, Any]:
        resolver_batches.append([f.id for f in findings])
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

    timing = AdvancingClock()

    def _check(_ctx: FlowContext, target: Any, asked: list[str], _base: str) -> dict[str, Any]:
        return {
            "status": "ok",
            "head_sha": target.head_sha,
            "verdicts": [
                {"criterion": c, "verdict": MET, "reason": "present in diff", "evidence": ["feature.py"]} for c in asked
            ],
        }

    stubs = _LoopStubs()
    stubs.github.available = True
    stubs.github.cli = _issue_cli(f"## Acceptance\n- [ ] {criteria[0]}\n")
    with stubs:
        result = run_review_loop(
            context,
            target="feature",
            max_iterations=1,
            auto_pr=False,
            skip_post=True,
            run_ensemble_fn=FakeEnsemble(lambda _size: with_clean_peers([])),
            run_resolver_fn=_resolver,
            run_acceptance_check_fn=_check,
            clock=timing.clock,
            sleep=timing.sleep,
            ci_wait_budget=30.0,
        )

    assert resolver_batches == [["R1-F1"]]
    assert result["approved"] is True
    assert result["consensus"][ACCEPTANCE_RECORD_KEY]["head_sha"] != old_head
