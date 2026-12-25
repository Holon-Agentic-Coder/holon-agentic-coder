from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.review import resolver
from sandbox_executor.flow.stage5 import (
    Stage5Steps,
    _check_stage5_readiness,
    _Stage5TouchSetError,
    run_stage5,
)
from sandbox_executor.flow.stages.touch_set_guard import TOUCH_SET_VIOLATION
from sandbox_executor.flow.trusted_widenings import _record_widening
from sandbox_executor.review_report import FindingRow
from sandbox_executor.review_target import ReviewTarget

from tests.flow.helpers import _configure_identity, _git

INTENT_BRANCH = "I-1795734341-test-failure-record-diagnose-fix"
PLAN_ID = "P-1795734362-CLA-CO5.5"
PLAN_BRANCH = f"{INTENT_BRANCH}/{PLAN_ID}/_"
EXEC_BRANCH = f"{INTENT_BRANCH}/{PLAN_ID}/E-1795734755-CLA-CO5.5/_"

PR_360_INTENT_SCOPE = (
    "apps/sandbox-executor/src/sandbox_executor/entrypoint/test_failure_record.py",
    "apps/sandbox-executor/src/sandbox_executor/entrypoint/test_failure_classify.py",
    "apps/sandbox-executor/src/sandbox_executor/entrypoint/test_failure_loop.py",
    "apps/sandbox-executor/src/sandbox_executor/entrypoint/executor_test_run.py",
    "apps/sandbox-executor/src/sandbox_executor/flow/review/local_tests.py",
    "apps/sandbox-executor/tests/test_test_failure_record.py",
    "apps/sandbox-executor/tests/test_test_failure_classify.py",
    "apps/sandbox-executor/tests/test_test_failure_loop.py",
    "apps/sandbox-executor/tests/flow/test_review_local_tests.py",
    "apps/sandbox-executor/tests/test_executor_test_run.py",
)

PR_360_OUT_OF_SCOPE = (
    "apps/sandbox-executor/src/sandbox_executor/entrypoint/executor/outcome.py",
    "apps/sandbox-executor/src/sandbox_executor/entrypoint/resolver_test_failure.py",
    "apps/sandbox-executor/src/sandbox_executor/entrypoint/review_loop.py",
    "apps/sandbox-executor/src/sandbox_executor/entrypoint/test_measurement.py",
    "apps/sandbox-executor/src/sandbox_executor/flow/conflict_resolver_tiers.py",
    "apps/sandbox-executor/src/sandbox_executor/flow/review/local_test_finding.py",
    "apps/sandbox-executor/src/sandbox_executor/flow/review/loop.py",
    "apps/sandbox-executor/src/sandbox_executor/model_tiers.py",
    "apps/sandbox-executor/tests/conftest.py",
    "apps/sandbox-executor/tests/flow/test_conflict_resolver_tiers.py",
    "apps/sandbox-executor/tests/flow/test_local_test_finding.py",
    "apps/sandbox-executor/tests/flow/test_package_exports.py",
    "apps/sandbox-executor/tests/test_executor_outcome.py",
    "apps/sandbox-executor/tests/test_resolver_test_failure.py",
    "apps/sandbox-executor/tests/test_review_local_test_failure.py",
    "apps/sandbox-executor/tests/test_uv_lock.py",
)


def _commit_files(repo: Path, files: dict[str, str], message: str) -> str:
    for rel, text in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


def _append_plan_row(repo: Path, row: dict[str, object], message: str) -> str:
    ledger = repo / "holon-knowledge" / "ledger" / "plans.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")
    _git(repo, "add", "holon-knowledge/ledger/plans.jsonl")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


def _init_flow_repo(tmp_path: Path, touch_paths: tuple[str, ...]) -> tuple[Path, str]:
    _git(tmp_path, "init", "-q", "-b", "main")
    _configure_identity(tmp_path)
    _commit_files(tmp_path, {"README.md": "init\n"}, "initial")
    _git(tmp_path, "checkout", "-q", "-b", PLAN_BRANCH)
    plan_row = {
        "plan_id": PLAN_ID,
        "intent_branch": INTENT_BRANCH,
        "touch_set": [{"path": path} for path in touch_paths],
        "ledger_revision": 1,
    }
    _append_plan_row(tmp_path, plan_row, "record initial plan touch set")
    origin = tmp_path.with_name(f"{tmp_path.name}-origin.git")
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "remote", "add", "origin", str(origin))
    _git(tmp_path, "push", "-q", "origin", "main", PLAN_BRANCH)
    _git(tmp_path, "checkout", "-q", "-b", EXEC_BRANCH)
    base_sha = _commit_files(tmp_path, {touch_paths[0]: "x = 1\n"}, "in-scope execution commit")
    return tmp_path, base_sha


