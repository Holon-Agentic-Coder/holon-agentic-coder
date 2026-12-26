from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint.test_failure_classify import RerunResult
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review import consolidated_verification, local_tests, targeted_local_tests
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs
from sandbox_executor.flow.review.consolidated_verification import _ConsolidatedTreeVerdict
from sandbox_executor.flow.review.git_identity import _review_git_env
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.flow.review.streaming_consolidation import (
    _consolidate_with_verification,
    _ConsolidationRequest,
    _Issue,
)
from sandbox_executor.flow.review.streaming_dispatch import _StreamingConfig, _StreamingCoordinator
from sandbox_executor.flow.review.streaming_drops import _DroppedPatch
from sandbox_executor.flow.review.streaming_singles import _single_patch_verifier
from sandbox_executor.git import run_git
from sandbox_executor.review_report import FindingDisposition, FindingRow
from sandbox_executor.review_target import ReviewTarget

LINT_CMD = ("uv", "run", "task", "lint")
FULL_SUITE_CMD = ("uv", "run", "task", "test")


def _init_repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    env = _review_git_env(os.environ)
    run_git(["init", "-b", "feature/singles"], cwd=str(repo))
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    run_git(["add", "-A"], cwd=str(repo))
    run_git(["commit", "-m", "seed"], cwd=str(repo), env=env)
    return repo, run_git(["rev-parse", "HEAD"], cwd=str(repo)).stdout.strip()


def _patch_for(rel: str, old: str, new: str) -> str:
    return f"diff --git a/{rel} b/{rel}\n--- a/{rel}\n+++ b/{rel}\n@@ -1 +1 @@\n-{old}\n+{new}\n"


def test_combined_failure_tries_each_patch_once_and_commits_passing_patches(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, {"a.py": "A = 1\n", "b.py": "B = 1\n", "c.py": "C = 1\n"})
    patches = [
        ("issue-a", _patch_for("a.py", "A = 1", "A = 2")),
        ("issue-b", _patch_for("b.py", "B = 1", "B = BROKEN")),
        ("issue-c", _patch_for("c.py", "C = 1", "C = 2")),
    ]
    tried: list[str] = []
    drops: list[_DroppedPatch] = []

    def single_verify(key: str, worktree: str) -> _ConsolidatedTreeVerdict:
        tried.append(key)
        if "BROKEN" in (Path(worktree) / "b.py").read_text(encoding="utf-8"):
            return _ConsolidatedTreeVerdict(False, False, "targeted tests", "test_b failed")
        return _ConsolidatedTreeVerdict(True, True)

    request = _ConsolidationRequest(
        str(repo),
        "feature/singles",
        base_sha,
        patches,
        "combined",
        drops=drops,
        finding_ids_by_key={"issue-a": ("FIND-A",), "issue-b": ("FIND-B",), "issue-c": ("FIND-C",)},
        single_verify=single_verify,
        message_for=lambda keys: f"accepted: {', '.join(keys)}",
    )
    sha, applied, error = _consolidate_with_verification(
        request, lambda _tree: _ConsolidatedTreeVerdict(False, False, "targeted tests", "combined fail")
    )

    assert error is None
    assert sha != base_sha
    assert applied == ("issue-a", "issue-c")
    assert tried == ["issue-a", "issue-b", "issue-c"]
    assert (repo / "a.py").read_text(encoding="utf-8") == "A = 2\n"
    assert (repo / "b.py").read_text(encoding="utf-8") == "B = 1\n"
    assert (repo / "c.py").read_text(encoding="utf-8") == "C = 2\n"
    assert "accepted: issue-a, issue-c" in run_git(["log", "-1", "--format=%B", sha], cwd=str(repo)).stdout
    assert len(drops) == 1
    assert drops[0].issue_key == "issue-b" and drops[0].finding_ids == ("FIND-B",)
    assert drops[0].reason == "failed_verification" and drops[0].check == "targeted tests"


