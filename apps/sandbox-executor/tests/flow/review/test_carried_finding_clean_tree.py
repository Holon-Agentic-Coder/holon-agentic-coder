from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from pathlib import Path

import pytest
from sandbox_executor.flow import (
    FlowContext,
    FlowStage,
    StageResult,
    StageStatus,
    load_checkpoint,
    local_tests_ci_status,
    save_checkpoint,
    serialize_open,
)
from sandbox_executor.flow.review import carried_findings, ledger_commit
from sandbox_executor.flow.review.loop import _run_engine_review_loop, run_review_loop
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.review_ensemble import (
    ConsensusVerdict,
    ParsedTrailer,
    ReviewCounts,
    ReviewerResult,
    ReviewerVerdict,
    serialize_review_outcome,
)
from sandbox_executor.review_report import FindingDisposition, FindingRow
from sandbox_executor.review_target import ReviewTarget
from sandbox_executor.worktree_head import restore_branch

from tests.flow.helpers import _git
from tests.review_flow_repo import build_flow_worktree, ledger_commits
from tests.review_loop_stubs import EXEC_TARGET, FakeGitHub, ci_checks_payload, merge_view
from tests.test_review_dispatch import _host_loop_patches, _make_context

HEAD_A = "a" * 40
HEAD_B = "b" * 40
CLEAN_TREE_ERROR = "Resolver commit failed: nothing to commit, working tree clean"
CI_FINDING = FindingRow("FIND-CI-001", "important", "", None, (), "CI checks failed: pytest", "Fix CI.")
CI_FINDING_2 = FindingRow("FIND-CI-002", "important", "", None, (), "CI checks failed: lint", "Fix lint.")
CODE_FINDING = FindingRow("R1-F1", "important", "src/app.py", 10, (1,), "missing guard", "Add guard.")


def _approving_reviewers() -> tuple[list[ReviewerResult], ConsensusVerdict]:
    clean = ParsedTrailer(ReviewerVerdict.APPROVED, ReviewCounts(), ())
    reviewers = [ReviewerResult.completed(i, "test-agent", "test-model", f"r{i}.md", "", clean) for i in (1, 2, 3)]
    return reviewers, ConsensusVerdict.APPROVED


def _dispatcher(log: list[str], error: str | None) -> Callable[..., int]:
    def fake_dispatcher(_role, _runner, _model, positional_args, **kwargs):
        result_file = Path(kwargs["result_file"])
        if "--resolve" in positional_args:
            findings = json.loads(result_file.read_text(encoding="utf-8")).get("findings", [])
            log.append("resolver:" + ",".join(f["id"] for f in findings))
            payload = {
                "resolver": True,
                "dispositions": [],
                "error": error,
                "exit_code": 1 if error else 0,
                "output_tail": error or "",
            }
            result_file.write_text(json.dumps(payload), encoding="utf-8")
            return 1 if error else 0
        log.append("ensemble")
        reviewers, verdict = _approving_reviewers()
        result_file.write_text(json.dumps(serialize_review_outcome(reviewers, verdict)), encoding="utf-8")
        return 0

    return fake_dispatcher


GREEN_CI = {
    "available": True,
    "all_passed": True,
    "failed": 0,
    "pending": 0,
    "passed": 1,
    "total": 1,
    "source": "github_cli",
    "measured": True,
}
RED_CI = {
    "available": True,
    "all_passed": False,
    "failed": 1,
    "pending": 0,
    "passed": 0,
    "total": 1,
    "source": "github_cli",
    "measured": True,
}