def _stage5_steps(calibrate: Callable[..., Any]) -> Stage5Steps:
    return Stage5Steps(
        calibrate=calibrate,
        reconcile=lambda *args, **kwargs: {},
        promote=lambda *args, **kwargs: [],
        commit_reconciliation=lambda *args, **kwargs: None,
        commit_promoted=lambda *args, **kwargs: None,
        warn_ledger_failure=lambda *args, **kwargs: None,
    )


@pytest.fixture
def pushes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(resolver, "push_commit", lambda *args: calls.append(args))
    return calls


def test_resolver_refuses_out_of_scope_commit_and_pushes_in_scope_commit(tmp_path: Path, pushes: list):
    repo, base_sha = _init_flow_repo(tmp_path, ("src/allowed.py",))
    ctx = FlowContext(repo_dir=str(repo), plan_branch=PLAN_BRANCH, execution_branch=EXEC_BRANCH)

    in_scope_sha = _commit_files(repo, {"src/allowed.py": "x = 2\n"}, "resolver in-scope fix")
    target = ReviewTarget(raw=EXEC_BRANCH, head_branch=EXEC_BRANCH, head_sha=base_sha)
    assert resolver._push_resolver_head(ctx, target, in_scope_sha, None) == (True, None)
    assert len(pushes) == 1

    out_of_scope_sha = _commit_files(repo, {"src/forbidden.py": "y = 1\n"}, "resolver out-of-scope edit")
    next_target = ReviewTarget(raw=EXEC_BRANCH, head_branch=EXEC_BRANCH, head_sha=in_scope_sha)
    pushed, error = resolver._push_resolver_head(ctx, next_target, out_of_scope_sha, None)
    assert pushed is False
    assert error is not None
    assert TOUCH_SET_VIOLATION in error
    assert "src/forbidden.py" in error
    assert len(pushes) == 1

    skip_ctx = FlowContext(repo_dir=str(repo), plan_branch=PLAN_BRANCH, execution_branch=EXEC_BRANCH, skip_push=True)
    skip_pushed, skip_error = resolver._push_resolver_head(skip_ctx, next_target, out_of_scope_sha, None)
    assert skip_pushed is False
    assert skip_error is not None and TOUCH_SET_VIOLATION in skip_error


def test_resolver_refuses_out_of_scope_earlier_commit_in_multi_commit_range(tmp_path: Path, pushes: list):
    repo, base_sha = _init_flow_repo(tmp_path, ("src/allowed.py",))
    ctx = FlowContext(repo_dir=str(repo), plan_branch=PLAN_BRANCH, execution_branch=EXEC_BRANCH)

    _commit_files(repo, {"src/sneaky.py": "z = 1\n"}, "first resolver commit out of scope")
    head_sha = _commit_files(repo, {"src/allowed.py": "x = 3\n"}, "second resolver commit in scope")
    target = ReviewTarget(raw=EXEC_BRANCH, head_branch=EXEC_BRANCH, head_sha=base_sha)

    pushed, error = resolver._push_resolver_head(ctx, target, head_sha, None)
    assert pushed is False
    assert error is not None
    assert TOUCH_SET_VIOLATION in error
    assert "src/sneaky.py" in error
    assert pushes == []