def test_single_patch_verifier_runs_only_lint_and_targeted_tests_never_full_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_repo(tmp_path, {"a.py": "A = 1\n", "b.py": "B = 1\n"})
    runner_cmds: list[tuple[str, ...]] = []
    measured_requests: list[tuple[str, Any]] = []

    def fake_runner(args: Any, cwd: str, env: Any) -> subprocess.CompletedProcess[str]:
        runner_cmds.append(tuple(args))
        return subprocess.CompletedProcess(list(args), 0, stdout="", stderr="")

    def fake_measure(tree: str, **kwargs: Any) -> TestMeasurement:
        measured_requests.append((tree, kwargs))
        if (Path(tree) / "b.py").read_text(encoding="utf-8") == "B = 9\n":
            return TestMeasurement(0.0, 0, 1, 0, 1, None, "test_b failed", mode="targeted", seconds=0.2)
        return TestMeasurement(1.0, 1, 0, 0, 0, None, "", mode="targeted", seconds=0.1)

    monkeypatch.setattr(consolidated_verification, "_runner", fake_runner)
    monkeypatch.setattr(local_tests, "run_measurement", fake_measure)
    monkeypatch.setattr(local_tests, "changed_paths_since_merge_base", lambda _tree, _ref: frozenset(["changed.py"]))
    monkeypatch.setattr(targeted_local_tests, "background_suite_deferred", lambda _ctx: True)

    ctx = FlowContext(repo_dir=str(repo), execution_branch="feature/singles", targeted_review_tests=False)
    issues = [
        _Issue("issue-a", (FindingRow("FIND-A", "important", "a.py", 1, (), "fix a", "update a"),)),
        _Issue("issue-b", (FindingRow("FIND-B", "important", "b.py", 1, (), "fix b", "update b"),)),
    ]
    drops: list[_DroppedPatch] = []
    request = _ConsolidationRequest(
        str(repo),
        "feature/singles",
        base_sha,
        [("issue-a", _patch_for("a.py", "A = 1", "A = 2")), ("issue-b", _patch_for("b.py", "B = 1", "B = 9"))],
        "combined",
        drops=drops,
        finding_ids_by_key={"issue-a": ("FIND-A",), "issue-b": ("FIND-B",)},
        single_verify=_single_patch_verifier(ctx, issues),
    )

    sha, applied, error = _consolidate_with_verification(
        request, lambda _tree: _ConsolidatedTreeVerdict(False, False, "targeted tests", "combined fail")
    )

    assert error is None and sha != base_sha and applied == ("issue-a",)
    assert runner_cmds == [LINT_CMD, LINT_CMD]
    assert FULL_SUITE_CMD not in runner_cmds
    assert [req[1]["targeted"] for req in measured_requests] == [
        (["changed.py"], ["a.py"]),
        (["changed.py"], ["b.py"]),
    ]
    assert len(drops) == 1 and drops[0].issue_key == "issue-b" and drops[0].check == "targeted tests"