def _run_with_seams(
    ctx: FlowContext,
    monkeypatch: pytest.MonkeyPatch,
    *,
    head_sha: str = HEAD_A,
    ci_statuses: list[dict] | None = None,
    sync_fn: Callable[..., tuple[ReviewTarget | None, str | None]] | None = None,
) -> dict:
    statuses = list(ci_statuses or [GREEN_CI])
    idx = 0

    def fake_probe(*_args, **_kwargs):
        nonlocal idx
        current = statuses[min(idx, len(statuses) - 1)]
        idx += 1
        return dict(current)

    target_obj = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=head_sha)
    default_sync = sync_fn or (lambda _ctx, tgt, _tb, _it: (tgt, None))
    patches = list(_host_loop_patches())
    for p in patches:
        p.start()
    try:
        with monkeypatch.context() as mp:
            mp.setattr(
                "sandbox_executor.flow.review.loop_iteration._resolve_reviewed_target",
                lambda *_a, **_kw: (target_obj, None),
            )
            mp.setattr("sandbox_executor.flow.review.loop_runtime.probe_ci_checks", fake_probe)
            mp.setattr("sandbox_executor.flow.review.loop_iteration.sync_after_resolver_turn", default_sync)
            mp.setattr(
                "sandbox_executor.flow.review.loop_iteration._commit_pending_ledger_rows", lambda *_a, **_kw: None
            )
            mp.setattr(
                "sandbox_executor.flow.review.loop_finalize._commit_pending_ledger_rows", lambda *_a, **_kw: None
            )
            mp.setattr("sandbox_executor.flow.review.resolver.push_commit", lambda *_a, **_kw: None)
            return _run_engine_review_loop(ctx)
    finally:
        for p in reversed(patches):
            p.stop()