def test_resolver_pass_injected_seam_refuses_out_of_scope_commit(tmp_path: Path):
    repo, base_sha = _init_flow_repo(tmp_path, ("src/allowed.py",))
    head_sha = _commit_files(repo, {"src/forbidden.py": "y = 1\n"}, "resolver out-of-scope edit")
    ctx = FlowContext(repo_dir=str(repo), plan_branch=PLAN_BRANCH, execution_branch=EXEC_BRANCH)
    target = ReviewTarget(raw=EXEC_BRANCH, head_branch=EXEC_BRANCH, head_sha=base_sha)
    resolver_input = resolver.ResolverInput(findings=())

    outcome = resolver._run_resolver_pass(
        ctx,
        target,
        1,
        resolver_input,
        lambda **_kw: resolver.ResolverOutcome(head_sha=head_sha, pushed=True),
    )
    assert outcome.pushed is False
    assert outcome.dispositions == ()
    assert outcome.error is not None and TOUCH_SET_VIOLATION in outcome.error and "src/forbidden.py" in outcome.error


def test_recorded_replan_widening_touch_set_allows_resolver_and_stage5(tmp_path: Path, pushes: list):
    repo, _execution_sha = _init_flow_repo(tmp_path, ("src/allowed.py",))
    ctx = FlowContext(repo_dir=str(repo), plan_branch=PLAN_BRANCH, execution_branch=EXEC_BRANCH)

    replan_row = {
        "plan_id": PLAN_ID,
        "intent_branch": INTENT_BRANCH,
        "touch_set": [{"path": "src/allowed.py"}, {"path": "src/widened.py"}],
        "ledger_revision": 2,
    }
    base_sha = _append_plan_row(repo, replan_row, "append widening re-plan to plans ledger")
    _record_widening(str(repo), PLAN_ID, ["src/widened.py"], "re-plan widening", "run-1")
    head_sha = _commit_files(repo, {"src/widened.py": "w = 1\n"}, "resolver edits new file")
    target = ReviewTarget(raw=EXEC_BRANCH, head_branch=EXEC_BRANCH, head_sha=base_sha)

    assert resolver._push_resolver_head(ctx, target, head_sha, None) == (True, None)
    assert len(pushes) == 1

    readiness = _check_stage5_readiness(ctx)
    assert readiness.ready is True
    assert readiness.out_of_scope_files == ()

    calibrate_calls: list[dict[str, Any]] = []

    def record_calibrate(**kwargs: Any) -> SimpleNamespace:
        calibrate_calls.append(kwargs)
        return SimpleNamespace(calibrated_branch=None, to_dict=lambda: {})

    outcome = run_stage5(ctx, _stage5_steps(record_calibrate), verdict="success", report_only=True)
    assert len(calibrate_calls) == 1
    assert outcome.readiness["ready"] is True


def test_stage5_refuses_calibration_and_lists_out_of_scope_files(tmp_path: Path):
    repo, _base_sha = _init_flow_repo(tmp_path, ("src/allowed.py",))
    _commit_files(repo, {"src/extra_a.py": "a = 1\n", "src/extra_b.py": "b = 2\n"}, "out of scope edits")
    ctx = FlowContext(target_worktree=str(repo), execution_branch=EXEC_BRANCH, dry_run=True, token_reduce=False)

    readiness = _check_stage5_readiness(ctx)
    assert readiness.ready is False
    assert readiness.reason == TOUCH_SET_VIOLATION
    assert set(readiness.out_of_scope_files) == {"src/extra_a.py", "src/extra_b.py"}
    formatted = "\n".join(readiness.format_lines())
    assert TOUCH_SET_VIOLATION in formatted
    assert "src/extra_a.py" in formatted and "src/extra_b.py" in formatted

    calibrate_calls: list[dict[str, Any]] = []
    with pytest.raises(_Stage5TouchSetError) as exc_info:
        run_stage5(
            ctx,
            _stage5_steps(lambda **kwargs: calibrate_calls.append(kwargs)),
            verdict="success",
            report_only=True,
        )

    assert calibrate_calls == []
    assert exc_info.value.failure_reason == TOUCH_SET_VIOLATION
    assert set(exc_info.value.out_of_scope_files) == {"src/extra_a.py", "src/extra_b.py"}
    logged = "\n".join(ctx.logs)
    assert "src/extra_a.py" in logged and "src/extra_b.py" in logged


