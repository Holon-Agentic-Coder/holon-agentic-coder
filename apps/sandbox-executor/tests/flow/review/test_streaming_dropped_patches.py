from __future__ import annotations

import os
import re
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review import adjudication as review_adjudication
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs
from sandbox_executor.flow.review.consolidated_verification import _ConsolidatedTreeVerdict
from sandbox_executor.flow.review.git_identity import _review_git_env
from sandbox_executor.flow.review.loop_resolver_step import _run_resolver_step
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.flow.review.streaming_dispatch import (
    _run_streaming_pass,
    _StreamingConfig,
    _StreamingCoordinator,
)
from sandbox_executor.git import run_git
from sandbox_executor.ledger.merged import read_merged_rows
from sandbox_executor.review_report import FindingDisposition, FindingRow, deserialize_finding_dispositions
from sandbox_executor.review_target import ReviewTarget

TEST_A = "tests/test_alpha.py::test_one"
TEST_B = "tests/test_beta.py::test_two"
LOG_A = f"Unit\tRun\t2026-12-26T12:00:00Z FAILED {TEST_A} - assert 1 == 2\n"
LOG_B = f"Other\tRun\t2026-12-26T12:00:00Z FAILED {TEST_B} - assert 3 == 4\n"


def _init_repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    remote, repo = tmp_path / "remote.git", tmp_path / "repo"
    repo.mkdir(parents=True)
    env = _review_git_env(os.environ)
    run_git(["init", "--bare", str(remote)], cwd=str(tmp_path))
    run_git(["init", "-b", "feature/drop"], cwd=str(repo))
    run_git(["remote", "add", "origin", str(remote)], cwd=str(repo))
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    run_git(["add", "-A"], cwd=str(repo))
    run_git(["commit", "-m", "initial"], cwd=str(repo), env=env)
    run_git(["push", "-u", "origin", "feature/drop"], cwd=str(repo))
    return repo, run_git(["rev-parse", "HEAD"], cwd=str(repo)).stdout.strip()


def _commit_file(worktree: str, rel: str, content: str, message: str = "fix") -> str:
    path = Path(worktree) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    run_git(["add", rel], cwd=worktree)
    run_git(["commit", "-m", message], cwd=worktree, env=_review_git_env(os.environ))
    return run_git(["rev-parse", "HEAD"], cwd=worktree).stdout.strip()


_finding = partial(FindingRow, severity="important", line=1, reviewers=(), summary="issue", recommendation="fix")


def _disp(
    row: FindingRow,
    disposition: str,
    sha: str | None = None,
    evidence: str | None = None,
    rejection_reason: str | None = None,
) -> FindingDisposition:
    return FindingDisposition(
        id=row.id,
        severity=row.severity,
        path=row.path,
        line=row.line,
        summary=row.summary,
        disposition=disposition,
        commit_sha=sha,
        evidence=evidence,
        rejection_reason=rejection_reason,
    )


def _check(name: str, bucket: str = "fail", run_id: str = "101") -> dict[str, Any]:
    return {
        "name": name,
        "bucket": bucket,
        "state": bucket.upper(),
        "link": f"https://github.com/o/r/actions/runs/{run_id}/job/1",
    }


def _status(*checks: dict[str, Any]) -> dict[str, Any]:
    buckets = [c["bucket"] for c in checks]
    return {
        "source": "github_cli",
        "total": len(checks),
        "passed": buckets.count("pass"),
        "failed": buckets.count("fail") + buckets.count("cancel"),
        "pending": buckets.count("pending"),
        "checks": list(checks),
    }


def _ci_inputs(probe: Any, logs: dict[str, str] | None = None) -> CiInspectionInputs:
    policy = CiWaitPolicy(60.0, 1.0, clock=lambda: 0.0, sleep=lambda _s: None)
    return CiInspectionInputs(
        repo_dir="/nonexistent",
        review_target="feature/drop",
        proxy_env={},
        github=None,
        test_gate=None,
        ci_policy=policy,
        probe_ci=probe,
        wait_registration=lambda *_a, **_k: None,
        pr_allowed=True,
        ci_registration_timeout=None,
        ci_poll_interval=1.0,
        clock=lambda: 0.0,
        sleep=lambda _s: None,
        detail_lookup=lambda c: {"name": str(c.get("name") or ""), "failed_steps": ["Run tests"]},
        log_lookup=lambda c: (logs or {}).get(str(c.get("name") or "")),
    )


_target = partial(ReviewTarget, raw="feature/drop", head_branch="feature/drop", base_branch="main")


def _make_runtime(
    repo: Path,
    ledger: Path,
    ci_inputs: CiInspectionInputs,
    resolver_fn: Any,
    state: _ReviewLoopState,
) -> SimpleNamespace:
    class _Recorder:
        def record(self, _iteration: int, dispositions: Any) -> int:
            state.all_dispositions.extend(dispositions)
            return len(dispositions)

    class _Gate:
        def accept_resolver_evidence(self, _sha: str, _rejected: Any) -> None:
            return None

        def record_resolver_passed_head(self, *_a: Any, **_k: Any) -> None:
            return None

    return SimpleNamespace(
        context=FlowContext(repo_dir=str(repo), execution_branch="feature/drop"),
        repo_dir=str(repo),
        exec_file=str(ledger),
        review_target="feature/drop",
        resolver_enabled=True,
        effective_dry_run=False,
        ci_seams=ci_inputs,
        run_resolver_fn=resolver_fn,
        test_gate=_Gate(),
        recorder=_Recorder(),
    )


