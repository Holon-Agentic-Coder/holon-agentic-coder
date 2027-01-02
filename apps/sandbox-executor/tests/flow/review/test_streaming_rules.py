from __future__ import annotations

import json
import os
import stat
import subprocess
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint.test_failure_classify import RerunResult
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review import consolidated_verification, local_tests
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs
from sandbox_executor.flow.review.consolidated_verification import _ConsolidatedTreeVerdict
from sandbox_executor.flow.review.git_identity import _review_git_env
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.flow.review.streaming_dispatch import _StreamingConfig, _StreamingCoordinator
from sandbox_executor.flow.review.streaming_landing import _CombinedTreeVerifier, _verdict_improved
from sandbox_executor.flow.review.streaming_singles import _SingleTryContext, _try_patches_singly
from sandbox_executor.git import run_git
from sandbox_executor.review_report import FindingDisposition, FindingRow
from sandbox_executor.review_target import ReviewTarget

from tests.flow.review.test_streaming_buildup_and_collection import (
    _BULK_EDITS,
    _BULK_FILES,
    _init_real_repo,
    _patch_replacing,
    _try_context,
)

_BRANCH = "feature/r1-r4"


def _init_repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    env = _review_git_env(os.environ)
    run_git(["init", "-b", _BRANCH], cwd=str(repo))
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    run_git(["add", "-A"], cwd=str(repo))
    run_git(["commit", "-m", "seed"], cwd=str(repo), env=env)
    return repo, run_git(["rev-parse", "HEAD"], cwd=str(repo)).stdout.strip()