def test_pr_360_sixteen_out_of_scope_files_refused_by_resolver_and_stage5(tmp_path: Path, pushes: list):
    assert len(PR_360_INTENT_SCOPE) == 10
    assert len(PR_360_OUT_OF_SCOPE) == 16
    repo, base_sha = _init_flow_repo(tmp_path, PR_360_INTENT_SCOPE)

    in_scope_edits = {path: f"# why: fixture\nVALUE = {idx}\n" for idx, path in enumerate(PR_360_INTENT_SCOPE)}
    out_of_scope_edits = {path: f"# why: fixture\nEXTRA = {idx}\n" for idx, path in enumerate(PR_360_OUT_OF_SCOPE)}
    head_sha = _commit_files(repo, {**in_scope_edits, **out_of_scope_edits}, "reproduce PR 360 diff")

    ctx = FlowContext(
        repo_dir=str(repo),
        plan_branch=PLAN_BRANCH,
        execution_branch=EXEC_BRANCH,
        intent_data={"scope": list(PR_360_INTENT_SCOPE)},
    )
    target = ReviewTarget(raw=EXEC_BRANCH, head_branch=EXEC_BRANCH, head_sha=base_sha)

    pushed, error = resolver._push_resolver_head(ctx, target, head_sha, None)
    assert pushed is False
    assert error is not None and TOUCH_SET_VIOLATION in error
    for path in PR_360_OUT_OF_SCOPE:
        assert path in error
    assert pushes == []

    readiness = _check_stage5_readiness(ctx)
    assert readiness.ready is False
    assert readiness.reason == TOUCH_SET_VIOLATION
    assert set(readiness.out_of_scope_files) == set(PR_360_OUT_OF_SCOPE)
    for in_scope_path in PR_360_INTENT_SCOPE:
        assert in_scope_path not in readiness.out_of_scope_files
    formatted = "\n".join(readiness.format_lines())
    for path in PR_360_OUT_OF_SCOPE:
        assert path in formatted

    calibrate_calls: list[dict[str, Any]] = []
    with pytest.raises(_Stage5TouchSetError) as exc_info:
        run_stage5(
            ctx,
            _stage5_steps(lambda **kwargs: calibrate_calls.append(kwargs)),
            verdict="success",
            report_only=True,
        )
    assert calibrate_calls == []
    assert set(exc_info.value.out_of_scope_files) == set(PR_360_OUT_OF_SCOPE)
    logged = "\n".join(ctx.logs)
    for path in PR_360_OUT_OF_SCOPE:
        assert path in logged


def test_widening_replan_on_plan_branch_beats_inherited_rev1_on_execution_branch(tmp_path: Path, pushes: list):
    repo, base_sha = _init_flow_repo(tmp_path, ("src/allowed.py",))
    _git(repo, "checkout", "-q", PLAN_BRANCH)
    replan_row = {
        "plan_id": PLAN_ID,
        "intent_branch": INTENT_BRANCH,
        "touch_set": [{"path": "src/allowed.py"}, {"path": "src/widened_on_plan.py"}],
        "ledger_revision": 2,
    }
    _append_plan_row(repo, replan_row, "append widening re-plan on plan branch")
    _git(repo, "push", "-q", "origin", PLAN_BRANCH)
    _git(repo, "checkout", "-q", EXEC_BRANCH)
    head_sha = _commit_files(repo, {"src/widened_on_plan.py": "w = 1\n"}, "edit widened file on exec branch")

    ctx = FlowContext(repo_dir=str(repo), plan_branch=PLAN_BRANCH, execution_branch=EXEC_BRANCH)
    target = ReviewTarget(raw=EXEC_BRANCH, head_branch=EXEC_BRANCH, head_sha=base_sha)
    assert resolver._push_resolver_head(ctx, target, head_sha, None) == (True, None)
    assert len(pushes) == 1
    assert _check_stage5_readiness(ctx).ready is True