def test_stale_ci_finding_cleared_when_ci_is_already_green(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    log: list[str] = []
    ctx = _make_context(tmp_path, dispatcher=_dispatcher(log, CLEAN_TREE_ERROR), intent_data={"slug": "ci-green"})
    ctx.carried_review_findings = serialize_open([CI_FINDING], {})

    res = _run_with_seams(ctx, monkeypatch)

    assert log == ["ensemble"]
    assert res["resolver_error"] is None
    assert res["blocked_on"] is None
    assert res["consensus"]["approved"] is True
    assert ctx.carried_review_findings == []


def test_stale_ci_finding_cleared_after_target_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    log: list[str] = []
    ctx = _make_context(tmp_path, dispatcher=_dispatcher(log, CLEAN_TREE_ERROR), intent_data={"slug": "ci-sync"})
    ctx.carried_review_findings = serialize_open([CI_FINDING], {})
    ci_statuses = [RED_CI, RED_CI, GREEN_CI, GREEN_CI]

    def sync_advances(_ctx, tgt: ReviewTarget, _tb: str, _it: int) -> tuple[ReviewTarget, None]:
        return dataclasses.replace(tgt, head_sha=HEAD_B), None

    res = _run_with_seams(ctx, monkeypatch, head_sha=HEAD_A, ci_statuses=ci_statuses, sync_fn=sync_advances)

    assert log == ["resolver:FIND-CI-001", "ensemble"]
    assert res["resolver_error"] is None
    assert res["blocked_on"] is None
    assert res["consensus"]["approved"] is True
    assert res["consensus"]["target_commit"] == HEAD_B
    assert ctx.carried_review_findings == []


def test_non_green_ci_finding_halts_once_with_blocked_on_and_resumes_without_looping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    red_ci = [RED_CI]
    log1: list[str] = []
    ctx = _make_context(tmp_path, dispatcher=_dispatcher(log1, CLEAN_TREE_ERROR), intent_data={"slug": "ci-red"})
    ctx.carried_review_findings = serialize_open([CI_FINDING], {})

    res1 = _run_with_seams(ctx, monkeypatch, head_sha=HEAD_A, ci_statuses=red_ci)

    assert log1 == ["resolver:FIND-CI-001"]
    assert res1["resolver_error"] is None
    assert res1["blocked_on"] is not None
    assert res1["blocked_on"]["head_sha"] == HEAD_A
    assert res1["blocked_on"]["finding_ids"] == ["FIND-CI-001"]
    assert res1["consensus"]["approved"] is False
    assert res1["consensus"]["passes"] == 0
    assert [f["id"] for f in ctx.carried_review_findings] == ["FIND-CI-001"]

    ckpt = save_checkpoint(ctx)
    resumed = load_checkpoint(ckpt).context
    log2: list[str] = []
    resumed.dispatcher = _dispatcher(log2, CLEAN_TREE_ERROR)

    res2 = _run_with_seams(resumed, monkeypatch, head_sha=HEAD_A, ci_statuses=red_ci)

    assert log2 == []
    assert res2["resolver_error"] is None
    assert res2["blocked_on"]["head_sha"] == HEAD_A
    assert res2["consensus"]["approved"] is False
    assert res2["consensus"]["passes"] == 0

    log3: list[str] = []
    resumed.dispatcher = _dispatcher(log3, CLEAN_TREE_ERROR)
    res3 = _run_with_seams(resumed, monkeypatch, head_sha=HEAD_B)

    assert log3 == ["ensemble"]
    assert res3["blocked_on"] is None
    assert res3["consensus"]["approved"] is True
    assert resumed.carried_review_findings == []


def test_blocked_on_sole_ci_finding_clears_and_skips_resolver_when_ci_turns_green(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    log1: list[str] = []
    ctx = _make_context(tmp_path, dispatcher=_dispatcher(log1, CLEAN_TREE_ERROR), intent_data={"slug": "ci-unblock"})
    ctx.carried_review_findings = serialize_open([CI_FINDING], {})

    res1 = _run_with_seams(ctx, monkeypatch, head_sha=HEAD_A, ci_statuses=[RED_CI])

    assert log1 == ["resolver:FIND-CI-001"]
    assert res1["blocked_on"]["head_sha"] == HEAD_A

    ckpt = save_checkpoint(ctx)
    resumed = load_checkpoint(ckpt).context
    log2: list[str] = []
    resumed.dispatcher = _dispatcher(log2, CLEAN_TREE_ERROR)

    res2 = _run_with_seams(resumed, monkeypatch, head_sha=HEAD_A, ci_statuses=[GREEN_CI])

    assert log2 == ["ensemble"]
    assert res2["blocked_on"] is None
    assert "blocked_on" not in resumed.review_state
    assert res2["consensus"]["approved"] is True
    assert resumed.carried_review_findings == []


def test_stale_ci_finding_cleared_after_error_free_resolver_when_ci_turns_green(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    log: list[str] = []
    ctx = _make_context(tmp_path, dispatcher=_dispatcher(log, None), intent_data={"slug": "ci-post-resolver"})
    ctx.carried_review_findings = serialize_open([CI_FINDING], {})

    res = _run_with_seams(ctx, monkeypatch, head_sha=HEAD_A, ci_statuses=[RED_CI, GREEN_CI, GREEN_CI])

    assert log == ["resolver:FIND-CI-001", "ensemble"]
    assert res["consensus"]["approved"] is True
    assert res["no_convergence"] is False
    assert res["blocked_on"] is None
    assert ctx.carried_review_findings == []


@pytest.mark.parametrize(
    "status",
    [
        local_tests_ci_status(),
        {**GREEN_CI, "measured": False},
        {**GREEN_CI, "total": 0},
        {**GREEN_CI, "total": None},
    ],
)
def test_non_github_or_unmeasured_or_empty_ci_is_not_green(status: dict):
    assert carried_findings._ci_status_is_green(status) is False


def test_local_tests_fallback_halts_with_blocked_on_instead_of_clearing_ci_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    log: list[str] = []
    ctx = _make_context(tmp_path, dispatcher=_dispatcher(log, CLEAN_TREE_ERROR), intent_data={"slug": "ci-fallback"})
    ctx.carried_review_findings = serialize_open([CI_FINDING], {})

    res = _run_with_seams(ctx, monkeypatch, head_sha=HEAD_A, ci_statuses=[local_tests_ci_status()])

    assert log == ["resolver:FIND-CI-001"]
    assert res["resolver_error"] is None
    assert res["blocked_on"] is not None
    assert res["blocked_on"]["head_sha"] == HEAD_A
    assert res["blocked_on"]["finding_ids"] == ["FIND-CI-001"]
    assert res["consensus"]["approved"] is False
    assert res["consensus"]["passes"] == 0
    assert [f["id"] for f in ctx.carried_review_findings] == ["FIND-CI-001"]


def test_non_ci_carried_finding_clean_tree_halts_once_with_blocked_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    log1: list[str] = []
    ctx = _make_context(tmp_path, dispatcher=_dispatcher(log1, CLEAN_TREE_ERROR), intent_data={"slug": "code-clean"})
    ctx.carried_review_findings = serialize_open([CODE_FINDING], {})

    res1 = _run_with_seams(ctx, monkeypatch, head_sha=HEAD_A)

    assert log1 == ["resolver:R1-F1"]
    assert res1["resolver_error"] is None
    assert res1["blocked_on"]["finding_ids"] == ["R1-F1"]
    assert res1["consensus"]["approved"] is False
    assert res1["consensus"]["passes"] == 0

    ckpt = save_checkpoint(ctx)
    resumed = load_checkpoint(ckpt).context
    log2: list[str] = []
    resumed.dispatcher = _dispatcher(log2, CLEAN_TREE_ERROR)

    res2 = _run_with_seams(resumed, monkeypatch, head_sha=HEAD_A)

    assert log2 == []
    assert res2["resolver_error"] is None
    assert res2["blocked_on"]["finding_ids"] == ["R1-F1"]
    assert res2["consensus"]["passes"] == 0


def _origin_tip(origin: Path, branch: str = EXEC_TARGET) -> str:
    return _git(origin, "rev-parse", f"refs/heads/{branch}")


def _real_git_repo(tmp_path: Path) -> tuple[Path, Path, str]:
    origin, work = build_flow_worktree(tmp_path)
    _git(work, "push", "-q", "origin", "main:refs/heads/I-100-intent/P-200-plan/_")
    _git(work, "fetch", "-q", "origin")
    return origin, work, _git(work, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("error_text", "finding"),
    [
        ("You've hit your session limit", CODE_FINDING),
        (CLEAN_TREE_ERROR, CODE_FINDING),
    ],
)
def test_zero_ledger_commits_or_pushes_on_pre_iteration_failure_or_blocked_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_text: str,
    finding: FindingRow,
):
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    origin, work, head_before = _real_git_repo(tmp_path)
    origin_before = _origin_tip(origin)
    github = FakeGitHub(standing_view=merge_view(), checks=ci_checks_payload(passed=1), head_sha=head_before)
    log: list[str] = []
    ctx = FlowContext(
        repo_dir=str(work),
        execution_branch=EXEC_TARGET,
        token_reduce=False,
        intent_data={"slug": "no-empty-ledger"},
        carried_review_findings=serialize_open([finding], {}),
        dispatcher=_dispatcher(log, error_text),
    )
    target_obj = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=head_before)
    monkeypatch.setattr(
        "sandbox_executor.flow.review.loop_iteration._resolve_reviewed_target",
        lambda *_a, **_kw: (target_obj, None),
    )
    res = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=3, auto_pr=False, skip_post=True, github=github)
    ledger_commit._close_review_stage(ctx, [EXEC_TARGET], restore_branch)

    assert log == [f"resolver:{finding.id}"]
    assert res["consensus"]["passes"] == 0
    assert res["consensus"]["approved"] is False
    assert _git(work, "rev-parse", "HEAD") == head_before
    assert _origin_tip(origin) == origin_before
    assert ledger_commits(work) == []