def _make_coordinator(
    repo: Path,
    base_sha: str,
    resolver_fn: Callable[..., Any],
    **options: Any,
) -> tuple[_StreamingCoordinator, FlowContext]:
    ctx = FlowContext(
        repo_dir=str(repo),
        target_worktree=str(repo),
        execution_branch=_BRANCH,
        targeted_review_tests=options.get("targeted_review_tests", True),
    )
    ci_inputs = CiInspectionInputs(
        repo_dir=str(repo),
        review_target=_BRANCH,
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
    target = ReviewTarget(raw=_BRANCH, head_branch=_BRANCH, head_sha=base_sha, base_branch="main")
    cfg = _StreamingConfig(
        context=ctx,
        target=target,
        iteration=1,
        ci_inputs=ci_inputs,
        run_resolver_fn=resolver_fn,
        push_fn=lambda *_a: (True, None),
        verify_fn=options.get("verify_fn"),
        single_verify_fn=options.get("single_verify_fn"),
        combined_verify_fn=options.get("combined_verify_fn"),
        exec_file=options.get("exec_file", ""),
        review_target=_BRANCH,
    )
    return _StreamingCoordinator(cfg), ctx


def _commit_resolver(edits: dict[str, tuple[str, str]]) -> Callable[..., ResolverOutcome]:
    env = _review_git_env(os.environ)

    def resolve(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        row = findings[0]
        rel, content = edits[row.id]
        path = Path(worktree) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        run_git(["add", rel], cwd=worktree)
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

    return resolve


def _patch_for(rel: str, old: str, new: str) -> str:
    return f"diff --git a/{rel} b/{rel}\n--- a/{rel}\n+++ b/{rel}\n@@ -1 +1 @@\n-{old}\n+{new}\n"


def _findings_for(specs: Sequence[tuple[str, str]]) -> list[FindingRow]:
    return [FindingRow(fid, "important", rel, 1, (), f"fix {fid}", f"update {rel}") for fid, rel in specs]


def test_r1_case_a_patch_one_breaks_test_selected_only_by_patch_two_drops_patch_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_repo(tmp_path, {"a.py": "A = 1\n", "b.py": "B = 1\n", "c.py": "C = 1\n"})
    monkeypatch.setattr(
        consolidated_verification,
        "_runner",
        lambda args, **_kw: subprocess.CompletedProcess(list(args), 0, stdout="", stderr=""),
    )
    monkeypatch.setattr(local_tests, "changed_paths_since_merge_base", lambda _t, _r: frozenset())

    def fake_measure(tree: str, **kwargs: Any) -> TestMeasurement:
        _changed, named = kwargs["targeted"]
        if "b.py" in named and "BAD" in (Path(tree) / "a.py").read_text(encoding="utf-8"):
            return TestMeasurement(
                0.0, 0, 1, 0, 1, None, "FAILED tests/test_b.py::test_b", mode="targeted", seconds=0.1
            )
        return TestMeasurement(1.0, 1, 0, 0, 0, None, "", mode="targeted", seconds=0.1)

    def fake_rerun(ids: tuple[str, ...], _env: Any, cwd: str) -> RerunResult:
        if "tests/test_b.py::test_b" in ids and "BAD" in (Path(cwd) / "a.py").read_text(encoding="utf-8"):
            return RerunResult(False, ("tests/test_b.py::test_b",), True, "FAILED tests/test_b.py::test_b", 1, 0.1)
        return RerunResult(True, (), True, "", 0, 0.05)

    monkeypatch.setattr(local_tests, "run_measurement", fake_measure)
    monkeypatch.setattr(local_tests, "run_failing_ids", fake_rerun)

    findings = _findings_for([("F1", "a.py"), ("F2", "b.py"), ("F3", "c.py")])
    resolver = _commit_resolver({"F1": ("a.py", "A = BAD\n"), "F2": ("b.py", "B = 2\n"), "F3": ("c.py", "C = 2\n")})
    coord, _ctx = _make_coordinator(
        repo,
        base_sha,
        resolver,
        verify_fn=lambda _t: _ConsolidatedTreeVerdict(False, False, "targeted tests", "FAILED tests/test_b.py::test_b"),
    )
    outcome, *_rest = coord.run({"source": "github_cli", "checks": []}, findings)

    assert outcome.pushed is True and outcome.error is None
    assert (repo / "a.py").read_text(encoding="utf-8") == "A = 1\n"
    assert (repo / "b.py").read_text(encoding="utf-8") == "B = 2\n"
    assert (repo / "c.py").read_text(encoding="utf-8") == "C = 2\n"
    assert len(coord.dropped_patches) == 1
    assert coord.dropped_patches[0].finding_ids == ("F1",)
    assert coord.dropped_patches[0].check == "targeted tests"


def test_r1_case_b_patch_two_edits_other_file_rejected_tree_never_pushed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_repo(
        tmp_path, {"a.py": "A = 1\n", "b.py": "B = 1\n", "other.py": "O = 1\n", "c.py": "C = 1\n"}
    )
    monkeypatch.setattr(
        consolidated_verification,
        "_runner",
        lambda args, **_kw: subprocess.CompletedProcess(list(args), 0, stdout="", stderr=""),
    )
    monkeypatch.setattr(local_tests, "changed_paths_since_merge_base", lambda _t, _r: frozenset())

    def fake_measure(tree: str, **kwargs: Any) -> TestMeasurement:
        _changed, named = kwargs["targeted"]
        if "b.py" in named and "BAD" in (Path(tree) / "a.py").read_text(encoding="utf-8"):
            return TestMeasurement(
                0.0, 0, 1, 0, 1, None, "FAILED tests/test_b.py::test_b", mode="targeted", seconds=0.1
            )
        return TestMeasurement(1.0, 1, 0, 0, 0, None, "", mode="targeted", seconds=0.1)

    def fake_rerun(ids: tuple[str, ...], _env: Any, cwd: str) -> RerunResult:
        if "tests/test_b.py::test_b" in ids and "BAD" in (Path(cwd) / "a.py").read_text(encoding="utf-8"):
            return RerunResult(False, ("tests/test_b.py::test_b",), True, "FAILED tests/test_b.py::test_b", 1, 0.1)
        return RerunResult(True, (), True, "", 0, 0.05)

    monkeypatch.setattr(local_tests, "run_measurement", fake_measure)
    monkeypatch.setattr(local_tests, "run_failing_ids", fake_rerun)

    findings = _findings_for([("F1", "a.py"), ("F2", "b.py"), ("F3", "c.py")])
    resolver = _commit_resolver({"F1": ("a.py", "A = BAD\n"), "F2": ("other.py", "O = 2\n"), "F3": ("c.py", "C = 2\n")})
    coord, _ctx = _make_coordinator(
        repo,
        base_sha,
        resolver,
        verify_fn=lambda _t: _ConsolidatedTreeVerdict(False, False, "targeted tests", "FAILED tests/test_b.py::test_b"),
    )
    outcome, *_rest = coord.run({"source": "github_cli", "checks": []}, findings)

    assert outcome.pushed is True and outcome.error is None
    assert (repo / "a.py").read_text(encoding="utf-8") == "A = 1\n"
    assert (repo / "other.py").read_text(encoding="utf-8") == "O = 2\n"
    assert (repo / "c.py").read_text(encoding="utf-8") == "C = 2\n"


def test_r1_case_c_initial_full_run_fails_unselected_test_nothing_failing_lands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_repo(
        tmp_path,
        {"a.py": "A = 1\n", "b.py": "B = 1\n", "tests/test_hidden.py": "def test_hidden():\n    pass\n"},
    )
    monkeypatch.setattr(
        consolidated_verification,
        "_runner",
        lambda args, **_kw: subprocess.CompletedProcess(list(args), 0, stdout="", stderr=""),
    )
    monkeypatch.setattr(local_tests, "changed_paths_since_merge_base", lambda _t, _r: frozenset())
    monkeypatch.setattr(
        local_tests,
        "run_measurement",
        lambda _t, **_kw: TestMeasurement(1.0, 1, 0, 0, 0, None, "", mode="targeted", seconds=0.1),
    )

    def fake_rerun(ids: tuple[str, ...], _env: Any, cwd: str) -> RerunResult:
        if "tests/test_hidden.py::test_hidden" in ids and "BAD" in (Path(cwd) / "a.py").read_text(encoding="utf-8"):
            return RerunResult(
                False, ("tests/test_hidden.py::test_hidden",), True, "FAILED tests/test_hidden.py::test_hidden", 1, 0.1
            )
        return RerunResult(True, (), True, "", 0, 0.05)

    monkeypatch.setattr(local_tests, "run_failing_ids", fake_rerun)

    findings = _findings_for([("F1", "a.py"), ("F2", "b.py")])
    resolver = _commit_resolver({"F1": ("a.py", "A = BAD\n"), "F2": ("b.py", "B = 2\n")})
    coord, _ctx = _make_coordinator(
        repo,
        base_sha,
        resolver,
        verify_fn=lambda _t: _ConsolidatedTreeVerdict(
            False, False, "uv run task test", "FAILED tests/test_hidden.py::test_hidden"
        ),
    )
    outcome, *_rest = coord.run({"source": "github_cli", "checks": []}, findings)

    assert outcome.pushed is True and outcome.error is None
    assert (repo / "a.py").read_text(encoding="utf-8") == "A = 1\n"
    assert (repo / "b.py").read_text(encoding="utf-8") == "B = 2\n"


def test_r1_base_red_patch_two_fixes_it_patch_three_breaks_lint_lands_one_and_two(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, {"a.py": "A = 1\n", "b.py": "B = 1\n", "c.py": "C = 1\n"})

    def check_tree(wt: str) -> _ConsolidatedTreeVerdict:
        if "LINT_ERR" in (Path(wt) / "c.py").read_text(encoding="utf-8"):
            return _ConsolidatedTreeVerdict(False, False, "uv run task lint", "E999 lint error")
        if "FIXED" not in (Path(wt) / "b.py").read_text(encoding="utf-8"):
            return _ConsolidatedTreeVerdict(False, False, "targeted tests", "FAILED tests/test_base.py::test_red")
        return _ConsolidatedTreeVerdict(True, True)

    findings = _findings_for([("F1", "a.py"), ("F2", "b.py"), ("F3", "c.py")])
    resolver = _commit_resolver(
        {"F1": ("a.py", "A = 2\n"), "F2": ("b.py", "B = FIXED\n"), "F3": ("c.py", "C = LINT_ERR\n")}
    )
    coord, _ctx = _make_coordinator(
        repo,
        base_sha,
        resolver,
        verify_fn=check_tree,
        single_verify_fn=lambda _k, wt: check_tree(wt),
        combined_verify_fn=lambda wt, _extra: check_tree(wt),
    )
    outcome, *_rest = coord.run({"source": "github_cli", "checks": []}, findings)

    assert outcome.pushed is True and outcome.error is None
    assert (repo / "a.py").read_text(encoding="utf-8") == "A = 2\n"
    assert (repo / "b.py").read_text(encoding="utf-8") == "B = FIXED\n"
    assert (repo / "c.py").read_text(encoding="utf-8") == "C = 1\n"
    assert len(coord.dropped_patches) == 1
    assert coord.dropped_patches[0].finding_ids == ("F3",) and coord.dropped_patches[0].check == "uv run task lint"


def test_r1_only_base_red_remaining_lands_nothing_with_already_failing_reason(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, {"a.py": "A = 1\n", "b.py": "B = 1\n"})
    red = _ConsolidatedTreeVerdict(False, False, "targeted tests", "FAILED tests/test_base.py::test_red")
    findings = _findings_for([("F1", "a.py"), ("F2", "b.py")])
    resolver = _commit_resolver({"F1": ("a.py", "A = 2\n"), "F2": ("b.py", "B = 2\n")})
    coord, _ctx = _make_coordinator(
        repo,
        base_sha,
        resolver,
        verify_fn=lambda _wt: red,
        single_verify_fn=lambda _k, _wt: red,
        combined_verify_fn=lambda _wt, _extra: red,
    )
    outcome, *_rest = coord.run({"source": "github_cli", "checks": []}, findings)

    assert outcome.pushed is False
    assert outcome.error is not None
    assert "targeted tests" in outcome.error and "FAILED tests/test_base.py::test_red" in outcome.error
    assert len(coord.dropped_patches) == 2
    assert all("already failing before the round" in d.detail for d in coord.dropped_patches)


def test_r1_patches_failing_only_together_drops_later_patch_and_lands_earlier(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, {"a.py": "A = 1\n", "b.py": "B = 1\n"})

    def check_tree(wt: str) -> _ConsolidatedTreeVerdict:
        a_changed = (Path(wt) / "a.py").read_text(encoding="utf-8") == "A = 2\n"
        b_changed = (Path(wt) / "b.py").read_text(encoding="utf-8") == "B = 2\n"
        if a_changed and b_changed:
            return _ConsolidatedTreeVerdict(False, False, "targeted tests", "FAILED tests/test_pair.py::test_clash")
        return _ConsolidatedTreeVerdict(True, True)

    findings = _findings_for([("F1", "a.py"), ("F2", "b.py")])
    resolver = _commit_resolver({"F1": ("a.py", "A = 2\n"), "F2": ("b.py", "B = 2\n")})
    coord, _ctx = _make_coordinator(
        repo,
        base_sha,
        resolver,
        verify_fn=check_tree,
        single_verify_fn=lambda _k, wt: check_tree(wt),
        combined_verify_fn=lambda wt, _extra: check_tree(wt),
    )
    outcome, *_rest = coord.run({"source": "github_cli", "checks": []}, findings)

    assert outcome.pushed is True and outcome.error is None
    assert (repo / "a.py").read_text(encoding="utf-8") == "A = 2\n"
    assert (repo / "b.py").read_text(encoding="utf-8") == "B = 1\n"
    assert len(coord.dropped_patches) == 1 and coord.dropped_patches[0].finding_ids == ("F2",)


def test_r1_unreadable_failed_verification_lands_nothing_and_keeps_first_error(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, {"a.py": "A = 1\n", "b.py": "B = 1\n"})
    unreadable = _ConsolidatedTreeVerdict(False, False, "uv run task test", "internal pytest crash without node id")
    findings = _findings_for([("F1", "a.py"), ("F2", "b.py")])
    resolver = _commit_resolver({"F1": ("a.py", "A = 2\n"), "F2": ("b.py", "B = 2\n")})
    coord, _ctx = _make_coordinator(
        repo,
        base_sha,
        resolver,
        verify_fn=lambda _wt: unreadable,
        single_verify_fn=lambda _k, _wt: _ConsolidatedTreeVerdict(True, True),
        combined_verify_fn=lambda _wt, _extra: _ConsolidatedTreeVerdict(True, True),
    )
    outcome, *_rest = coord.run({"source": "github_cli", "checks": []}, findings)

    assert outcome.pushed is False
    assert outcome.error is not None
    assert "uv run task test" in outcome.error and "internal pytest crash without node id" in outcome.error
    assert len(coord.dropped_patches) == 2


def test_r1_without_targeted_switch_drops_all_patches_with_check_named(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, {"a.py": "A = 1\n", "b.py": "B = 1\n"})
    findings = _findings_for([("F1", "a.py"), ("F2", "b.py")])
    resolver = _commit_resolver({"F1": ("a.py", "A = 2\n"), "F2": ("b.py", "B = 2\n")})
    coord, _ctx = _make_coordinator(
        repo,
        base_sha,
        resolver,
        verify_fn=lambda _wt: _ConsolidatedTreeVerdict(False, False, "uv run task test", "FAILED tests/t.py::test_x"),
        targeted_review_tests=False,
    )
    outcome, *_rest = coord.run({"source": "github_cli", "checks": []}, findings)

    assert outcome.pushed is False
    assert len(coord.dropped_patches) == 2
    assert all(d.reason == "failed_verification" and d.check == "uv run task test" for d in coord.dropped_patches)


@pytest.mark.parametrize("bad_key", ["review:b.py", "review:c.py"])
def test_r3_dirty_tracked_and_untracked_files_from_verifier_never_enter_commit(tmp_path: Path, bad_key: str) -> None:
    repo, base_sha = _init_repo(tmp_path, {"a.py": "A = 1\n", "b.py": "B = 1\n", "c.py": "C = 1\n", "t.txt": "clean\n"})
    seen_clean: list[bool] = []

    def dirtying_verify(key: str, wt: str) -> _ConsolidatedTreeVerdict:
        seen_clean.append(
            (Path(wt) / "t.txt").read_text(encoding="utf-8") == "clean\n" and not (Path(wt) / "junk.tmp").exists()
        )
        (Path(wt) / "t.txt").write_text(f"mutated by {key}\n", encoding="utf-8")
        (Path(wt) / "junk.tmp").write_text("untracked\n", encoding="utf-8")
        if key == bad_key:
            return _ConsolidatedTreeVerdict(False, False, "targeted tests", "FAILED tests/t.py::test_bad")
        return _ConsolidatedTreeVerdict(True, True)

    def combined_dirty(wt: str, _extra: tuple[str, ...]) -> _ConsolidatedTreeVerdict:
        seen_clean.append(
            (Path(wt) / "t.txt").read_text(encoding="utf-8") == "clean\n" and not (Path(wt) / "junk.tmp").exists()
        )
        (Path(wt) / "t.txt").write_text("mutated by combined\n", encoding="utf-8")
        (Path(wt) / "junk.tmp").write_text("untracked\n", encoding="utf-8")
        return _ConsolidatedTreeVerdict(True, True)

    findings = _findings_for([("F1", "a.py"), ("F2", "b.py"), ("F3", "c.py")])
    resolver = _commit_resolver({"F1": ("a.py", "A = 2\n"), "F2": ("b.py", "B = 2\n"), "F3": ("c.py", "C = 2\n")})
    coord, _ctx = _make_coordinator(
        repo,
        base_sha,
        resolver,
        verify_fn=lambda _wt: _ConsolidatedTreeVerdict(False, False, "targeted tests", "FAILED tests/t.py::test_bad"),
        single_verify_fn=dirtying_verify,
        combined_verify_fn=combined_dirty,
    )
    outcome, *_rest = coord.run({"source": "github_cli", "checks": []}, findings)

    assert outcome.pushed is True and outcome.error is None
    assert all(seen_clean)
    assert (repo / "t.txt").read_text(encoding="utf-8") == "clean\n"
    assert not (repo / "junk.tmp").exists()
    committed_files = run_git(["show", "--name-only", "--format=", outcome.head_sha], cwd=str(repo)).stdout.splitlines()
    assert "t.txt" not in committed_files and "junk.tmp" not in committed_files


def test_r4_pre_commit_hook_refusal_reconciles_all_unlanded_patches(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, {"a.py": "A = 1\n", "b.py": "B = 1\n"})
    hook = repo / ".git" / "hooks" / "pre-commit"
    exec_file = tmp_path / "executions.jsonl"
    findings = _findings_for([("F1", "a.py"), ("F2", "b.py")])
    resolver = _commit_resolver({"F1": ("a.py", "A = 2\n"), "F2": ("b.py", "B = 2\n")})
    barrier = threading.Barrier(2, timeout=5.0)

    def resolver_then_install_hook(**kwargs: Any) -> ResolverOutcome:
        res = resolver(**kwargs)
        # why: wait until both resolver commits finish before installing the hook that blocks the consolidated commit.
        if barrier.wait() == 0:
            hook.write_text("#!/bin/sh\necho 'hook refused commit' >&2\nexit 1\n", encoding="utf-8")
            hook.chmod(hook.stat().st_mode | stat.S_IEXEC)
            run_git(["config", "core.hooksPath", str(hook.parent)], cwd=str(repo))
        return res

    coord, ctx = _make_coordinator(
        repo,
        base_sha,
        resolver_then_install_hook,
        verify_fn=lambda _wt: _ConsolidatedTreeVerdict(True, True),
        exec_file=str(exec_file),
    )
    outcome, *_rest = coord.run({"source": "github_cli", "checks": []}, findings)

    assert outcome.pushed is False
    assert {d.issue_key for d in coord.dropped_patches} == {"review:a.py", "review:b.py"}
    assert any("F1" in line for line in ctx.logs) and any("F2" in line for line in ctx.logs)
    rows = [json.loads(line) for line in exec_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert {fid for row in rows for fid in row.get("review_finding_ids", [])} >= {"F1", "F2"}
    assert {row.id for row in coord.dropped_findings} == {"F1", "F2"}


def test_r4_verifier_exception_after_conflict_reconciles_both_conflict_and_exception(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, {"a.py": "A = 1\n", "b.py": "B = 1\n"})
    exec_file = tmp_path / "executions.jsonl"
    findings = _findings_for([("F1", "a.py"), ("F2", "a.py"), ("F3", "b.py")])

    def raising_verify(_wt: str) -> _ConsolidatedTreeVerdict:
        raise RuntimeError("verifier exploded")

    env = _review_git_env(os.environ)

    def resolve_with_conflict(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        row = findings[0]
        rel = "a.py" if row.id in ("F1", "F2") else "b.py"
        val = "A = 2\n" if row.id == "F1" else ("A = 3\n" if row.id == "F2" else "B = 2\n")
        (Path(worktree) / rel).write_text(val, encoding="utf-8")
        run_git(["add", rel], cwd=worktree)
        run_git(["commit", "-m", f"fix {row.id}"], cwd=worktree, env=env)
        sha = run_git(["rev-parse", "HEAD"], cwd=worktree).stdout.strip()
        disps = tuple(
            FindingDisposition(
                id=r.id,
                severity=r.severity,
                path=r.path,
                line=r.line,
                summary=r.summary,
                disposition="applied",
                commit_sha=sha,
            )
            for r in findings
        )
        return ResolverOutcome(dispositions=disps, head_sha=sha)

    coord, ctx = _make_coordinator(
        repo, base_sha, resolve_with_conflict, verify_fn=raising_verify, exec_file=str(exec_file)
    )
    # why: put F1 and F2 in separate issues so F2 conflicts against F1 while F3 applies before the verifier raises.
    coord.submit_findings([findings[0]])
    coord.submit_findings([FindingRow("F2", "important", "a2", 1, (), "fix F2", "update a")])
    coord.submit_findings([findings[2]])
    outcome, *_rest = coord.run({"source": "github_cli", "checks": []}, ())

    assert outcome.pushed is False
    by_key = {d.issue_key: d for d in coord.dropped_patches}
    assert set(by_key) == {"review:a.py", "review:a2", "review:b.py"}
    assert any(d.reason == "conflict" for d in by_key.values())
    assert any(d.reason == "consolidation_error" and "verifier exploded" in d.detail for d in by_key.values())
    assert all(any(fid in line for line in ctx.logs) for fid in ("F1", "F2", "F3"))
    rows = [json.loads(line) for line in exec_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert {fid for row in rows for fid in row.get("review_finding_ids", [])} >= {"F1", "F2", "F3"}
    assert {row.id for row in coord.dropped_findings} == {"F1", "F2", "F3"}


def test_guard_uncommitted_edit_of_applied_finding_without_commit_is_not_pushed(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, {"a.py": "A = 1\n"})
    findings = _findings_for([("F1", "a.py")])

    def uncommitted_resolver(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        (Path(worktree) / "a.py").write_text("A = UNCOMMITTED\n", encoding="utf-8")
        row = findings[0]
        disp = FindingDisposition(
            id=row.id, severity=row.severity, path=row.path, line=row.line, summary=row.summary, disposition="applied"
        )
        return ResolverOutcome(dispositions=(disp,), head_sha=base_sha)

    coord, _ctx = _make_coordinator(
        repo, base_sha, uncommitted_resolver, verify_fn=lambda _wt: _ConsolidatedTreeVerdict(True, True)
    )
    outcome, *_rest = coord.run({"source": "github_cli", "checks": []}, findings)

    assert outcome.pushed is False
    assert (repo / "a.py").read_text(encoding="utf-8") == "A = 1\n"
    assert len(coord.dropped_patches) == 1 and coord.dropped_patches[0].reason == "empty"


def test_guard_conflict_inside_single_tries_is_recorded_in_drops(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, {"a.py": "A = 1\n", "b.py": "B = 1\n"})
    patches = [
        ("issue-a1", _patch_for("a.py", "A = 1", "A = 2")),
        ("issue-a2", _patch_for("a.py", "A = 1", "A = 3")),
        ("issue-b", _patch_for("b.py", "B = 1", "B = 2")),
    ]
    ctx = _SingleTryContext(
        worktree=str(repo),
        expected=base_sha,
        finding_ids_by_key={"issue-a1": ("F1",), "issue-a2": ("F2",), "issue-b": ("F3",)},
        single_verify=lambda _k, _wt: _ConsolidatedTreeVerdict(True, True),
        message_for=lambda keys: f"apply {', '.join(keys)}",
        combined_verify=lambda _wt, _extra: _ConsolidatedTreeVerdict(True, True),
        initial_verdict=_ConsolidatedTreeVerdict(False, False, "targeted tests", "FAILED tests/t.py::test_x"),
    )
    sha, applied, drops, err, _verdict = _try_patches_singly(ctx, patches)

    assert err is None and sha != base_sha
    assert applied == ("issue-a1", "issue-b")
    assert len(drops) == 1
    assert drops[0].issue_key == "issue-a2" and drops[0].reason == "conflict" and drops[0].finding_ids == ("F2",)


def test_m1_dropped_patch_adding_new_failing_test_file_omits_absent_id_and_lands_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_repo(tmp_path, {"a.py": "A = 1\n", "b.py": "B = 1\n", "c.py": "C = 1\n"})
    monkeypatch.setattr(
        consolidated_verification,
        "_runner",
        lambda args, **_kw: subprocess.CompletedProcess(list(args), 0, stdout="", stderr=""),
    )
    monkeypatch.setattr(local_tests, "changed_paths_since_merge_base", lambda _t, _r: frozenset())

    def fake_measure(tree: str, **_kwargs: Any) -> TestMeasurement:
        if (Path(tree) / "tests/test_new.py").exists():
            return TestMeasurement(
                0.0, 0, 1, 0, 1, None, "FAILED tests/test_new.py::test_new_fail", mode="targeted", seconds=0.1
            )
        return TestMeasurement(1.0, 1, 0, 0, 0, None, "", mode="targeted", seconds=0.1)

    def fake_rerun(ids: tuple[str, ...], _env: Any, cwd: str) -> RerunResult:
        for tid in ids:
            rel = tid.split("::", 1)[0]
            if not (Path(cwd) / rel).exists():
                return RerunResult(False, (), True, f"ERROR: file not found: {rel}", 4, 0.1)
        return RerunResult(True, (), True, "", 0, 0.05)

    monkeypatch.setattr(local_tests, "run_measurement", fake_measure)
    monkeypatch.setattr(local_tests, "run_failing_ids", fake_rerun)

    findings = _findings_for([("F1", "a.py"), ("F2", "b.py"), ("F3", "c.py")])
    resolver = _commit_resolver(
        {
            "F1": ("tests/test_new.py", "def test_new_fail():\n    assert False\n"),
            "F2": ("b.py", "B = 2\n"),
            "F3": ("c.py", "C = 2\n"),
        }
    )
    coord, _ctx = _make_coordinator(
        repo,
        base_sha,
        resolver,
        verify_fn=lambda _t: _ConsolidatedTreeVerdict(
            False, False, "targeted tests", "FAILED tests/test_new.py::test_new_fail"
        ),
    )
    outcome, *_rest = coord.run({"source": "github_cli", "checks": []}, findings)

    assert outcome.pushed is True and outcome.error is None
    assert not (repo / "tests/test_new.py").exists()
    assert (repo / "b.py").read_text(encoding="utf-8") == "B = 2\n"
    assert (repo / "c.py").read_text(encoding="utf-8") == "C = 2\n"
    assert len(coord.dropped_patches) == 1 and coord.dropped_patches[0].finding_ids == ("F1",)


def test_m1_dropped_patch_adding_failing_test_function_omits_absent_id_and_lands_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_repo(
        tmp_path,
        {
            "a.py": "A = 1\n",
            "b.py": "B = 1\n",
            "c.py": "C = 1\n",
            "tests/test_existing.py": "def test_ok():\n    assert True\n",
        },
    )
    monkeypatch.setattr(
        consolidated_verification,
        "_runner",
        lambda args, **_kw: subprocess.CompletedProcess(list(args), 0, stdout="", stderr=""),
    )
    monkeypatch.setattr(local_tests, "changed_paths_since_merge_base", lambda _t, _r: frozenset())

    def fake_measure(tree: str, **_kwargs: Any) -> TestMeasurement:
        text = (Path(tree) / "tests/test_existing.py").read_text(encoding="utf-8")
        if "def test_added_fail" in text:
            return TestMeasurement(
                0.0, 0, 1, 0, 1, None, "FAILED tests/test_existing.py::test_added_fail", mode="targeted", seconds=0.1
            )
        return TestMeasurement(1.0, 1, 0, 0, 0, None, "", mode="targeted", seconds=0.1)

    def fake_rerun(ids: tuple[str, ...], _env: Any, cwd: str) -> RerunResult:
        text = (Path(cwd) / "tests/test_existing.py").read_text(encoding="utf-8")
        if "tests/test_existing.py::test_added_fail" in ids and "def test_added_fail" not in text:
            return RerunResult(False, (), True, "ERROR: not found: test_added_fail", 4, 0.1)
        return RerunResult(True, (), True, "", 0, 0.05)

    monkeypatch.setattr(local_tests, "run_measurement", fake_measure)
    monkeypatch.setattr(local_tests, "run_failing_ids", fake_rerun)

    findings = _findings_for([("F1", "a.py"), ("F2", "b.py"), ("F3", "c.py")])
    resolver = _commit_resolver(
        {
            "F1": (
                "tests/test_existing.py",
                "def test_ok():\n    assert True\n\ndef test_added_fail():\n    assert False\n",
            ),
            "F2": ("b.py", "B = 2\n"),
            "F3": ("c.py", "C = 2\n"),
        }
    )
    coord, _ctx = _make_coordinator(
        repo,
        base_sha,
        resolver,
        verify_fn=lambda _t: _ConsolidatedTreeVerdict(
            False, False, "targeted tests", "FAILED tests/test_existing.py::test_added_fail"
        ),
    )
    outcome, *_rest = coord.run({"source": "github_cli", "checks": []}, findings)

    assert outcome.pushed is True and outcome.error is None
    assert "test_added_fail" not in (repo / "tests/test_existing.py").read_text(encoding="utf-8")
    assert (repo / "b.py").read_text(encoding="utf-8") == "B = 2\n"
    assert (repo / "c.py").read_text(encoding="utf-8") == "C = 2\n"
    assert len(coord.dropped_patches) == 1 and coord.dropped_patches[0].finding_ids == ("F1",)


def test_m2_base_lint_red_allows_good_and_fix_patches_and_drops_test_breaker_with_test_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_repo(
        tmp_path,
        {
            "a.py": "A = 1\n",
            "b.py": "B = BAD_LINT\n",
            "c.py": "C = 1\n",
            "tests/test_c.py": "def test_c():\n    pass\n",
        },
    )

    def fake_runner(args: Any, cwd: str, **_kw: Any) -> subprocess.CompletedProcess[str]:
        if "BAD_LINT" in (Path(cwd) / "b.py").read_text(encoding="utf-8"):
            return subprocess.CompletedProcess(list(args), 1, stdout="", stderr="E999 lint red in b.py")
        return subprocess.CompletedProcess(list(args), 0, stdout="", stderr="")

    def fake_measure(tree: str, **_kwargs: Any) -> TestMeasurement:
        if "BREAK_TEST" in (Path(tree) / "c.py").read_text(encoding="utf-8"):
            return TestMeasurement(
                0.0, 0, 1, 0, 1, None, "FAILED tests/test_c.py::test_c", mode="targeted", seconds=0.1
            )
        return TestMeasurement(1.0, 1, 0, 0, 0, None, "", mode="targeted", seconds=0.1)

    def fake_rerun(ids: tuple[str, ...], _env: Any, cwd: str) -> RerunResult:
        if "tests/test_c.py::test_c" in ids and "BREAK_TEST" in (Path(cwd) / "c.py").read_text(encoding="utf-8"):
            return RerunResult(False, ("tests/test_c.py::test_c",), True, "FAILED tests/test_c.py::test_c", 1, 0.1)
        return RerunResult(True, (), True, "", 0, 0.05)

    monkeypatch.setattr(consolidated_verification, "_runner", fake_runner)
    monkeypatch.setattr(local_tests, "changed_paths_since_merge_base", lambda _t, _r: frozenset())
    monkeypatch.setattr(local_tests, "run_measurement", fake_measure)
    monkeypatch.setattr(local_tests, "run_failing_ids", fake_rerun)

    findings = _findings_for([("F1", "a.py"), ("F2", "b.py"), ("F3", "c.py")])
    resolver = _commit_resolver(
        {"F1": ("a.py", "A = 2\n"), "F2": ("b.py", "B = 2\n"), "F3": ("c.py", "C = BREAK_TEST\n")}
    )
    coord, _ctx = _make_coordinator(
        repo,
        base_sha,
        resolver,
        verify_fn=lambda _t: _ConsolidatedTreeVerdict(False, False, "targeted tests", "FAILED tests/test_c.py::test_c"),
    )
    outcome, *_rest = coord.run({"source": "github_cli", "checks": []}, findings)

    assert outcome.pushed is True and outcome.error is None
    assert (repo / "a.py").read_text(encoding="utf-8") == "A = 2\n"
    assert (repo / "b.py").read_text(encoding="utf-8") == "B = 2\n"
    assert (repo / "c.py").read_text(encoding="utf-8") == "C = 1\n"
    assert len(coord.dropped_patches) == 1
    assert coord.dropped_patches[0].finding_ids == ("F3",)
    assert coord.dropped_patches[0].check == "targeted tests"
    assert "tests/test_c.py::test_c" in coord.dropped_patches[0].detail


def test_m3_single_reverse_pass_drops_two_hidden_culprits_and_lands_three_and_four(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_repo(
        tmp_path,
        {
            "p1.py": "P1 = 1\n",
            "p2.py": "P2 = 1\n",
            "p3.py": "P3 = 1\n",
            "p4.py": "P4 = 1\n",
            "tests/test_a.py": "def test_a():\n    pass\n",
            "tests/test_b.py": "def test_b():\n    pass\n",
        },
    )
    monkeypatch.setattr(
        consolidated_verification,
        "_runner",
        lambda args, **_kw: subprocess.CompletedProcess(list(args), 0, stdout="", stderr=""),
    )
    monkeypatch.setattr(local_tests, "changed_paths_since_merge_base", lambda _t, _r: frozenset())
    combined_calls = 0

    def fake_measure(tree: str, **kwargs: Any) -> TestMeasurement:
        nonlocal combined_calls
        _changed, named = kwargs["targeted"]
        if len(named) > 1:
            combined_calls += 1
        fails: list[str] = []
        if "p3.py" in named and "BAD_A" in (Path(tree) / "p1.py").read_text(encoding="utf-8"):
            fails.append("FAILED tests/test_a.py::test_a")
        if "p4.py" in named and "BAD_B" in (Path(tree) / "p2.py").read_text(encoding="utf-8"):
            fails.append("FAILED tests/test_b.py::test_b")
        if fails:
            return TestMeasurement(0.0, 0, len(fails), 0, 1, None, "\n".join(fails), mode="targeted", seconds=0.1)
        return TestMeasurement(1.0, 1, 0, 0, 0, None, "", mode="targeted", seconds=0.1)

    def fake_rerun(ids: tuple[str, ...], _env: Any, cwd: str) -> RerunResult:
        fails: list[str] = []
        if "tests/test_a.py::test_a" in ids and "BAD_A" in (Path(cwd) / "p1.py").read_text(encoding="utf-8"):
            fails.append("FAILED tests/test_a.py::test_a")
        if "tests/test_b.py::test_b" in ids and "BAD_B" in (Path(cwd) / "p2.py").read_text(encoding="utf-8"):
            fails.append("FAILED tests/test_b.py::test_b")
        if fails:
            return RerunResult(False, tuple(f.split(" ", 1)[1] for f in fails), True, "\n".join(fails), 1, 0.1)
        return RerunResult(True, (), True, "", 0, 0.05)

    monkeypatch.setattr(local_tests, "run_measurement", fake_measure)
    monkeypatch.setattr(local_tests, "run_failing_ids", fake_rerun)

    findings = _findings_for([("F1", "p1.py"), ("F2", "p2.py"), ("F3", "p3.py"), ("F4", "p4.py")])
    resolver = _commit_resolver(
        {
            "F1": ("p1.py", "P1 = BAD_A\n"),
            "F2": ("p2.py", "P2 = BAD_B\n"),
            "F3": ("p3.py", "P3 = 2\n"),
            "F4": ("p4.py", "P4 = 2\n"),
        }
    )
    coord, _ctx = _make_coordinator(
        repo,
        base_sha,
        resolver,
        verify_fn=lambda _t: _ConsolidatedTreeVerdict(
            False, False, "targeted tests", "FAILED tests/test_a.py::test_a\nFAILED tests/test_b.py::test_b"
        ),
    )
    outcome, *_rest = coord.run({"source": "github_cli", "checks": []}, findings)

    assert outcome.pushed is True and outcome.error is None
    assert (repo / "p1.py").read_text(encoding="utf-8") == "P1 = 1\n"
    assert (repo / "p2.py").read_text(encoding="utf-8") == "P2 = 1\n"
    assert (repo / "p3.py").read_text(encoding="utf-8") == "P3 = 2\n"
    assert (repo / "p4.py").read_text(encoding="utf-8") == "P4 = 2\n"
    assert {d.finding_ids for d in coord.dropped_patches} == {("F1",), ("F2",)}
    # why: base (1) + initial combined (1) + at most 4 reverse-pass subset checks = 6 combined calls.
    assert combined_calls <= 6


def test_verdict_improved_rejects_lint_to_test_and_test_to_lint_regressions() -> None:
    lint_only = _ConsolidatedTreeVerdict(False, True, "uv run task lint", "E501", test_mode="targeted")
    test_only = _ConsolidatedTreeVerdict(
        True, False, "targeted tests", "FAILED tests/t.py::test_a", test_mode="targeted"
    )
    both_fail = _ConsolidatedTreeVerdict(
        False, False, "targeted tests", "FAILED tests/t.py::test_a", test_mode="targeted"
    )
    assert _verdict_improved(lint_only, test_only) is False
    assert _verdict_improved(lint_only, both_fail) is False
    assert _verdict_improved(test_only, lint_only) is False
    assert _verdict_improved(test_only, both_fail) is False
    assert _verdict_improved(both_fail, lint_only) is True
    assert _verdict_improved(both_fail, test_only) is True


def test_combined_isolation_does_not_drop_innocent_patch_when_lint_turns_into_test_failure(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, {"a.py": "A = 1\n", "b.py": "B = 1\n", "c.py": "C = 1\n"})

    def check_tree(wt: str) -> _ConsolidatedTreeVerdict:
        a_changed = "A = 2" in (Path(wt) / "a.py").read_text(encoding="utf-8")
        b_fixed = "FIX_BASE" in (Path(wt) / "b.py").read_text(encoding="utf-8")
        if not b_fixed:
            return _ConsolidatedTreeVerdict(
                True, False, "targeted tests", "FAILED tests/test_base.py::test_red", test_mode="targeted"
            )
        if a_changed and b_fixed:
            return _ConsolidatedTreeVerdict(False, True, "uv run task lint", "E999 lint error", test_mode="targeted")
        return _ConsolidatedTreeVerdict(True, True, test_mode="targeted")

    findings = _findings_for([("F1", "a.py"), ("F2", "b.py"), ("F3", "c.py")])
    resolver = _commit_resolver(
        {"F1": ("a.py", "A = 2\n"), "F2": ("b.py", "B = FIX_BASE\n"), "F3": ("c.py", "C = 2\n")}
    )
    coord, _ctx = _make_coordinator(
        repo,
        base_sha,
        resolver,
        verify_fn=check_tree,
        single_verify_fn=lambda _k, wt: check_tree(wt),
        combined_verify_fn=lambda wt, _extra: check_tree(wt),
    )
    outcome, *_rest = coord.run({"source": "github_cli", "checks": []}, findings)

    assert outcome.pushed is True and outcome.error is None
    assert (repo / "a.py").read_text(encoding="utf-8") == "A = 1\n"
    assert (repo / "b.py").read_text(encoding="utf-8") == "B = FIX_BASE\n"
    assert (repo / "c.py").read_text(encoding="utf-8") == "C = 2\n"
    assert len(coord.dropped_patches) == 1 and coord.dropped_patches[0].finding_ids == ("F1",)


def test_known_complete_first_run_with_failures_outside_the_selection_still_lands_good_patches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pair_test = (
        "from pathlib import Path\n\ndef test_pair():\n"
        '    assert Path("data1.txt").read_text() == Path("data2.txt").read_text() == "ok\\n"\n'
    )
    mods_test = "import mod3\nimport mod4\n\ndef test_mods():\n    assert mod3.V + mod4.V >= 2\n"
    files = {**_BULK_FILES, "tests/test_bulk.py": pair_test, "tests/test_mods.py": mods_test}
    repo, base_sha = _init_real_repo(tmp_path, monkeypatch, files)
    patches = [(f"k{fid[1:]}", _patch_replacing(repo, *edit)) for fid, edit in _BULK_EDITS.items()]
    initial = _ConsolidatedTreeVerdict(
        True, False, "uv run task test", "FAILED tests/test_bulk.py::test_pair\n1 failed, 1 passed", test_mode="full"
    )
    verifier = _CombinedTreeVerifier("main", {f"k{fid[1:]}": [rel] for fid, (rel, _content) in _BULK_EDITS.items()})

    _sha, keys, drops, err, verdict = _try_patches_singly(_try_context(repo, base_sha, verifier, initial), patches)

    assert keys == ("k3", "k4") and err is None
    assert verdict is not None and verdict.tests_passed
    assert [drop.issue_key for drop in drops] == ["k1", "k2"]
    assert all("FAILED tests/test_bulk.py::test_pair" in drop.detail for drop in drops)