def test_coordinator_single_patch_recovery_reports_verified_outcome_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_repo(tmp_path, {"a.py": "A = 1\n", "b.py": "B = 1\n"})
    env = _review_git_env(os.environ)
    measured_requests: list[dict[str, Any]] = []

    def fake_measure(tree: str, **kwargs: Any) -> TestMeasurement:
        measured_requests.append(dict(kwargs))
        if (Path(tree) / "b.py").read_text(encoding="utf-8") == "B = BROKEN\n":
            return TestMeasurement(
                0.0, 0, 1, 0, 1, None, "FAILED tests/test_b.py::test_b", mode="targeted", seconds=0.2
            )
        return TestMeasurement(1.0, 1, 0, 0, 0, None, "", mode="targeted", seconds=0.1)

    def fake_rerun_ids(ids: tuple[str, ...], _env: Any, cwd: str) -> RerunResult:
        if (Path(cwd) / "b.py").read_text(encoding="utf-8") == "B = BROKEN\n":
            return RerunResult(False, ids, True, "FAILED tests/test_b.py::test_b", 1, 0.1)
        return RerunResult(True, (), True, "", 0, 0.05)

    monkeypatch.setattr(
        consolidated_verification,
        "_runner",
        lambda args, **_kwargs: subprocess.CompletedProcess(list(args), 0, stdout="", stderr=""),
    )
    monkeypatch.setattr(local_tests, "run_measurement", fake_measure)
    monkeypatch.setattr(local_tests, "run_failing_ids", fake_rerun_ids)
    monkeypatch.setattr(local_tests, "changed_paths_since_merge_base", lambda _tree, _ref: frozenset(["a.py"]))

    f_a = FindingRow("FIND-A", "important", "a.py", 1, (), "fix a", "update a")
    f_b = FindingRow("FIND-B", "important", "b.py", 1, (), "fix b", "update b")

    def resolver_fn(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        row = findings[0]
        content = "A = 2\n" if row.id == "FIND-A" else "B = BROKEN\n"
        (Path(worktree) / row.path).write_text(content, encoding="utf-8")
        run_git(["add", row.path], cwd=worktree)
        run_git(["commit", "-m", f"fix {row.id}"], cwd=worktree, env=env)
        sha = run_git(["rev-parse", "HEAD"], cwd=worktree).stdout.strip()
        disp = FindingDisposition(
            id=row.id,
            severity=row.severity,
            path=row.path,
            line=row.line,
            summary=row.summary,
            disposition="applied",
            commit_sha=sha,
        )
        return ResolverOutcome(dispositions=(disp,), head_sha=sha)

    ci_inputs = CiInspectionInputs(
        repo_dir=str(repo),
        review_target="feature/singles",
        proxy_env={},
        github=None,
        test_gate=None,
        ci_policy=CiWaitPolicy(60.0, 1.0, clock=lambda: 0.0, sleep=lambda _s: None),
        probe_ci=lambda: {"source": "github_cli", "total": 0, "passed": 0, "failed": 0, "pending": 0, "checks": []},
        wait_registration=lambda *_a, **_k: None,
        pr_allowed=True,
        ci_registration_timeout=None,
        ci_poll_interval=1.0,
        clock=lambda: 0.0,
        sleep=lambda _s: None,
    )
    ctx = FlowContext(repo_dir=str(repo), execution_branch="feature/singles", targeted_review_tests=True)
    target = ReviewTarget(raw="feature/singles", head_branch="feature/singles", head_sha=base_sha, base_branch="main")
    cfg = _StreamingConfig(
        context=ctx,
        target=target,
        iteration=1,
        ci_inputs=ci_inputs,
        run_resolver_fn=resolver_fn,
        push_fn=lambda *_a: (True, None),
        verify_fn=lambda _tree: _ConsolidatedTreeVerdict(
            False, False, "uv run task test", "FAILED tests/test_b.py::test_b"
        ),
    )
    coord = _StreamingCoordinator(cfg)
    outcome, *_rest = coord.run({"source": "github_cli", "checks": []}, [f_a, f_b])

    assert outcome.pushed is True and outcome.error is None
    assert outcome.lint_passed is True and outcome.tests_passed is True
    assert coord._recorder is not None and coord._recorder.verdict is not None
    assert coord._recorder.verdict.lint_passed is True and coord._recorder.verdict.tests_passed is True
    assert (repo / "a.py").read_text(encoding="utf-8") == "A = 2\n"
    assert (repo / "b.py").read_text(encoding="utf-8") == "B = 1\n"
    assert all("targeted" in req for req in measured_requests) and len(measured_requests) == 4


def test_single_resolver_partial_land_logs_ledgers_and_annotates_mixed_applied_and_open(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from sandbox_executor.flow.review import adjudication as review_adjudication
    from sandbox_executor.flow.review.loop_resolver_step import _run_resolver_step
    from sandbox_executor.flow.review.loop_state import _ReviewLoopState
    from sandbox_executor.ledger.merged import read_merged_rows

    repo, base_sha = _init_repo(tmp_path, {"alpha.py": "A = 1\n", "beta.py": "B = 1\n"})
    ledger = tmp_path / "executions.jsonl"
    f_shared_applied = FindingRow("FIND-SHARED-1", "important", "alpha.py", 1, (), "s1", "r1")
    f_shared_open = FindingRow("FIND-SHARED-2", "important", "alpha.py", 2, (), "s2", "r2")
    f_clean = FindingRow("FIND-CLEAN", "important", "beta.py", 1, (), "s3", "r3")
    state = _ReviewLoopState.create(1, 5, False, review_target="feature/singles")
    state.iteration = 1
    state.resolved_target = ReviewTarget(
        raw="feature/singles", head_branch="feature/singles", head_sha=base_sha, base_branch="main"
    )
    env = _review_git_env(os.environ)

    def single_partial_push(*, findings: list[FindingRow], **_kwargs: Any) -> ResolverOutcome:
        (repo / "beta.py").write_text("B = 2\n", encoding="utf-8")
        run_git(["add", "beta.py"], cwd=str(repo))
        run_git(["commit", "-m", "fix beta"], cwd=str(repo), env=env)
        new_sha = run_git(["rev-parse", "HEAD"], cwd=str(repo)).stdout.strip()
        return ResolverOutcome(
            dispositions=(
                FindingDisposition(
                    f_clean.id,
                    f_clean.severity,
                    f_clean.path,
                    f_clean.line,
                    f_clean.summary,
                    "applied",
                    commit_sha=new_sha,
                ),
                FindingDisposition(
                    f_shared_applied.id,
                    f_shared_applied.severity,
                    f_shared_applied.path,
                    f_shared_applied.line,
                    f_shared_applied.summary,
                    "open",
                    evidence="held back: mixed applied and open on shared file alpha.py",
                ),
                FindingDisposition(
                    f_shared_open.id,
                    f_shared_open.severity,
                    f_shared_open.path,
                    f_shared_open.line,
                    f_shared_open.summary,
                    "open",
                    evidence="held back: mixed applied and open on shared file alpha.py",
                ),
            ),
            head_sha=new_sha,
            pushed=True,
        )

    class _Recorder:
        def record(self, _iteration: int, dispositions: Any) -> int:
            state.all_dispositions.extend(dispositions)
            return len(dispositions)

    class _Gate:
        def accept_resolver_evidence(self, _sha: str, _rejected: Any) -> None:
            return None

        def record_resolver_passed_head(self, *_a: Any, **_k: Any) -> None:
            return None

    ctx = FlowContext(repo_dir=str(repo), target_worktree=str(repo), execution_branch="feature/singles")
    rt: Any = SimpleNamespace(
        context=ctx,
        repo_dir=str(repo),
        exec_file=str(ledger),
        review_target="feature/singles",
        resolver_enabled=True,
        effective_dry_run=False,
        ci_seams=None,
        run_resolver_fn=single_partial_push,
        recorder=_Recorder(),
        test_gate=_Gate(),
        proxy_env={},
    )
    continued = _run_resolver_step(
        rt,
        state,
        review_adjudication.Adjudication(actionable=(f_shared_applied, f_shared_open, f_clean)),
        False,
        lambda *_a: "fp",
    )

    assert continued is True
    logs = "\n".join(rt.context.logs)
    assert "mixed applied and open" in logs
    assert "FIND-SHARED-1" in logs and "FIND-SHARED-2" in logs
    drop_rows = [row for row in read_merged_rows(str(ledger)) if row.get("dropped_patch_reason")]
    assert len(drop_rows) == 1
    assert "mixed applied and open" in drop_rows[0]["error_context"]
    assert set(drop_rows[0]["review_finding_ids"]) == {"FIND-SHARED-1", "FIND-SHARED-2"}
    carried_by_id = {row.id: row for row in state.carried_rows}
    assert "mixed applied and open" in carried_by_id["FIND-SHARED-1"].recommendation
    assert "mixed applied and open" in carried_by_id["FIND-SHARED-2"].recommendation
