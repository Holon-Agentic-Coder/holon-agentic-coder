from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sandbox_executor.acceptance_contract import (
    ACCEPTANCE_RECORD_KEY,
    MET,
    NOT_SHOWN_BY_DIFF,
    CriterionVerdict,
    acceptance_record,
)
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github.adapter import GitHubAdapter
from sandbox_executor.flow.review.approval_fingerprint import approval_fingerprint_of
from sandbox_executor.flow.review.loop import _run_engine_review_loop, run_review_loop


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


def _fake_github(repo: Path, criteria: list[str]) -> GitHubAdapter:
    body = "## Acceptance\n" + "\n".join(f"- [ ] {c}" for c in criteria) + "\n"

    def _run(cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        if cmd[1:3] == ["issue", "view"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps({"body": body, "comments": []}), stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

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
        payload={"consensus": consensus, "pr": {"pr_number": 99}},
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


def test_not_shown_by_diff_judge_never_calls_resolver_or_burns_cap(tmp_path: Path) -> None:
    repo, head = _init_repo(tmp_path)
    criteria = ["`uv run pytest` passes", "Verify live staging deployment responds 200"]
    context = _approved_context(repo, head, record=None, iterations_done=3, max_iterations=3)
    resolver_calls: list[int] = []

    def _resolver(*_args: Any, **_kwargs: Any) -> Any:
        resolver_calls.append(1)
        raise AssertionError("resolver must not be called for not shown by a diff")

    def _check(_ctx: FlowContext, target: Any, asked: list[str], _base: str) -> dict[str, Any]:
        return {
            "status": "ok",
            "head_sha": target.head_sha,
            "verdicts": [
                {"criterion": c, "verdict": NOT_SHOWN_BY_DIFF, "reason": "requires runtime execution"} for c in asked
            ],
        }

    result = run_review_loop(
        context,
        target="feature",
        auto_pr=False,
        skip_post=True,
        github=_fake_github(repo, criteria),
        run_resolver_fn=_resolver,
        run_acceptance_check_fn=_check,
    )

    assert result["approved"] is True
    assert resolver_calls == []
    verdicts = result["consensus"][ACCEPTANCE_RECORD_KEY]["verdicts"]
    assert [v["verdict"] for v in verdicts] == [NOT_SHOWN_BY_DIFF, NOT_SHOWN_BY_DIFF]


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


def test_resume_drops_stale_carried_acceptance_findings_before_pre_pass(tmp_path: Path) -> None:
    from sandbox_executor.acceptance_contract import UNMET

    from tests.flow.review.test_acceptance_check import AdvancingClock, _issue_cli
    from tests.review_fakes import FakeEnsemble, with_clean_peers
    from tests.review_loop_stubs import _LoopStubs

    repo, old_head = _init_repo(tmp_path)
    (repo / "feature.py").write_text("y = 3\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-q", "-m", "new head")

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