def test_three_patches_with_second_conflicting_commits_first_and_third(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, {"alpha.py": "VAL = 1\n", "beta.py": "VAL = 1\n"})
    ledger = tmp_path / "executions.jsonl"
    findings = [
        _finding(id="FIND-1", path="alpha.py"),
        _finding(id="FIND-2", path="alpha_conflict.py"),
        _finding(id="FIND-3", path="beta.py"),
    ]

    def resolver_fn(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        row = findings[0]
        if row.id == "FIND-1":
            sha = _commit_file(worktree, "alpha.py", "VAL = 2\n")
            return ResolverOutcome(dispositions=(_disp(row, "applied", sha),), head_sha=sha)
        if row.id == "FIND-2":
            sha = _commit_file(worktree, "alpha.py", "VAL = 999\n")
            return ResolverOutcome(dispositions=(_disp(row, "applied", sha),), head_sha=sha)
        sha = _commit_file(worktree, "beta.py", "VAL = 3\n")
        return ResolverOutcome(dispositions=(_disp(row, "applied", sha),), head_sha=sha)

    ctx = FlowContext(repo_dir=str(repo), execution_branch="feature/drop")
    cfg = _StreamingConfig(
        context=ctx,
        target=_target(head_sha=base_sha),
        iteration=1,
        ci_inputs=_ci_inputs(_status),
        run_resolver_fn=resolver_fn,
        verify_fn=lambda _tree: _ConsolidatedTreeVerdict(True, True),
        exec_file=str(ledger),
        review_target="feature/drop",
    )
    coord = _StreamingCoordinator(cfg)
    outcome, *_rest = coord.run(_status(), findings)

    assert outcome.pushed is True and outcome.error is None
    assert (repo / "alpha.py").read_text(encoding="utf-8") == "VAL = 2\n"
    assert (repo / "beta.py").read_text(encoding="utf-8") == "VAL = 3\n"
    assert run_git(["rev-list", "--count", f"{base_sha}..{outcome.head_sha}"], cwd=str(repo)).stdout.strip() == "1"
    msg = run_git(["log", "-1", "--format=%B", outcome.head_sha], cwd=str(repo)).stdout
    assert "FIND-1" in msg and "FIND-3" in msg and "FIND-2" not in msg
    assert len(coord.dropped_patches) == 1
    drop = coord.dropped_patches[0]
    assert drop.reason == "conflict" and drop.finding_ids == ("FIND-2",) and "alpha.py" in drop.paths
    disps = {d.id: d for d in outcome.dispositions}
    assert disps["FIND-1"].disposition == "applied"
    assert disps["FIND-3"].disposition == "applied"
    assert disps["FIND-2"].disposition == "open" and "alpha.py" in (disps["FIND-2"].evidence or "")


def test_dropped_finding_stays_open_with_reason_and_reaches_round_two(tmp_path: Path, monkeypatch: Any) -> None:
    repo, base_sha = _init_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    ledger = tmp_path / "executions.jsonl"
    mixed = _status(_check("Unit", "fail", "101"), _check("Lint", "pending", "102"))
    settled = _status(_check("Unit", "fail", "101"), _check("Lint", "pass", "102"))
    f1, f2 = _finding(id="FIND-1", path="alpha.py"), _finding(id="FIND-2", path="alpha_two.py")
    round2_seen: list[FindingRow] = []

    def r1_resolver(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        row = findings[0]
        if row.id == "FIND-1":
            sha = _commit_file(worktree, "alpha.py", "VAL = 2\n")
            return ResolverOutcome(dispositions=(_disp(row, "applied", sha),), head_sha=sha)
        if row.id == "FIND-2":
            sha = _commit_file(worktree, "alpha.py", "VAL = 9\n")
            return ResolverOutcome(dispositions=(_disp(row, "applied", sha),), head_sha=sha)
        return ResolverOutcome(dispositions=(_disp(row, "open"),), head_sha=base_sha)

    from sandbox_executor.flow.review import streaming_dispatch

    monkeypatch.setattr(
        streaming_dispatch,
        "_consolidated_tree_verifier",
        lambda _ctx, _rows: lambda _tree: _ConsolidatedTreeVerdict(True, True),
    )
    state = _ReviewLoopState.create(1, 5, False, review_target="feature/drop")
    state.iteration = 1
    state.resolved_target = _target(head_sha=base_sha)
    state.last_ci_status = mixed
    rt = _make_runtime(repo, ledger, _ci_inputs(lambda: settled), r1_resolver, state)

    assert _run_streaming_pass(rt, state, [f1, f2]) is True
    carried_by_id = {row.id: row for row in state.carried_rows}
    assert "FIND-1" not in carried_by_id and "FIND-2" in carried_by_id
    assert "conflict on alpha.py" in carried_by_id["FIND-2"].recommendation

    def r2_resolver(*, findings: list[FindingRow], **_kwargs: Any) -> ResolverOutcome:
        round2_seen.extend(findings)
        return ResolverOutcome(
            dispositions=tuple(_disp(f, "open") for f in findings), head_sha=state.reviewed_head_sha or ""
        )

    rt.run_resolver_fn = r2_resolver
    state.iteration = 2
    _run_resolver_step(rt, state, review_adjudication.Adjudication(actionable=()), False, lambda *_a: "fp")
    seen_f2 = next(row for row in round2_seen if row.id == "FIND-2")
    assert "conflict on alpha.py" in seen_f2.recommendation


def test_every_drop_reason_is_logged_and_recorded_in_executions_ledger(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, {"alpha.py": "VAL = 1\n", "beta.py": "VAL = 1\n"})
    ledger = tmp_path / "executions.jsonl"
    ctx = FlowContext(repo_dir=str(repo), execution_branch="feature/drop")

    def resolver_conflict_and_empty(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        row = findings[0]
        if row.id == "FIND-OK":
            sha = _commit_file(worktree, "alpha.py", "VAL = 2\n")
            return ResolverOutcome(dispositions=(_disp(row, "applied", sha),), head_sha=sha)
        if row.id == "FIND-CONFLICT":
            sha = _commit_file(worktree, "alpha.py", "VAL = 9\n")
            return ResolverOutcome(dispositions=(_disp(row, "applied", sha),), head_sha=sha)
        (Path(worktree) / "beta.py").write_text("VAL = 7\n", encoding="utf-8")
        return ResolverOutcome(dispositions=(_disp(row, "applied", base_sha),), head_sha=base_sha)

    cfg1 = _StreamingConfig(
        context=ctx,
        target=_target(head_sha=base_sha),
        iteration=1,
        ci_inputs=_ci_inputs(_status),
        run_resolver_fn=resolver_conflict_and_empty,
        verify_fn=lambda _tree: _ConsolidatedTreeVerdict(True, True),
        exec_file=str(ledger),
        review_target="feature/drop",
    )
    _StreamingCoordinator(cfg1).run(
        _status(),
        [
            _finding(id="FIND-OK", path="alpha.py"),
            _finding(id="FIND-CONFLICT", path="c.py"),
            _finding(id="FIND-EMPTY", path="e.py"),
        ],
    )
    head_after_1 = run_git(["rev-parse", "HEAD"], cwd=str(repo)).stdout.strip()

    def resolver_verify_fail(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        row = findings[0]
        sha = _commit_file(worktree, "beta.py", "VAL = 5\n")
        return ResolverOutcome(dispositions=(_disp(row, "applied", sha),), head_sha=sha)

    cfg2 = _StreamingConfig(
        context=ctx,
        target=_target(head_sha=head_after_1),
        iteration=2,
        ci_inputs=_ci_inputs(_status),
        run_resolver_fn=resolver_verify_fail,
        verify_fn=lambda _tree: _ConsolidatedTreeVerdict(False, False, "uv run task lint", "ruff E501"),
        exec_file=str(ledger),
        review_target="feature/drop",
    )
    _StreamingCoordinator(cfg2).run(_status(), [_finding(id="FIND-VERIFY", path="beta.py")])

    logs = "\n".join(ctx.logs)
    assert "FIND-CONFLICT" in logs and "conflict on alpha.py" in logs
    assert "FIND-EMPTY" in logs and "empty" in logs
    assert "FIND-VERIFY" in logs and "uv run task lint" in logs

    rows = [row for row in read_merged_rows(str(ledger)) if row.get("dropped_patch_reason")]
    by_reason = {row["dropped_patch_reason"]: row for row in rows}
    assert set(by_reason) == {"conflict", "empty", "failed_verification"}
    assert by_reason["conflict"]["review_finding_ids"] == ["FIND-CONFLICT"]
    assert by_reason["conflict"]["dropped_patch_paths"] == ["alpha.py"]
    assert by_reason["empty"]["review_finding_ids"] == ["FIND-EMPTY"]
    assert by_reason["failed_verification"]["review_finding_ids"] == ["FIND-VERIFY"]
    assert by_reason["failed_verification"]["dropped_patch_check"] == "uv run task lint"


def test_no_code_streaming_round_falls_back_to_single_resolver_and_halts_on_second(
    tmp_path: Path, monkeypatch: Any
) -> None:
    repo, base_sha = _init_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    ledger = tmp_path / "executions.jsonl"
    mixed = _status(_check("Unit", "fail", "101"), _check("Lint", "pending", "102"))
    settled = _status(_check("Unit", "fail", "101"), _check("Lint", "pass", "102"))
    f1 = _finding(id="FIND-1", path="alpha.py")

    def r1_resolver(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        sha = _commit_file(worktree, "alpha.py", "VAL = 2\n")
        return ResolverOutcome(dispositions=(_disp(findings[0], "applied", sha),), head_sha=sha)

    from sandbox_executor.flow.review import streaming_dispatch

    monkeypatch.setattr(
        streaming_dispatch,
        "_consolidated_tree_verifier",
        lambda _ctx, _rows: lambda _tree: _ConsolidatedTreeVerdict(False, False, "uv run task lint", "lint fail"),
    )
    state = _ReviewLoopState.create(1, 5, False, review_target="feature/drop")
    state.iteration = 1
    state.resolved_target = _target(head_sha=base_sha)
    state.last_ci_status = mixed
    rt = _make_runtime(repo, ledger, _ci_inputs(lambda: settled), r1_resolver, state)

    assert _run_streaming_pass(rt, state, [f1]) is True
    assert state.resolver_error is None

    state.iteration = 2
    state.last_ci_status = mixed
    assert _run_streaming_pass(rt, state, [f1]) is False

    single_calls: list[list[str]] = []

    def single_no_code(*, findings: list[FindingRow], **_kwargs: Any) -> ResolverOutcome:
        single_calls.append([f.id for f in findings])
        return ResolverOutcome(dispositions=tuple(_disp(f, "open") for f in findings), head_sha=base_sha)

    rt.run_resolver_fn = single_no_code
    continued = _run_resolver_step(
        rt, state, review_adjudication.Adjudication(actionable=(f1,)), False, lambda *_a: "fp"
    )
    assert single_calls and "FIND-1" in single_calls[0]
    assert continued is False
    assert state.resolver_error is not None
    assert "uv run task lint" in state.resolver_error
    assert "single resolver on branch committed no code" in state.resolver_error


def test_only_committed_applied_edits_reach_the_branch(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, {"alpha.py": "VAL = 1\n", "gamma.py": "VAL = 1\n"})
    ledger = tmp_path / "executions.jsonl"
    findings = [
        _finding(id="FIND-APPLIED", path="alpha.py"),
        _finding(id="FIND-UNCOMMITTED", path="gamma.py"),
        _finding(id="FIND-OPEN", path="open.py"),
        _finding(id="FIND-REJECTED", path="rejected.py"),
    ]

    def resolver_fn(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        row = findings[0]
        if row.id == "FIND-APPLIED":
            sha = _commit_file(worktree, "alpha.py", "VAL = 2\n")
            (Path(worktree) / "scratch.py").write_text("LEAK = True\n", encoding="utf-8")
            return ResolverOutcome(dispositions=(_disp(row, "applied", sha),), head_sha=sha)
        if row.id == "FIND-UNCOMMITTED":
            (Path(worktree) / "gamma.py").write_text("VAL = 99\n", encoding="utf-8")
            return ResolverOutcome(dispositions=(_disp(row, "applied", base_sha),), head_sha=base_sha)
        (Path(worktree) / "alpha.py").write_text("CONFLICTING = True\n", encoding="utf-8")
        if row.id == "FIND-OPEN":
            return ResolverOutcome(dispositions=(_disp(row, "open"),), head_sha=base_sha)
        return ResolverOutcome(dispositions=(_disp(row, "rejected", evidence="not a bug"),), head_sha=base_sha)

    ctx = FlowContext(repo_dir=str(repo), execution_branch="feature/drop")
    cfg = _StreamingConfig(
        context=ctx,
        target=_target(head_sha=base_sha),
        iteration=1,
        ci_inputs=_ci_inputs(_status),
        run_resolver_fn=resolver_fn,
        verify_fn=lambda _tree: _ConsolidatedTreeVerdict(True, True),
        exec_file=str(ledger),
        review_target="feature/drop",
    )
    coord = _StreamingCoordinator(cfg)
    outcome, *_rest = coord.run(_status(), findings)

    assert outcome.pushed is True and outcome.error is None
    assert (repo / "alpha.py").read_text(encoding="utf-8") == "VAL = 2\n"
    assert not (repo / "scratch.py").exists()
    assert (repo / "gamma.py").read_text(encoding="utf-8") == "VAL = 1\n"
    assert [(d.finding_ids, d.reason) for d in coord.dropped_patches] == [(("FIND-UNCOMMITTED",), "empty")]


def test_ci_checks_group_by_failing_tests_within_batch_and_across_polls(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, {"alpha.py": "VAL = 1\n", "beta.py": "VAL = 1\n"})
    poll1 = _status(
        _check("unit", "fail", "101"),
        _check("Workspace survival", "fail", "102"),
        _check("other-suite", "fail", "103"),
        _check("late-survival", "pending", "104"),
    )
    poll2 = _status(
        _check("unit", "fail", "101"),
        _check("Workspace survival", "fail", "102"),
        _check("other-suite", "fail", "103"),
        _check("late-survival", "fail", "104"),
    )
    polls = iter([poll2])
    dispatched: list[str] = []

    def resolver_fn(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        row = findings[0]
        dispatched.append(row.summary)
        target_file = "alpha.py" if TEST_A in row.summary else "beta.py"
        sha = _commit_file(worktree, target_file, "VAL = 2\n")
        return ResolverOutcome(dispositions=(_disp(row, "applied", sha),), head_sha=sha)

    logs = {"unit": LOG_A, "Workspace survival": LOG_A, "late-survival": LOG_A, "other-suite": LOG_B}
    ctx = FlowContext(repo_dir=str(repo), execution_branch="feature/drop")
    cfg = _StreamingConfig(
        context=ctx,
        target=_target(head_sha=base_sha),
        iteration=1,
        ci_inputs=_ci_inputs(lambda: next(polls, poll2), logs=logs),
        run_resolver_fn=resolver_fn,
        verify_fn=lambda _tree: _ConsolidatedTreeVerdict(True, True),
    )
    outcome, _settled, _rerun, resolved, unseen = _StreamingCoordinator(cfg).run(poll1)

    assert outcome.pushed is True and outcome.error is None
    assert len(dispatched) == 2
    grouped_summary = next(s for s in dispatched if TEST_A in s)
    assert "unit" in grouped_summary and "Workspace survival" in grouped_summary
    assert any(TEST_B in s and "other-suite" in s for s in dispatched)
    assert set(resolved) == {"unit", "Workspace survival", "late-survival", "other-suite"}
    assert unseen == ()


def test_ledger_only_commit_preserves_no_code_streak_and_halts_on_second_round(
    tmp_path: Path, monkeypatch: Any
) -> None:
    repo, base_sha = _init_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    ledger = tmp_path / "executions.jsonl"
    mixed = _status(_check("Unit", "fail", "101"), _check("Lint", "pending", "102"))
    settled = _status(_check("Unit", "fail", "101"), _check("Lint", "pass", "102"))
    f1 = _finding(id="FIND-1", path="alpha.py")

    def r1_resolver(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        sha = _commit_file(worktree, "alpha.py", "VAL = 2\n")
        return ResolverOutcome(dispositions=(_disp(findings[0], "applied", sha),), head_sha=sha)

    from sandbox_executor.flow.review import streaming_dispatch

    monkeypatch.setattr(
        streaming_dispatch,
        "_consolidated_tree_verifier",
        lambda _ctx, _rows: lambda _tree: _ConsolidatedTreeVerdict(False, False, "uv run task lint", "lint fail"),
    )
    state = _ReviewLoopState.create(1, 5, False, review_target="feature/drop")
    state.iteration = 1
    state.resolved_target = _target(head_sha=base_sha)
    state.last_ci_status = mixed
    rt = _make_runtime(repo, ledger, _ci_inputs(lambda: settled), r1_resolver, state)

    assert _run_streaming_pass(rt, state, [f1]) is True

    ledger_sha = _commit_file(str(repo), "holon-knowledge/ledger/executions.jsonl", '{"action_id":"ACT-1"}\n', "ledger")
    assert ledger_sha != base_sha
    state.iteration = 2
    state.resolved_target = _target(head_sha=ledger_sha)
    state.last_ci_status = mixed
    assert _run_streaming_pass(rt, state, [f1]) is False

    single_calls: list[list[str]] = []

    def single_no_code(*, findings: list[FindingRow], **_kwargs: Any) -> ResolverOutcome:
        single_calls.append([f.id for f in findings])
        return ResolverOutcome(dispositions=tuple(_disp(f, "open") for f in findings), head_sha=ledger_sha)

    rt.run_resolver_fn = single_no_code
    continued = _run_resolver_step(
        rt, state, review_adjudication.Adjudication(actionable=(f1,)), False, lambda *_a: "fp"
    )
    assert single_calls and "FIND-1" in single_calls[0]
    assert continued is False
    assert state.resolver_error is not None
    assert "uv run task lint" in state.resolver_error
    assert "single resolver on branch committed no code" in state.resolver_error


def test_multiple_dropped_ci_groups_all_stay_in_carried_rows(tmp_path: Path, monkeypatch: Any) -> None:
    repo, base_sha = _init_repo(tmp_path, {"alpha.py": "VAL = 1\n", "beta.py": "VAL = 1\n"})
    ledger = tmp_path / "executions.jsonl"
    mixed = _status(
        _check("unit", "fail", "101"), _check("other-suite", "fail", "102"), _check("Lint", "pending", "103")
    )
    settled = _status(
        _check("unit", "fail", "101"), _check("other-suite", "fail", "102"), _check("Lint", "pass", "103")
    )

    def resolver_fn(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        row = findings[0]
        target_file = "alpha.py" if TEST_A in row.summary else "beta.py"
        sha = _commit_file(worktree, target_file, "VAL = 2\n")
        return ResolverOutcome(dispositions=(_disp(row, "applied", sha),), head_sha=sha)

    from sandbox_executor.flow.review import streaming_dispatch

    monkeypatch.setattr(
        streaming_dispatch,
        "_consolidated_tree_verifier",
        lambda _ctx, _rows: lambda _tree: _ConsolidatedTreeVerdict(False, False, "uv run task lint", "lint fail"),
    )
    state = _ReviewLoopState.create(1, 5, False, review_target="feature/drop")
    state.iteration = 1
    state.resolved_target = _target(head_sha=base_sha)
    state.last_ci_status = mixed
    logs = {"unit": LOG_A, "other-suite": LOG_B}
    rt = _make_runtime(repo, ledger, _ci_inputs(lambda: settled, logs=logs), resolver_fn, state)

    assert _run_streaming_pass(rt, state, []) is True
    summaries = [row.summary for row in state.carried_rows]
    assert len(summaries) == 2
    assert any("unit" in s and TEST_A in s for s in summaries)
    assert any("other-suite" in s and TEST_B in s for s in summaries)
    assert all("uv run task lint" in row.recommendation for row in state.carried_rows)
    assert all(re.fullmatch(r"FIND-CI-001-\w+-RUN", row.id) for row in state.carried_rows)
    returned = [
        {"id": row.id, "disposition": kind} for row, kind in zip(state.carried_rows, ("open", "applied"), strict=True)
    ]
    parsed = deserialize_finding_dispositions(returned, state.carried_rows)
    assert [d.disposition for d in parsed] == ["open", "applied"]


def test_late_ci_check_with_additional_failing_test_dispatches_uncovered_test(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, {"alpha.py": "VAL = 1\n", "beta.py": "VAL = 1\n"})
    poll1 = _status(_check("unit", "fail", "101"), _check("late-mixed", "pending", "102"))
    poll2 = _status(_check("unit", "fail", "101"), _check("late-mixed", "fail", "102"))
    polls = iter([poll2])
    dispatched: list[str] = []

    def resolver_fn(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        row = findings[0]
        dispatched.append(row.summary)
        target_file = "beta.py" if "late-mixed" in row.summary else "alpha.py"
        sha = _commit_file(worktree, target_file, "VAL = 2\n")
        return ResolverOutcome(dispositions=(_disp(row, "applied", sha),), head_sha=sha)

    logs = {"unit": LOG_A, "late-mixed": f"{LOG_A}{LOG_B}"}
    ctx = FlowContext(repo_dir=str(repo), execution_branch="feature/drop")
    cfg = _StreamingConfig(
        context=ctx,
        target=_target(head_sha=base_sha),
        iteration=1,
        ci_inputs=_ci_inputs(lambda: next(polls, poll2), logs=logs),
        run_resolver_fn=resolver_fn,
        verify_fn=lambda _tree: _ConsolidatedTreeVerdict(True, True),
    )
    outcome, _settled, _rerun, resolved, unseen = _StreamingCoordinator(cfg).run(poll1)

    assert outcome.pushed is True and outcome.error is None
    assert len(dispatched) == 2
    assert any("unit" in s and f"failing tests: {TEST_A})" in s for s in dispatched)
    assert any("late-mixed" in s and f"failing tests: {TEST_B})" in s for s in dispatched)
    assert (repo / "alpha.py").read_text(encoding="utf-8") == "VAL = 2\n"
    assert (repo / "beta.py").read_text(encoding="utf-8") == "VAL = 2\n"
    assert set(resolved) == {"unit", "late-mixed"}
    assert unseen == ()


def test_dropped_multi_finding_file_issue_does_not_resurrect_rejected_sibling(tmp_path: Path, monkeypatch: Any) -> None:
    repo, base_sha = _init_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    ledger = tmp_path / "executions.jsonl"
    mixed = _status(_check("Unit", "fail", "101"), _check("Lint", "pending", "102"))
    settled = _status(_check("Unit", "fail", "101"), _check("Lint", "pass", "102"))
    f_applied = _finding(id="FIND-1", path="alpha.py", line=1, summary="issue one")
    f_rejected = _finding(id="FIND-2", path="alpha.py", line=2, summary="issue two")

    def resolver_fn(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        by_id = {row.id: row for row in findings}
        if "FIND-1" in by_id and "FIND-2" in by_id:
            sha = _commit_file(worktree, "alpha.py", "VAL = 2\n")
            return ResolverOutcome(
                dispositions=(
                    _disp(by_id["FIND-1"], "applied", sha),
                    _disp(by_id["FIND-2"], "rejected", evidence="alpha.py:2", rejection_reason="inaccurate"),
                ),
                head_sha=sha,
            )
        return ResolverOutcome(dispositions=tuple(_disp(row, "open") for row in findings), head_sha=base_sha)

    from sandbox_executor.flow.review import streaming_dispatch

    monkeypatch.setattr(
        streaming_dispatch,
        "_consolidated_tree_verifier",
        lambda _ctx, _rows: lambda _tree: _ConsolidatedTreeVerdict(False, False, "uv run task lint", "lint fail"),
    )
    state = _ReviewLoopState.create(1, 5, False, review_target="feature/drop")
    state.iteration = 1
    state.resolved_target = _target(head_sha=base_sha)
    state.last_ci_status = mixed
    rt = _make_runtime(repo, ledger, _ci_inputs(lambda: settled), resolver_fn, state)

    assert _run_streaming_pass(rt, state, [f_applied, f_rejected]) is True
    assert [row.id for row in state.carried_rows] == ["FIND-1"]
    assert "uv run task lint" in state.carried_rows[0].recommendation
    assert any(d.id == "FIND-2" and d.disposition == "rejected" for d in state.all_dispositions)


def test_branch_ahead_push_refused_and_resolver_error_are_logged_ledgered_and_kept_open(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, {"alpha.py": "VAL = 1\n", "beta.py": "VAL = 1\n"})
    ledger = tmp_path / "executions.jsonl"
    ctx = FlowContext(repo_dir=str(repo), execution_branch="feature/drop")

    def resolve_alpha(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        sha = _commit_file(worktree, "alpha.py", "VAL = 2\n")
        return ResolverOutcome(dispositions=(_disp(findings[0], "applied", sha),), head_sha=sha)

    def advance_branch_during_verify(_tree: str) -> _ConsolidatedTreeVerdict:
        _commit_file(str(repo), "beta.py", "VAL = 9\n", "concurrent move")
        return _ConsolidatedTreeVerdict(True, True)

    cfg_ahead = _StreamingConfig(
        context=ctx,
        target=_target(head_sha=base_sha),
        iteration=1,
        ci_inputs=_ci_inputs(_status),
        run_resolver_fn=resolve_alpha,
        verify_fn=advance_branch_during_verify,
        exec_file=str(ledger),
        review_target="feature/drop",
    )
    coord_ahead = _StreamingCoordinator(cfg_ahead)
    out_ahead, *_ = coord_ahead.run(_status(), [_finding(id="FIND-AHEAD", path="alpha.py")])
    assert out_ahead.pushed is False
    assert [(d.finding_ids, d.reason) for d in coord_ahead.dropped_patches] == [(("FIND-AHEAD",), "branch_ahead")]
    assert out_ahead.dispositions[0].disposition == "open"
    assert "branch ahead" in coord_ahead.dropped_findings[0].recommendation

    head_now = run_git(["rev-parse", "HEAD"], cwd=str(repo)).stdout.strip()
    cfg_refused = _StreamingConfig(
        context=ctx,
        target=_target(head_sha=head_now),
        iteration=2,
        ci_inputs=_ci_inputs(_status),
        run_resolver_fn=resolve_alpha,
        push_fn=lambda *_a: (False, "non-fast-forward"),
        verify_fn=lambda _tree: _ConsolidatedTreeVerdict(True, True),
        exec_file=str(ledger),
        review_target="feature/drop",
    )
    coord_refused = _StreamingCoordinator(cfg_refused)
    out_refused, *_ = coord_refused.run(_status(), [_finding(id="FIND-PUSH", path="alpha.py")])
    assert out_refused.pushed is False
    assert [(d.finding_ids, d.reason) for d in coord_refused.dropped_patches] == [(("FIND-PUSH",), "push_refused")]
    assert out_refused.dispositions[0].disposition == "open"
    assert "push refused" in coord_refused.dropped_findings[0].recommendation

    run_git(["reset", "--hard", head_now], cwd=str(repo))

    def one_lands_one_errors(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        row = findings[0]
        if row.id == "FIND-OK":
            sha = _commit_file(worktree, "alpha.py", "VAL = 3\n")
            return ResolverOutcome(dispositions=(_disp(row, "applied", sha),), head_sha=sha)
        return ResolverOutcome(head_sha=head_now, pushed=False, error="worker crashed")

    cfg_err = _StreamingConfig(
        context=ctx,
        target=_target(head_sha=head_now),
        iteration=3,
        ci_inputs=_ci_inputs(_status),
        run_resolver_fn=one_lands_one_errors,
        push_fn=lambda *_a: (True, None),
        verify_fn=lambda _tree: _ConsolidatedTreeVerdict(True, True),
        exec_file=str(ledger),
        review_target="feature/drop",
    )
    coord_err = _StreamingCoordinator(cfg_err)
    out_err, *_ = coord_err.run(
        _status(), [_finding(id="FIND-OK", path="alpha.py"), _finding(id="FIND-ERR", path="beta.py")]
    )
    assert out_err.pushed is True and out_err.error is None
    assert [(d.finding_ids, d.reason) for d in coord_err.dropped_patches] == [(("FIND-ERR",), "resolver_error")]
    assert any(f.id == "FIND-ERR" and "worker crashed" in f.recommendation for f in coord_err.dropped_findings)

    logs = "\n".join(ctx.logs)
    assert "FIND-AHEAD" in logs and "branch ahead" in logs
    assert "FIND-PUSH" in logs and "push refused" in logs
    assert "FIND-ERR" in logs and "worker crashed" in logs
    reasons = {
        row["dropped_patch_reason"]: row for row in read_merged_rows(str(ledger)) if row.get("dropped_patch_reason")
    }
    assert {"branch_ahead", "push_refused", "resolver_error"} <= set(reasons)


def test_flat_and_nested_real_shape_ci_logs_group_to_one_resolver(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    node_id = "apps/sandbox-executor/tests/test_complexity_gate.py::test_function_complexity_and_nesting_ratchet"
    flat = f"unit\tRun unit\t2026-12-26T12:00:00Z FAILED {node_id} - AssertionError: limits\n"
    nested = (
        f"Workspace survival\tRun\t2026-12-26T12:00:01Z E     FAILED {node_id} - AssertionError: limits\n"
        "Workspace survival\tRun\t2026-12-26T12:00:01Z E    +  where 1 = CompletedProcess(returncode=1)\n"
    )
    status = _status(_check("unit", "fail", "201"), _check("Workspace survival", "fail", "202"))
    dispatched: list[str] = []

    def resolver_fn(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        dispatched.append(findings[0].summary)
        sha = _commit_file(worktree, "alpha.py", "VAL = 2\n")
        return ResolverOutcome(dispositions=(_disp(findings[0], "applied", sha),), head_sha=sha)

    ctx = FlowContext(repo_dir=str(repo), execution_branch="feature/drop")
    cfg = _StreamingConfig(
        context=ctx,
        target=_target(head_sha=base_sha),
        iteration=1,
        ci_inputs=_ci_inputs(lambda: status, logs={"unit": flat, "Workspace survival": nested}),
        run_resolver_fn=resolver_fn,
        verify_fn=lambda _tree: _ConsolidatedTreeVerdict(True, True),
    )
    outcome, _settled, _rerun, resolved, _unseen = _StreamingCoordinator(cfg).run(status)

    assert outcome.pushed is True and len(dispatched) == 1
    assert set(resolved) == {"unit", "Workspace survival"}


def test_no_code_count_cleared_after_single_resolver_push(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    ledger = tmp_path / "executions.jsonl"
    f1 = _finding(id="FIND-1", path="alpha.py")
    state = _ReviewLoopState.create(1, 5, False, review_target="feature/drop")
    state.iteration = 1
    state.resolved_target = _target(head_sha=base_sha)

    def single_push(*, findings: list[FindingRow], **_kwargs: Any) -> ResolverOutcome:
        new_sha = _commit_file(str(repo), "alpha.py", "VAL = 2\n")
        return ResolverOutcome(dispositions=(_disp(findings[0], "applied", new_sha),), head_sha=new_sha, pushed=True)

    rt = _make_runtime(repo, ledger, _ci_inputs(_status), single_push, state)
    from sandbox_executor.flow.review import streaming_drops

    streaming_drops._record_no_code_round(rt.context, base_sha, 1, ("prior no-code",))
    assert streaming_drops._NO_CODE_KEY in rt.context.review_state

    state.iteration = 2
    assert _run_resolver_step(rt, state, review_adjudication.Adjudication(actionable=(f1,)), False, lambda *_a: "fp")
    assert streaming_drops._NO_CODE_KEY not in rt.context.review_state


def test_no_code_count_cleared_after_streamed_push(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    ledger = tmp_path / "executions.jsonl"
    f1 = _finding(id="FIND-1", path="alpha.py")
    state = _ReviewLoopState.create(1, 5, False, review_target="feature/drop")
    state.iteration = 2
    state.resolved_target = _target(head_sha=base_sha)
    rt = _make_runtime(repo, ledger, _ci_inputs(_status), lambda **_k: ResolverOutcome(), state)
    from sandbox_executor.flow.review import streaming_drops

    streaming_drops._record_no_code_round(rt.context, base_sha, 1, ("prior no-code",))
    new_sha = _commit_file(str(repo), "alpha.py", "VAL = 2\n")
    outcome = ResolverOutcome(dispositions=(_disp(f1, "applied", new_sha),), head_sha=new_sha, pushed=True)
    coord = SimpleNamespace(_issues=(), dropped_patches=(), dropped_findings=())

    assert streaming_drops._apply_streaming_pass_outcome(rt, state, [f1], coord, outcome) is True
    assert streaming_drops._NO_CODE_KEY not in rt.context.review_state


def test_run_resolver_step_returns_early_after_halt(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    ledger = tmp_path / "executions.jsonl"
    f1 = _finding(id="FIND-1", path="alpha.py")
    state = _ReviewLoopState.create(1, 5, False, review_target="feature/drop")
    state.iteration = 2
    state.resolved_target = _target(head_sha=base_sha)
    state.resolver_error = "halted after 2 consecutive rounds with no code committed"
    called: list[int] = []

    def should_not_run(**_kwargs: Any) -> ResolverOutcome:
        called.append(1)
        return ResolverOutcome(head_sha=base_sha)

    rt = _make_runtime(repo, ledger, _ci_inputs(_status), should_not_run, state)
    continued = _run_resolver_step(
        rt, state, review_adjudication.Adjudication(actionable=(f1,)), False, lambda *_a: "fp"
    )

    assert continued is False and called == []


def test_production_path_keeps_uncommitted_edits_out_of_patch(tmp_path: Path, monkeypatch: Any) -> None:
    repo, base_sha = _init_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    f1 = _finding(id="FIND-PROD", path="alpha.py")

    def fake_resolver_pass(
        worker_ctx: FlowContext, _target: ReviewTarget, _it: int, inp: Any, _fn: Any
    ) -> ResolverOutcome:
        sha = _commit_file(worker_ctx.target_worktree, "alpha.py", "VAL = 2\n")
        (Path(worker_ctx.target_worktree) / "leaked.py").write_text("UNCOMMITTED = True\n", encoding="utf-8")
        return ResolverOutcome(dispositions=(_disp(inp.findings[0], "applied", sha),), head_sha=sha)

    from sandbox_executor.flow.review import streaming_dispatch

    monkeypatch.setattr(streaming_dispatch, "_run_resolver_pass", fake_resolver_pass)
    ctx = FlowContext(repo_dir=str(repo), execution_branch="feature/drop")
    cfg = _StreamingConfig(
        context=ctx,
        target=_target(head_sha=base_sha),
        iteration=1,
        ci_inputs=_ci_inputs(_status),
        run_resolver_fn=None,
        verify_fn=lambda _tree: _ConsolidatedTreeVerdict(True, True),
    )
    outcome, *_ = _StreamingCoordinator(cfg).run(_status(), [f1])

    assert outcome.pushed is True
    assert (repo / "alpha.py").read_text(encoding="utf-8") == "VAL = 2\n"
    assert not (repo / "leaked.py").exists()


def test_refused_push_does_not_count_as_landed_and_increments_no_code_count(tmp_path: Path, monkeypatch: Any) -> None:
    repo, base_sha = _init_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    ledger = tmp_path / "executions.jsonl"
    mixed = _status(_check("Unit", "fail", "101"), _check("Lint", "pending", "102"))
    settled = _status(_check("Unit", "fail", "101"), _check("Lint", "pass", "102"))
    f1 = _finding(id="FIND-REFUSED", path="alpha.py")

    def resolver_fn(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        sha = _commit_file(worktree, "alpha.py", "VAL = 2\n")
        return ResolverOutcome(dispositions=(_disp(findings[0], "applied", sha),), head_sha=sha)

    from sandbox_executor.flow.review import streaming_dispatch, streaming_drops

    monkeypatch.setattr(
        streaming_dispatch,
        "_consolidated_tree_verifier",
        lambda _ctx, _rows: lambda _tree: _ConsolidatedTreeVerdict(True, True),
    )
    monkeypatch.setattr(streaming_dispatch, "_push_resolver_head", lambda *_a: (False, "remote rejected"))
    state = _ReviewLoopState.create(1, 5, False, review_target="feature/drop")
    state.iteration = 1
    state.resolved_target = _target(head_sha=base_sha)
    state.last_ci_status = mixed
    rt = _make_runtime(repo, ledger, _ci_inputs(lambda: settled), resolver_fn, state)

    assert _run_streaming_pass(rt, state, [f1]) is True
    assert any(row.id == "FIND-REFUSED" and "push refused" in row.recommendation for row in state.carried_rows)
    assert not any(d.id == "FIND-REFUSED" and d.disposition == "applied" for d in state.all_dispositions)
    assert rt.context.review_state[streaming_drops._NO_CODE_KEY]["count"] == 1
