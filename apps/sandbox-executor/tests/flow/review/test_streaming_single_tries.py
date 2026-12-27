from __future__ import annotations

import fcntl
import os
import stat
import subprocess
import sys
import time
import venv
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint.test_failure_classify import RerunResult
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review import (
    consolidated_verification,
    local_tests,
    streaming_dispatch,
    streaming_landing,
    targeted_local_tests,
)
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
from sandbox_executor.flow.review.streaming_landing import (
    _collect_test_ids,
    _existing_test_ids_in_tree,
    _resolve_extra_ids,
    _test_id_exists_in_tree,
)
from sandbox_executor.flow.review.streaming_singles import (
    _single_patch_verifier,
    _SingleTryContext,
    _try_patches_singly,
)
from sandbox_executor.git import run_git
from sandbox_executor.review_report import FindingDisposition, FindingRow
from sandbox_executor.review_target import ReviewTarget

from tests.flow.review.test_streaming_buildup_and_collection import _init_real_repo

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


def _ensure_local_pytest_venv(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    vdir = root / ".venv"
    if not vdir.exists():
        venv.create(vdir, symlinks=True, with_pip=False)
        sp = vdir / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
        (sp / "local_pytest.pth").write_text(f"{Path(pytest.__file__).resolve().parent.parent}\n", encoding="utf-8")
        py_exe = vdir / "bin" / "python"
        pt_exe = vdir / "bin" / "pytest"
        pt_exe.write_text(f"#!{py_exe}\nimport sys, pytest\nsys.exit(pytest.main())\n", encoding="utf-8")
        pt_exe.chmod(pt_exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(vdir))
    return vdir


def _run_real_pytest(cwd: str, targets: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
    root = os.path.realpath(cwd)
    env = dict(os.environ)
    env.pop("PYTEST_ADDOPTS", None)
    cmd = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", f"--rootdir={root}", "-rfE", *targets]
    return subprocess.run(cmd, cwd=root, env=env, capture_output=True, text=True, check=False, timeout=60.0)


def _wire_real_pytest(
    monkeypatch: pytest.MonkeyPatch,
    targets_for_named: Callable[[list[str]], tuple[str, ...]],
    repo_root: Path | None = None,
) -> None:
    if repo_root is not None:
        _ensure_local_pytest_venv(repo_root, monkeypatch)
    monkeypatch.setattr(
        consolidated_verification,
        "_runner",
        lambda args, **_kw: subprocess.CompletedProcess(list(args), 0, stdout="", stderr=""),
    )
    monkeypatch.setattr(local_tests, "changed_paths_since_merge_base", lambda _tree, _ref: frozenset())

    def measure_real(tree: str, **kwargs: Any) -> TestMeasurement:
        _changed, named = kwargs["targeted"]
        targets = targets_for_named(list(named))
        if not targets:
            return TestMeasurement(1.0, 0, 0, 0, 0, None, "", mode="targeted", seconds=0.05)
        res = _run_real_pytest(tree, targets)
        output = f"{res.stdout}\n{res.stderr}".strip()
        rate = 1.0 if res.returncode == 0 else 0.0
        return TestMeasurement(
            rate,
            1 if res.returncode == 0 else 0,
            0 if res.returncode == 0 else 1,
            0,
            res.returncode,
            None,
            output,
            mode="targeted",
            seconds=0.1,
        )

    def rerun_real(ids: tuple[str, ...], _env: Any, cwd: str) -> RerunResult:
        res = _run_real_pytest(cwd, ids)
        output = f"{res.stdout}\n{res.stderr}".strip()
        return RerunResult(res.returncode == 0, ids if res.returncode != 0 else (), True, output, res.returncode, 0.1)

    monkeypatch.setattr(local_tests, "run_measurement", measure_real)
    monkeypatch.setattr(local_tests, "run_failing_ids", rerun_real)


def _run_real_pytest_streaming(
    repo: Path,
    base_sha: str,
    edits: Mapping[str, tuple[str, str]],
    finding_specs: list[tuple[str, str]],
    combined_targets: tuple[str, ...],
) -> tuple[ResolverOutcome, _StreamingCoordinator]:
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
            row.id, row.severity, row.path, row.line, row.summary, disposition="applied", commit_sha=sha
        )
        return ResolverOutcome(dispositions=(disp,), head_sha=sha)

    def verify_initial(tree: str) -> _ConsolidatedTreeVerdict:
        res = _run_real_pytest(tree, combined_targets)
        output = f"{res.stdout}\n{res.stderr}".strip()
        return _ConsolidatedTreeVerdict(
            True, res.returncode == 0, "" if res.returncode == 0 else "targeted tests", output
        )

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
    ctx = FlowContext(
        repo_dir=str(repo), target_worktree=str(repo), execution_branch="feature/singles", targeted_review_tests=True
    )
    target = ReviewTarget(raw="feature/singles", head_branch="feature/singles", head_sha=base_sha, base_branch="main")
    cfg = _StreamingConfig(
        context=ctx,
        target=target,
        iteration=1,
        ci_inputs=ci_inputs,
        run_resolver_fn=resolve,
        push_fn=lambda *_a: (True, None),
        verify_fn=verify_initial,
        review_target="feature/singles",
    )
    coord = _StreamingCoordinator(cfg)
    findings = [FindingRow(fid, "important", rel, 1, (), f"fix {fid}", f"update {rel}") for fid, rel in finding_specs]
    outcome, *_rest = coord.run({"source": "github_cli", "checks": []}, findings)
    return outcome, coord


def test_collect_only_inherited_test_method_drops_breaker_and_lands_selector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_repo(
        tmp_path,
        {
            "app.py": "VAL = 1\n",
            "helper.py": "H = 1\n",
            "tests/test_inherited.py": (
                "import app\n\n"
                "class BaseSuite:\n"
                "    def test_inherited(self):\n"
                "        assert app.VAL == 1\n\n"
                "class TestChild(BaseSuite):\n"
                "    pass\n"
            ),
        },
    )
    _wire_real_pytest(monkeypatch, lambda named: ("tests/test_inherited.py",) if "helper.py" in named else (), repo)
    outcome, coord = _run_real_pytest_streaming(
        repo,
        base_sha,
        {"F1": ("app.py", "VAL = 0\n"), "F2": ("helper.py", "H = 2\n")},
        [("F1", "app.py"), ("F2", "helper.py")],
        ("tests/test_inherited.py",),
    )

    assert outcome.pushed is True and outcome.error is None
    assert (repo / "app.py").read_text(encoding="utf-8") == "VAL = 1\n"
    assert (repo / "helper.py").read_text(encoding="utf-8") == "H = 2\n"
    assert len(coord.dropped_patches) == 1 and coord.dropped_patches[0].finding_ids == ("F1",)


def test_collect_only_added_failing_param_case_drops_only_patch_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_repo(
        tmp_path,
        {
            "b.py": "B = 1\n",
            "c.py": "C = 1\n",
            "tests/test_params.py": (
                "import pytest\n\n@pytest.mark.parametrize('x', [1, 2])\ndef test_positive(x):\n    assert x > 0\n"
            ),
        },
    )
    _wire_real_pytest(monkeypatch, lambda _named: ("tests/test_params.py",), repo)
    outcome, coord = _run_real_pytest_streaming(
        repo,
        base_sha,
        {
            "F1": (
                "tests/test_params.py",
                "import pytest\n\n@pytest.mark.parametrize('x', [1, 2, -1])\ndef test_positive(x):\n    assert x > 0\n",
            ),
            "F2": ("b.py", "B = 2\n"),
            "F3": ("c.py", "C = 2\n"),
        },
        [("F1", "tests/test_params.py"), ("F2", "b.py"), ("F3", "c.py")],
        ("tests/test_params.py",),
    )

    assert outcome.pushed is True and outcome.error is None
    assert "-1" not in (repo / "tests/test_params.py").read_text(encoding="utf-8")
    assert (repo / "b.py").read_text(encoding="utf-8") == "B = 2\n"
    assert (repo / "c.py").read_text(encoding="utf-8") == "C = 2\n"
    assert len(coord.dropped_patches) == 1 and coord.dropped_patches[0].finding_ids == ("F1",)


def test_collect_only_renamed_test_drops_only_patch_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, base_sha = _init_repo(
        tmp_path,
        {"b.py": "B = 1\n", "tests/test_rename.py": "def test_old_name():\n    assert True\n"},
    )
    _wire_real_pytest(monkeypatch, lambda _named: ("tests/test_rename.py",), repo)
    outcome, coord = _run_real_pytest_streaming(
        repo,
        base_sha,
        {
            "F1": ("tests/test_rename.py", "def test_new_name():\n    assert False\n"),
            "F2": ("b.py", "B = 2\n"),
        },
        [("F1", "tests/test_rename.py"), ("F2", "b.py")],
        ("tests/test_rename.py",),
    )

    assert outcome.pushed is True and outcome.error is None
    text = (repo / "tests/test_rename.py").read_text(encoding="utf-8")
    assert "test_old_name" in text and "test_new_name" not in text
    assert (repo / "b.py").read_text(encoding="utf-8") == "B = 2\n"
    assert len(coord.dropped_patches) == 1 and coord.dropped_patches[0].finding_ids == ("F1",)


def test_collect_only_nested_class_test_drops_breaker_and_lands_selector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_repo(
        tmp_path,
        {
            "app.py": "VAL = 1\n",
            "helper.py": "H = 1\n",
            "tests/test_nested.py": (
                "import app\n\n"
                "class TestOuter:\n"
                "    class TestInner:\n"
                "        def test_nested(self):\n"
                "            assert app.VAL == 1\n"
            ),
        },
    )
    _wire_real_pytest(monkeypatch, lambda named: ("tests/test_nested.py",) if "helper.py" in named else (), repo)
    outcome, coord = _run_real_pytest_streaming(
        repo,
        base_sha,
        {"F1": ("app.py", "VAL = 0\n"), "F2": ("helper.py", "H = 2\n")},
        [("F1", "app.py"), ("F2", "helper.py")],
        ("tests/test_nested.py",),
    )

    assert outcome.pushed is True and outcome.error is None
    assert (repo / "app.py").read_text(encoding="utf-8") == "VAL = 1\n"
    assert (repo / "helper.py").read_text(encoding="utf-8") == "H = 2\n"
    assert len(coord.dropped_patches) == 1 and coord.dropped_patches[0].finding_ids == ("F1",)


def test_collect_only_fixture_parametrised_test_drops_only_patch_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_repo(
        tmp_path,
        {
            "b.py": "B = 1\n",
            "tests/test_fixture_param.py": (
                "import pytest\n\n"
                "@pytest.fixture(params=[1, 2])\n"
                "def item(request):\n"
                "    return request.param\n\n"
                "def test_item_positive(item):\n"
                "    assert item > 0\n"
            ),
        },
    )
    _wire_real_pytest(monkeypatch, lambda _named: ("tests/test_fixture_param.py",), repo)
    outcome, coord = _run_real_pytest_streaming(
        repo,
        base_sha,
        {
            "F1": (
                "tests/test_fixture_param.py",
                "import pytest\n\n"
                "@pytest.fixture(params=[1, 2, -1])\n"
                "def item(request):\n"
                "    return request.param\n\n"
                "def test_item_positive(item):\n"
                "    assert item > 0\n",
            ),
            "F2": ("b.py", "B = 2\n"),
        },
        [("F1", "tests/test_fixture_param.py"), ("F2", "b.py")],
        ("tests/test_fixture_param.py",),
    )

    assert outcome.pushed is True and outcome.error is None
    assert "-1" not in (repo / "tests/test_fixture_param.py").read_text(encoding="utf-8")
    assert (repo / "b.py").read_text(encoding="utf-8") == "B = 2\n"
    assert len(coord.dropped_patches) == 1 and coord.dropped_patches[0].finding_ids == ("F1",)


def test_collect_only_broken_import_fails_patch_and_lands_good_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_repo(
        tmp_path,
        {"b.py": "B = 1\n", "tests/test_imp.py": "def test_ok():\n    assert True\n"},
    )
    broken_tree = tmp_path / "broken_import"
    (broken_tree / "tests").mkdir(parents=True)
    (broken_tree / "tests/test_imp.py").write_text(
        "import nonexistent_module_xyz_12345\n\ndef test_ok():\n    assert True\n", encoding="utf-8"
    )
    _ensure_local_pytest_venv(broken_tree, monkeypatch)
    assert _test_id_exists_in_tree(str(broken_tree), "tests/test_imp.py::test_ok") is True

    _wire_real_pytest(monkeypatch, lambda _named: ("tests/test_imp.py",), repo)
    outcome, coord = _run_real_pytest_streaming(
        repo,
        base_sha,
        {
            "F1": (
                "tests/test_imp.py",
                "import nonexistent_module_xyz_12345\n\ndef test_ok():\n    assert True\n",
            ),
            "F2": ("b.py", "B = 2\n"),
        },
        [("F1", "tests/test_imp.py"), ("F2", "b.py")],
        ("tests/test_imp.py",),
    )

    assert outcome.pushed is True and outcome.error is None
    assert "nonexistent_module_xyz_12345" not in (repo / "tests/test_imp.py").read_text(encoding="utf-8")
    assert (repo / "b.py").read_text(encoding="utf-8") == "B = 2\n"
    assert len(coord.dropped_patches) == 1 and coord.dropped_patches[0].finding_ids == ("F1",)


def test_guard_production_path_drops_uncommitted_edit_when_allow_legacy_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_repo(tmp_path, {"a.py": "A = 1\n"})
    finding = FindingRow("FIND-A", "important", "a.py", 1, (), "fix a", "update a")

    def fake_resolver_pass(worker_ctx: FlowContext, target: ReviewTarget, *_args: Any) -> ResolverOutcome:
        (Path(worker_ctx.target_worktree) / "a.py").write_text("A = 2\n", encoding="utf-8")
        disp = FindingDisposition(
            finding.id, finding.severity, finding.path, finding.line, finding.summary, disposition="applied"
        )
        return ResolverOutcome(dispositions=(disp,), head_sha=target.head_sha, pushed=False)

    monkeypatch.setattr(streaming_dispatch, "_run_resolver_pass", fake_resolver_pass)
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
    ctx = FlowContext(repo_dir=str(repo), target_worktree=str(repo), execution_branch="feature/singles")
    target = ReviewTarget(raw="feature/singles", head_branch="feature/singles", head_sha=base_sha, base_branch="main")
    cfg = _StreamingConfig(
        context=ctx,
        target=target,
        iteration=1,
        ci_inputs=ci_inputs,
        run_resolver_fn=None,
        push_fn=lambda *_a: (True, None),
        verify_fn=lambda _tree: _ConsolidatedTreeVerdict(True, True),
        review_target="feature/singles",
    )
    coord = _StreamingCoordinator(cfg)
    outcome, *_rest = coord.run({"source": "github_cli", "checks": []}, [finding])

    assert outcome.pushed is False
    assert (repo / "a.py").read_text(encoding="utf-8") == "A = 1\n"
    assert len(coord.dropped_patches) == 1
    assert coord.dropped_patches[0].reason == "empty"
    assert coord.dropped_patches[0].finding_ids == ("FIND-A",)


def test_guard_conflict_inside_single_tries_is_recorded(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path, {"a.py": "A = 1\n", "b.py": "B = 1\n"})
    patches = [
        ("issue-1", _patch_for("a.py", "A = 1", "A = 2")),
        ("issue-2", _patch_for("a.py", "A = 1", "A = 3")),
        ("issue-3", _patch_for("b.py", "B = 1", "B = 2")),
    ]
    ctx = _SingleTryContext(
        worktree=str(repo),
        expected=base_sha,
        finding_ids_by_key={"issue-1": ("FIND-1",), "issue-2": ("FIND-2",), "issue-3": ("FIND-3",)},
        single_verify=lambda _k, _wt: _ConsolidatedTreeVerdict(True, True),
        message_for=lambda keys: f"accepted: {', '.join(keys)}",
        combined_verify=None,
    )
    new_sha, applied, drops, error, _verdict = _try_patches_singly(ctx, patches)

    assert error is None and new_sha != base_sha
    assert applied == ("issue-1", "issue-3")
    assert (repo / "a.py").read_text(encoding="utf-8") == "A = 2\n"
    assert (repo / "b.py").read_text(encoding="utf-8") == "B = 2\n"
    assert len(drops) == 1
    assert drops[0].issue_key == "issue-2"
    assert drops[0].reason == "conflict"
    assert drops[0].finding_ids == ("FIND-2",)
    assert drops[0].paths == ("a.py",)


def test_guard_syntax_error_not_counted_as_test_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, base_sha = _init_repo(
        tmp_path,
        {"b.py": "B = 1\n", "tests/test_syn.py": "def test_ok():\n    assert True\n"},
    )
    broken_tree = tmp_path / "syntax_broken"
    (broken_tree / "tests").mkdir(parents=True)
    (broken_tree / "tests/test_syn.py").write_text("def test_ok(:\n    assert True\n", encoding="utf-8")
    _ensure_local_pytest_venv(broken_tree, monkeypatch)
    assert _test_id_exists_in_tree(str(broken_tree), "tests/test_syn.py::test_ok") is True
    assert _existing_test_ids_in_tree(str(broken_tree), ("tests/test_syn.py::test_ok",)) == (
        "tests/test_syn.py::test_ok",
    )

    _wire_real_pytest(monkeypatch, lambda _named: ("tests/test_syn.py",), repo)
    outcome, coord = _run_real_pytest_streaming(
        repo,
        base_sha,
        {"F1": ("tests/test_syn.py", "def test_ok(:\n    assert True\n"), "F2": ("b.py", "B = 2\n")},
        [("F1", "tests/test_syn.py"), ("F2", "b.py")],
        ("tests/test_syn.py",),
    )

    assert outcome.pushed is True and outcome.error is None
    assert "def test_ok():" in (repo / "tests/test_syn.py").read_text(encoding="utf-8")
    assert (repo / "b.py").read_text(encoding="utf-8") == "B = 2\n"
    assert len(coord.dropped_patches) == 1 and coord.dropped_patches[0].finding_ids == ("F1",)


def test_unattributed_conftest_collection_error_with_file_error_keeps_all_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = tmp_path / "mixed_errors"
    (tree / "tests" / "sub").mkdir(parents=True)
    _ensure_local_pytest_venv(tree, monkeypatch)
    (tree / "tests" / "test_broken.py").write_text("def test_bad(:\n    assert True\n", encoding="utf-8")
    (tree / "tests" / "sub" / "conftest.py").write_text("import nonexistent_conftest_pkg_xyz\n", encoding="utf-8")
    (tree / "tests" / "sub" / "test_good.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    ids = ("tests/test_broken.py::test_bad", "tests/sub/test_good.py::test_ok")
    assert _existing_test_ids_in_tree(str(tree), ids) == tuple(sorted(ids))


def test_collect_only_symlinked_worktree_resolves_node_ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_tree = tmp_path / "real_tree"
    (real_tree / "tests").mkdir(parents=True)
    _ensure_local_pytest_venv(real_tree, monkeypatch)
    (real_tree / "tests" / "test_hidden.py").write_text("def test_hidden():\n    assert True\n", encoding="utf-8")
    (real_tree / "tests" / "test_broken.py").write_text("import nonexistent_symlink_pkg_xyz\n", encoding="utf-8")
    link_tree = tmp_path / "link_tree"
    link_tree.symlink_to(real_tree)

    assert _test_id_exists_in_tree(str(link_tree), "tests/test_hidden.py::test_hidden") is True
    assert _test_id_exists_in_tree(str(link_tree), "tests/test_hidden.py::test_absent") is False
    assert _test_id_exists_in_tree(str(link_tree), "tests/test_broken.py::test_any") is True


def test_extra_id_whose_file_has_only_deselected_tests_counts_as_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _base_sha = _init_real_repo(
        tmp_path,
        monkeypatch,
        {
            "tests/test_slow.py": "import pytest\n\n@pytest.mark.stress\ndef test_slow():\n    assert False\n",
            "tests/test_unit.py": "def test_unit():\n    assert True\n",
        },
    )
    resolved, collection = _resolve_extra_ids(str(repo), ("tests/test_slow.py", "tests/test_unit.py"))
    assert resolved == ("tests/test_unit.py::test_unit",)
    assert not collection.unreadable_files and not collection.unattributed_unreadable


def test_timed_out_collection_leaves_no_pytest_child_running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock_file, started = tmp_path / "child.lock", tmp_path / "child.started"
    repo, _base_sha = _init_real_repo(
        tmp_path,
        monkeypatch,
        {
            "tests/conftest.py": (
                "import fcntl\nimport time\nfrom pathlib import Path\n\n"
                f'HELD = open({str(lock_file)!r}, "w")\n'
                "fcntl.flock(HELD, fcntl.LOCK_EX)\n"
                f'Path({str(started)!r}).write_text("started")\n'
                "time.sleep(120)\n"
            ),
            "tests/test_hang.py": "def test_hang():\n    assert True\n",
        },
    )
    for cap_seconds in (4.0, 20.0, 50.0):
        monkeypatch.setattr(streaming_landing, "_COLLECT_TIMEOUT_CAP_SECONDS", cap_seconds)
        collection = _collect_test_ids(str(repo), ("tests/test_hang.py",))
        assert collection.unattributed_unreadable is True
        if started.exists():
            break

    assert started.exists()
    deadline = time.monotonic() + 10.0
    with lock_file.open("w") as probe:
        # why: the kernel frees the lock when its holder dies, so taking it proves that the pytest child is gone.
        while True:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                assert time.monotonic() < deadline, "the pytest child outlived the timed-out collection"
                time.sleep(0.1)