def test_resolver_handles_clean_merge_without_false_positive_and_catches_evil_merge(tmp_path: Path, pushes: list):
    repo, base_sha = _init_flow_repo(tmp_path, ("src/allowed.py",))
    _git(repo, "checkout", "-q", "main")
    _commit_files(repo, {"upstream/main_only.py": "m = 1\n"}, "upstream main commit")
    _git(repo, "checkout", "-q", EXEC_BRANCH)
    _git(repo, "merge", "-q", "--no-edit", "main")
    clean_merge_sha = _git(repo, "rev-parse", "HEAD")

    ctx = FlowContext(repo_dir=str(repo), plan_branch=PLAN_BRANCH, execution_branch=EXEC_BRANCH)
    target = ReviewTarget(raw=EXEC_BRANCH, head_branch=EXEC_BRANCH, head_sha=base_sha)
    assert resolver._push_resolver_head(ctx, target, clean_merge_sha, None) == (True, None)
    assert len(pushes) == 1

    _commit_files(repo, {"src/allowed.py": "x = 2\n"}, "in-scope commit before evil merge")
    _git(repo, "checkout", "-q", "main")
    _commit_files(repo, {"upstream/main_two.py": "m = 2\n"}, "second upstream main commit")
    _git(repo, "checkout", "-q", EXEC_BRANCH)
    _git(repo, "merge", "-q", "--no-commit", "main")
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "evil_merge.py").write_text("evil = 1\n", encoding="utf-8")
    _git(repo, "add", "src/evil_merge.py")
    _git(repo, "commit", "-qm", "evil merge with out-of-scope edit")
    evil_merge_sha = _git(repo, "rev-parse", "HEAD")

    next_target = ReviewTarget(raw=EXEC_BRANCH, head_branch=EXEC_BRANCH, head_sha=clean_merge_sha)
    pushed, error = resolver._push_resolver_head(ctx, next_target, evil_merge_sha, None)
    assert pushed is False
    assert error is not None and TOUCH_SET_VIOLATION in error and "src/evil_merge.py" in error
    assert "upstream/main_two.py" not in error
    assert len(pushes) == 1


def test_dispatch_review_resolver_clears_dispositions_on_touch_set_violation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pushes: list
):
    repo, base_sha = _init_flow_repo(tmp_path, ("src/allowed.py",))
    bad_sha = _commit_files(repo, {"src/forbidden.py": "y = 1\n"}, "resolver out-of-scope edit")
    row = FindingRow("R1-F1", "important", "src/allowed.py", 1, (1,), "fix issue", "apply fix")

    def fake_dispatch(_ctx, _role, _args, *, result_file):
        payload = {
            "resolver": True,
            "head_sha": bad_sha,
            "dispositions": [{"id": "R1-F1", "disposition": "applied", "rejection_reason": None, "evidence": None}],
            "error": None,
        }
        Path(result_file).write_text(json.dumps(payload), encoding="utf-8")
        return 0

    monkeypatch.setattr(resolver, "_dispatch_role", fake_dispatch)
    ctx = FlowContext(repo_dir=str(repo), plan_branch=PLAN_BRANCH, execution_branch=EXEC_BRANCH)
    target = ReviewTarget(raw=EXEC_BRANCH, head_branch=EXEC_BRANCH, head_sha=base_sha)
    outcome = resolver._dispatch_review_resolver(ctx, target, 1, resolver.ResolverInput(findings=(row,)))

    assert outcome.pushed is False
    assert outcome.dispositions == ()
    assert outcome.error is not None and TOUCH_SET_VIOLATION in outcome.error
    assert pushes == []


def test_stage5_readiness_fails_closed_when_base_ref_unresolvable_with_declared_touch_set(tmp_path: Path):
    _git(tmp_path, "init", "-q", "-b", "orphan-exec")
    _configure_identity(tmp_path)
    _commit_files(tmp_path, {"src/allowed.py": "x = 1\n"}, "initial commit on non-main branch")
    ctx = FlowContext(
        repo_dir=str(tmp_path),
        plan_branch="I-1-x/P-1-missing/_",
        execution_branch="orphan-exec",
        intent_data={"scope": ["src/allowed.py"], "target_branch": "nonexistent-base"},
    )

    readiness = _check_stage5_readiness(ctx)
    assert readiness.ready is False
    assert readiness.reason == TOUCH_SET_VIOLATION
    assert "base_ref" in "\n".join(readiness.format_lines())

    calibrate_calls: list[dict[str, Any]] = []
    with pytest.raises(_Stage5TouchSetError):
        run_stage5(
            ctx,
            _stage5_steps(lambda **kwargs: calibrate_calls.append(kwargs)),
            verdict="success",
            report_only=True,
        )
    assert calibrate_calls == []