def test_normal_iteration_ledger_commit_still_works_after_cleared_suppression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    origin, work, head_before = _real_git_repo(tmp_path)
    github = FakeGitHub(standing_view=merge_view(), checks=ci_checks_payload(passed=1), head_sha=head_before)
    log: list[str] = []
    ctx = FlowContext(
        repo_dir=str(work),
        execution_branch=EXEC_TARGET,
        token_reduce=False,
        intent_data={"slug": "recover-ledger"},
        carried_review_findings=serialize_open([CODE_FINDING], {}),
        dispatcher=_dispatcher(log, CLEAN_TREE_ERROR),
    )
    target_obj = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=head_before)
    monkeypatch.setattr(
        "sandbox_executor.flow.review.loop_iteration._resolve_reviewed_target",
        lambda *_a, **_kw: (target_obj, None),
    )
    run_review_loop(ctx, target=EXEC_TARGET, max_iterations=3, auto_pr=False, skip_post=True, github=github)
    ledger_commit._close_review_stage(ctx, [EXEC_TARGET], restore_branch)
    assert ledger_commits(work) == []

    ctx.carried_review_findings = []
    ctx.stage_results["execute"] = StageResult(
        stage=FlowStage.EXECUTE,
        status=StageStatus.SUCCESS,
        payload={"head_sha": "stage3-head", "test_pass_rate": 1.0, "exit_code": 0},
    )
    monkeypatch.setattr("sandbox_executor.flow.review.loop_runtime.probe_ci_checks", lambda *_a, **_kw: dict(GREEN_CI))
    res = run_review_loop(ctx, target=EXEC_TARGET, max_iterations=3, auto_pr=False, skip_post=True, github=github)
    ledger_commit._close_review_stage(ctx, [EXEC_TARGET], restore_branch)

    assert res["consensus"]["approved"] is True
    assert len(ledger_commits(work)) >= 1
    assert _origin_tip(origin) == _git(work, "rev-parse", "HEAD")


def test_in_loop_clears_sole_pure_ci_carried_finding_on_green_ci(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    log: list[str] = []
    ctx = _make_context(tmp_path, dispatcher=_dispatcher(log, None), intent_data={"slug": "inloop-pure-ci"})

    res = _run_with_seams(ctx, monkeypatch, head_sha=HEAD_A, ci_statuses=[RED_CI, RED_CI, GREEN_CI])

    assert log == ["ensemble", "resolver:FIND-CI-001", "ensemble"]
    assert res["consensus"]["approved"] is True
    assert res["consensus"]["passes"] == 2
    assert res["no_convergence"] is False
    assert res["blocked_on"] is None
    assert ctx.carried_review_findings == []
    assert any("Cleared stale CI carried finding FIND-CI-001 in loop" in line for line in ctx.logs)


def test_in_loop_clears_sole_mixed_local_test_and_ci_finding_on_green_ci(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    seen_summaries: list[str] = []

    def dispatcher(_role, _runner, _model, positional_args, **kwargs):
        result_file = Path(kwargs["result_file"])
        if "--resolve" in positional_args:
            findings = json.loads(result_file.read_text(encoding="utf-8")).get("findings", [])
            seen_summaries.extend(str(f.get("summary") or "") for f in findings)
            payload = {"resolver": True, "dispositions": [], "error": None, "exit_code": 0, "output_tail": ""}
            result_file.write_text(json.dumps(payload), encoding="utf-8")
            return 0
        reviewers, verdict = _approving_reviewers()
        result_file.write_text(json.dumps(serialize_review_outcome(reviewers, verdict)), encoding="utf-8")
        return 0

    mixed_red_ci = {
        **RED_CI,
        "checks": [{"name": "pytest", "state": "FAILURE", "bucket": "fail"}],
        "test_failure": {
            "classification": "regression",
            "failing_ids": ["tests/test_sample.py::test_mixed"],
            "excerpts": {"tests/test_sample.py::test_mixed": "AssertionError"},
        },
    }
    ctx = _make_context(tmp_path, dispatcher=dispatcher, intent_data={"slug": "inloop-mixed-ci"})

    res = _run_with_seams(ctx, monkeypatch, head_sha=HEAD_A, ci_statuses=[mixed_red_ci, mixed_red_ci, GREEN_CI])

    assert any("Local tests failed" in s and "Failed CI checks: pytest" in s for s in seen_summaries)
    assert res["consensus"]["approved"] is True
    assert res["consensus"]["passes"] == 2
    assert res["no_convergence"] is False
    assert res["blocked_on"] is None
    assert ctx.carried_review_findings == []
    assert any("Cleared stale CI carried finding FIND-CI-001 in loop" in line for line in ctx.logs)


@pytest.mark.parametrize(
    ("carried_rows", "ci_status", "ci_finding"),
    [
        ([CI_FINDING, CODE_FINDING], GREEN_CI, False),
        ([CI_FINDING], RED_CI, False),
        ([CI_FINDING], local_tests_ci_status(), False),
        ([CI_FINDING], {**GREEN_CI, "measured": False}, False),
        ([CI_FINDING], GREEN_CI, True),
    ],
)
def test_in_loop_preserves_carried_finding_when_mixed_or_ci_not_green(
    tmp_path: Path,
    carried_rows: list[FindingRow],
    ci_status: dict,
    ci_finding: bool,
):
    ctx = _make_context(tmp_path, intent_data={"slug": "inloop-preserve"})
    state = _ReviewLoopState.create(1, 3, False)
    state.carried_rows = list(carried_rows)
    state.iter_findings = list(carried_rows)
    state.last_ci_status = dict(ci_status)

    cleared = carried_findings._clear_stale_ci_in_loop(ctx, state, ci_finding)

    assert cleared is False
    assert state.carried_rows == carried_rows
    assert state.iter_findings == carried_rows


def _applied_clean_tree_dispatcher(log: list[str]) -> Callable[..., int]:
    def fake_dispatcher(_role, _runner, _model, positional_args, **kwargs):
        result_file = Path(kwargs["result_file"])
        if "--resolve" in positional_args:
            findings = json.loads(result_file.read_text(encoding="utf-8")).get("findings", [])
            log.append("resolver:" + ",".join(f["id"] for f in findings))
            dispositions = [{"id": f["id"], "disposition": "applied"} for f in findings]
            payload = {
                "resolver": True,
                "dispositions": dispositions,
                "head_sha": "",
                "error": None,
                "exit_code": 0,
                "output_tail": "",
            }
            result_file.write_text(json.dumps(payload), encoding="utf-8")
            return 0
        log.append("ensemble")
        reviewers, verdict = _approving_reviewers()
        result_file.write_text(json.dumps(serialize_review_outcome(reviewers, verdict)), encoding="utf-8")
        return 0

    return fake_dispatcher


def test_multiple_stale_ci_findings_cleared_before_resolver_when_ci_is_green(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    log: list[str] = []
    ctx = _make_context(tmp_path, dispatcher=_dispatcher(log, CLEAN_TREE_ERROR), intent_data={"slug": "multi-ci-green"})
    ctx.carried_review_findings = serialize_open([CI_FINDING, CI_FINDING_2], {})

    res = _run_with_seams(ctx, monkeypatch, head_sha=HEAD_A, ci_statuses=[GREEN_CI])

    assert log == ["ensemble"]
    assert res["resolver_error"] is None
    assert res["blocked_on"] is None
    assert res["consensus"]["approved"] is True
    assert ctx.carried_review_findings == []
    assert any("Cleared stale CI carried findings FIND-CI-001, FIND-CI-002" in line for line in ctx.logs)


def test_multiple_stale_ci_findings_cleared_after_target_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    log: list[str] = []
    ctx = _make_context(tmp_path, dispatcher=_dispatcher(log, CLEAN_TREE_ERROR), intent_data={"slug": "multi-ci-sync"})
    ctx.carried_review_findings = serialize_open([CI_FINDING, CI_FINDING_2], {})

    def sync_advances(_ctx, tgt: ReviewTarget, _tb: str, _it: int) -> tuple[ReviewTarget, None]:
        return dataclasses.replace(tgt, head_sha=HEAD_B), None

    res = _run_with_seams(
        ctx,
        monkeypatch,
        head_sha=HEAD_A,
        ci_statuses=[RED_CI, RED_CI, GREEN_CI, GREEN_CI],
        sync_fn=sync_advances,
    )

    assert log == ["resolver:FIND-CI-001,FIND-CI-002", "ensemble"]
    assert res["resolver_error"] is None
    assert res["blocked_on"] is None
    assert res["consensus"]["approved"] is True
    assert res["consensus"]["target_commit"] == HEAD_B
    assert ctx.carried_review_findings == []
    assert any("Cleared stale CI carried findings FIND-CI-001, FIND-CI-002" in line for line in ctx.logs)


def test_in_loop_clears_multiple_stale_ci_carried_findings_on_green_ci(tmp_path: Path):
    ctx = _make_context(tmp_path, intent_data={"slug": "inloop-multi-ci"})
    state = _ReviewLoopState.create(1, 3, False)
    state.carried_rows = [CI_FINDING, CI_FINDING_2]
    state.iter_findings = [CI_FINDING, CI_FINDING_2, CODE_FINDING]
    state.pending_dispositions = (
        FindingDisposition(
            CI_FINDING.id, CI_FINDING.severity, CI_FINDING.path, CI_FINDING.line, CI_FINDING.summary, disposition="open"
        ),
        FindingDisposition(
            CI_FINDING_2.id,
            CI_FINDING_2.severity,
            CI_FINDING_2.path,
            CI_FINDING_2.line,
            CI_FINDING_2.summary,
            disposition="open",
        ),
        FindingDisposition(
            CODE_FINDING.id,
            CODE_FINDING.severity,
            CODE_FINDING.path,
            CODE_FINDING.line,
            CODE_FINDING.summary,
            disposition="applied",
            commit_sha=HEAD_A,
        ),
    )
    state.last_ci_status = dict(GREEN_CI)
    state.resolved_target = ReviewTarget(raw=EXEC_TARGET, head_branch=EXEC_TARGET, head_sha=HEAD_A)

    cleared = carried_findings._clear_stale_ci_in_loop(ctx, state, False)

    assert cleared is True
    assert state.carried_rows == []
    assert [d.id for d in state.pending_dispositions] == [CODE_FINDING.id]
    assert [row.id for row in state.iter_findings] == [CODE_FINDING.id]
    assert any("Cleared stale CI carried findings FIND-CI-001, FIND-CI-002 in loop" in line for line in ctx.logs)


def test_mixed_multi_ci_and_code_carried_findings_do_not_auto_clear(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    mixed = [CI_FINDING, CI_FINDING_2, CODE_FINDING]
    log: list[str] = []
    ctx = _make_context(tmp_path, dispatcher=_dispatcher(log, CLEAN_TREE_ERROR), intent_data={"slug": "mixed-multi-ci"})
    ctx.carried_review_findings = serialize_open(mixed, {})

    res = _run_with_seams(ctx, monkeypatch, head_sha=HEAD_A, ci_statuses=[GREEN_CI])

    assert log == ["resolver:FIND-CI-001,FIND-CI-002,R1-F1"]
    assert res["blocked_on"] is not None
    assert res["blocked_on"]["finding_ids"] == ["FIND-CI-001", "FIND-CI-002", "R1-F1"]
    assert res["consensus"]["approved"] is False

    state = _ReviewLoopState.create(1, 3, False)
    state.carried_rows = list(mixed)
    state.iter_findings = list(mixed)
    state.last_ci_status = dict(GREEN_CI)
    assert carried_findings._clear_stale_ci_in_loop(ctx, state, False) is False
    assert state.carried_rows == mixed


@pytest.mark.parametrize("last_reviewed_head", [HEAD_A, ""])
def test_clean_tree_carried_applied_reaches_approved_exit_when_ci_is_green(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, last_reviewed_head: str
):
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    log: list[str] = []
    ctx = _make_context(tmp_path, dispatcher=_applied_clean_tree_dispatcher(log), intent_data={"slug": "clean-applied"})
    ctx.carried_review_findings = serialize_open([CODE_FINDING], {})
    if last_reviewed_head:
        ctx.review_state["delta"] = {"last_reviewed_head": last_reviewed_head}

    res = _run_with_seams(ctx, monkeypatch, head_sha=HEAD_B, ci_statuses=[GREEN_CI, GREEN_CI])

    assert log == ["resolver:R1-F1", "ensemble"]
    assert res["resolver_error"] is None
    assert res["blocked_on"] is None
    assert res["consensus"]["approved"] is True
    assert res["consensus"]["passes"] == 1
    assert ctx.carried_review_findings == []
    assert any("Marked 1 clean-tree carried finding(s) disposed" in line for line in ctx.logs)


@pytest.mark.parametrize("ci_status", [RED_CI, local_tests_ci_status()])
def test_clean_tree_carried_applied_blocks_approval_when_ci_not_green(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ci_status: dict
):
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    log: list[str] = []
    ctx = _make_context(tmp_path, dispatcher=_applied_clean_tree_dispatcher(log), intent_data={"slug": "clean-red"})
    ctx.carried_review_findings = serialize_open([CODE_FINDING], {})
    ctx.review_state["delta"] = {"last_reviewed_head": HEAD_A}

    res = _run_with_seams(ctx, monkeypatch, head_sha=HEAD_B, ci_statuses=[ci_status, GREEN_CI])

    assert res["consensus"]["approved"] is False
    assert any(
        b.endswith("without a resolver outcome (applied with a commit or rejected with a reason): R1-F1")
        for b in res["consensus_blockers"]
    )
    assert not any("Marked 1 clean-tree carried finding(s) disposed" in line for line in ctx.logs)


def test_clean_tree_carried_applied_blocks_approval_on_same_reviewed_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("HOLON_IN_SANDBOX", raising=False)
    monkeypatch.delenv("HOLON_ROLE", raising=False)
    log: list[str] = []
    ctx = _make_context(tmp_path, dispatcher=_applied_clean_tree_dispatcher(log), intent_data={"slug": "same-head"})
    ctx.carried_review_findings = serialize_open([CODE_FINDING], {})
    ctx.review_state["delta"] = {"last_reviewed_head": HEAD_B}

    res = _run_with_seams(ctx, monkeypatch, head_sha=HEAD_B, ci_statuses=[GREEN_CI])

    assert res["consensus"]["approved"] is False
    assert any(
        b.endswith("without a resolver outcome (applied with a commit or rejected with a reason): R1-F1")
        for b in res["consensus_blockers"]
    )
    assert not any("Marked 1 clean-tree carried finding(s) disposed" in line for line in ctx.logs)
