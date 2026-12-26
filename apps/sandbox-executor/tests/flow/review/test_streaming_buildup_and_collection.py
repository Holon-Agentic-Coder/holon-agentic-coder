from __future__ import annotations

import os
import stat
import subprocess
import sys
import venv
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review import consolidated_verification, local_tests, streaming_landing
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs
from sandbox_executor.flow.review.consolidated_verification import _ConsolidatedTreeVerdict
from sandbox_executor.flow.review.git_identity import _review_git_env
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.flow.review.streaming_buildup import _failure_drop_detail
from sandbox_executor.flow.review.streaming_consolidation import _consolidated_tree_verifier
from sandbox_executor.flow.review.streaming_dispatch import _StreamingConfig, _StreamingCoordinator
from sandbox_executor.flow.review.streaming_landing import (
    _ALREADY_FAILING_REASON,
    _collect_test_ids,
    _CollectionResult,
    _existing_test_ids_in_tree,
    _measure_lint_and_targeted,
    _resolve_extra_ids,
)
from sandbox_executor.flow.review.streaming_singles import (
    _BaseBaseline,
    _single_try_passes,
    _SingleTryContext,
    _verify_and_isolate_combined,
)
from sandbox_executor.git import run_git
from sandbox_executor.review_report import FindingDisposition, FindingRow
from sandbox_executor.review_target import ReviewTarget

_OUTER_ENV_VARS = ("VIRTUAL_ENV", "UV_PROJECT", "PYTHONPATH", "PYTEST_ADDOPTS")


def _provision_repo_venv(repo: Path) -> Path:
    vdir = repo / ".venv"
    venv.create(vdir, symlinks=True, with_pip=False)
    sp = vdir / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    (sp / "local_pytest.pth").write_text(f"{Path(pytest.__file__).resolve().parent.parent}\n", encoding="utf-8")
    py_exe = vdir / "bin" / "python"
    pt_exe = vdir / "bin" / "pytest"
    pt_exe.write_text(f"#!{py_exe}\nimport sys, pytest\nsys.exit(pytest.main())\n", encoding="utf-8")
    pt_exe.chmod(pt_exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return vdir


def _scrub_outer_env(monkeypatch: pytest.MonkeyPatch, repo_venv: Path | None) -> None:
    for name in _OUTER_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("UV_FROZEN", raising=False)
    monkeypatch.setenv("UV_OFFLINE", "1")
    if repo_venv is None:
        monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)
    else:
        monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(repo_venv))


def _init_real_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: Mapping[str, str],
    *,
    addopts: str = "",
    with_venv: bool = True,
) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    env = _review_git_env(os.environ)
    pyproject = (
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n'
        "[tool.pytest.ini_options]\n"
        'pythonpath = ["."]\n'
        'markers = ["stress: slow stress tests", "integration_test: integration tests"]\n'
    )
    if addopts:
        pyproject += f'addopts = "{addopts}"\n'
    all_files = {"pyproject.toml": pyproject, ".gitignore": ".venv/\n.pytest_cache/\n", **files}
    run_git(["init", "-b", "main"], cwd=str(repo))
    for rel, content in all_files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    run_git(["add", "-A"], cwd=str(repo))
    run_git(["commit", "-m", "base"], cwd=str(repo), env=env)
    run_git(["checkout", "-b", "feature/stream"], cwd=str(repo))
    base_sha = run_git(["rev-parse", "HEAD"], cwd=str(repo)).stdout.strip()
    vdir = _provision_repo_venv(repo) if with_venv else None
    _scrub_outer_env(monkeypatch, vdir)
    monkeypatch.setattr(local_tests, "run_measurement", local_tests._measure_with_short_summary)
    monkeypatch.setattr(consolidated_verification, "_failed_lint", lambda _wt: None)
    monkeypatch.setattr(streaming_landing, "_failed_lint", lambda _wt: None)
    return repo, base_sha


def _run_e2e_streaming(
    repo: Path,
    base_sha: str,
    edits: Mapping[str, tuple[str, str]],
    finding_specs: list[tuple[str, str]],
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

    ci_inputs = CiInspectionInputs(
        repo_dir=str(repo),
        review_target="feature/stream",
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
        repo_dir=str(repo),
        target_worktree=str(repo),
        execution_branch="feature/stream",
        intent_data={"target_branch": "main"},
        targeted_review_tests=True,
    )
    findings = [FindingRow(fid, "important", rel, 1, (), f"fix {fid}", f"update {rel}") for fid, rel in finding_specs]
    target = ReviewTarget(raw="feature/stream", head_branch="feature/stream", head_sha=base_sha, base_branch="main")
    cfg = _StreamingConfig(
        context=ctx,
        target=target,
        iteration=1,
        ci_inputs=ci_inputs,
        run_resolver_fn=resolve,
        push_fn=lambda *_a: (True, None),
        verify_fn=_consolidated_tree_verifier(ctx, findings),
        review_target="feature/stream",
    )
    coord = _StreamingCoordinator(cfg)
    outcome, *_rest = coord.run({"source": "github_cli", "checks": []}, findings)
    return outcome, coord


def test_e2e_holon_interpreter_without_pytest_drops_only_failing_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_real_repo(
        tmp_path,
        monkeypatch,
        {
            "good.py": "VAL = 1\n",
            "tests/test_existing.py": "import good\n\ndef test_base():\n    assert good.VAL >= 1\n",
        },
    )
    no_pytest_venv = tmp_path / "no_pytest_venv"
    venv.create(no_pytest_venv, symlinks=True, with_pip=False)
    monkeypatch.setattr(sys, "executable", str(no_pytest_venv / "bin" / "python"))

    outcome, coord = _run_e2e_streaming(
        repo,
        base_sha,
        {
            "F1": (
                "tests/test_existing.py",
                "import good\n\ndef test_base():\n    assert good.VAL >= 1\n\n"
                "def test_added_fail():\n    assert False\n",
            ),
            "F2": ("good.py", "VAL = 2\n"),
        },
        [("F1", "tests/test_existing.py"), ("F2", "good.py")],
    )

    assert outcome.pushed is True and outcome.error is None
    assert "test_added_fail" not in (repo / "tests/test_existing.py").read_text(encoding="utf-8")
    assert (repo / "good.py").read_text(encoding="utf-8") == "VAL = 2\n"
    assert len(coord.dropped_patches) == 1 and coord.dropped_patches[0].finding_ids == ("F1",)


@pytest.mark.parametrize("addopts", ["-q", "-v"])
def test_e2e_target_pytest_addopts_verbosity_does_not_push_breaking_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, addopts: str
) -> None:
    repo, base_sha = _init_real_repo(
        tmp_path,
        monkeypatch,
        {
            "app.py": "VAL = 1\n",
            "helper.py": "H = 1\n",
            "tests/test_app.py": (
                "import app\nimport helper\n\ndef test_ok():\n    assert app.VAL == 1 and helper.H >= 1\n"
            ),
        },
        addopts=addopts,
    )
    outcome, coord = _run_e2e_streaming(
        repo,
        base_sha,
        {"F1": ("app.py", "VAL = 0\n"), "F2": ("helper.py", "H = 2\n")},
        [("F1", "app.py"), ("F2", "helper.py")],
    )

    assert outcome.pushed is True and outcome.error is None
    assert (repo / "app.py").read_text(encoding="utf-8") == "VAL = 1\n"
    assert (repo / "helper.py").read_text(encoding="utf-8") == "H = 2\n"
    assert len(coord.dropped_patches) == 1 and coord.dropped_patches[0].finding_ids == ("F1",)


def test_collect_exit_zero_with_no_id_for_requested_file_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _base_sha = _init_real_repo(
        tmp_path,
        monkeypatch,
        {"tests/test_empty_out.py": "def test_one():\n    assert True\n"},
    )
    monkeypatch.setattr(
        streaming_landing.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout="\n1 test collected in 0.01s\n", stderr=""),
    )
    col = _collect_test_ids(str(repo), ("tests/test_empty_out.py",))
    assert "tests/test_empty_out.py" in col.unreadable_files
    assert _existing_test_ids_in_tree(str(repo), ("tests/test_empty_out.py::test_one",)) == (
        "tests/test_empty_out.py::test_one",
    )


def test_e2e_param_value_with_space_dash_space_is_expanded_and_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_real_repo(
        tmp_path,
        monkeypatch,
        {
            "state.txt": "ok\n",
            "selector.py": "S = 1\n",
            "tests/test_dash.py": (
                "from pathlib import Path\nimport pytest\nimport selector\n\n"
                '@pytest.mark.parametrize("v", ["a - b", "ok"])\n'
                "def test_param(v):\n"
                "    assert selector.S >= 1\n"
                '    assert Path("state.txt").read_text().strip() == "ok" or v == "ok"\n'
            ),
        },
    )
    resolved_readable, _col = _resolve_extra_ids(str(repo), ("tests/test_dash.py::test_param[a",))
    assert resolved_readable == ("tests/test_dash.py::test_param[a - b]",)

    orig_collect = streaming_landing._collect_test_ids
    monkeypatch.setattr(
        streaming_landing,
        "_collect_test_ids",
        lambda *_a, **_k: _CollectionResult(unattributed_unreadable=True),
    )
    resolved_unreadable, _col2 = _resolve_extra_ids(str(repo), ("tests/test_dash.py::test_param[a",))
    assert resolved_unreadable == ("tests/test_dash.py::test_param",)
    monkeypatch.setattr(streaming_landing, "_collect_test_ids", orig_collect)

    outcome, coord = _run_e2e_streaming(
        repo,
        base_sha,
        {"F1": ("state.txt", "bad\n"), "F2": ("selector.py", "S = 2\n")},
        [("F1", "state.txt"), ("F2", "selector.py")],
    )

    assert outcome.pushed is True and outcome.error is None
    assert (repo / "state.txt").read_text(encoding="utf-8") == "ok\n"
    assert (repo / "selector.py").read_text(encoding="utf-8") == "S = 2\n"
    assert len(coord.dropped_patches) == 1 and coord.dropped_patches[0].finding_ids == ("F1",)


def test_unreadable_listing_with_one_absent_id_retries_remaining_and_lands_good_patches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_real_repo(
        tmp_path,
        monkeypatch,
        {
            "good.py": "G = 1\n",
            "tests/test_retry.py": "import good\n\ndef test_keep():\n    assert good.G >= 1\n",
        },
    )
    monkeypatch.setattr(
        streaming_landing,
        "_collect_test_ids",
        lambda *_a, **_k: _CollectionResult(unattributed_unreadable=True),
    )

    verdict_retry = _measure_lint_and_targeted(
        lambda _wt: TestMeasurement(1.0, 1, 0, 0, 0, None, "", mode="targeted", seconds=0.05),
        str(repo),
        extra_ids=("tests/test_retry.py::test_absent", "tests/test_retry.py::test_keep"),
    )
    assert verdict_retry.tests_passed is True

    monkeypatch.setenv("PYTEST_ADDOPTS", "-k never_matches_anything_xyz")
    verdict_no_tests = _measure_lint_and_targeted(
        lambda _wt: TestMeasurement(1.0, 1, 0, 0, 0, None, "", mode="targeted", seconds=0.05),
        str(repo),
        extra_ids=("tests/test_retry.py::test_keep",),
    )
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    assert verdict_no_tests.tests_passed is False

    outcome, coord = _run_e2e_streaming(
        repo,
        base_sha,
        {
            "F1": (
                "tests/test_retry.py",
                "import good\n\ndef test_keep():\n    assert good.G >= 1\n\ndef test_added_bad():\n    assert False\n",
            ),
            "F2": ("good.py", "G = 2\n"),
        },
        [("F1", "tests/test_retry.py"), ("F2", "good.py")],
    )
    assert outcome.pushed is True and outcome.error is None
    assert (repo / "good.py").read_text(encoding="utf-8") == "G = 2\n"
    assert len(coord.dropped_patches) == 1 and coord.dropped_patches[0].finding_ids == ("F1",)


def test_worktree_without_venv_treats_missing_pytest_as_unreadable_never_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _base_sha = _init_real_repo(
        tmp_path,
        monkeypatch,
        {"tests/test_no_venv.py": "def test_ok():\n    assert True\n"},
        with_venv=False,
    )
    col = _collect_test_ids(str(repo), ("tests/test_no_venv.py",))
    assert col.unattributed_unreadable is True
    assert _existing_test_ids_in_tree(str(repo), ("tests/test_no_venv.py::test_ok",)) == (
        "tests/test_no_venv.py::test_ok",
    )


def test_collection_error_in_requested_file_fails_verification_of_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _base_sha = _init_real_repo(
        tmp_path,
        monkeypatch,
        {"tests/test_broken.py": "def test_bad(:\n    assert True\n"},
    )

    verdict = _measure_lint_and_targeted(
        lambda _wt: TestMeasurement(1.0, 1, 0, 0, 0, None, "", mode="targeted", seconds=0.05),
        str(repo),
        extra_ids=("tests/test_broken.py::test_bad",),
    )
    assert verdict.tests_passed is False
    assert "error during collection" in verdict.output_tail
    assert "tests/test_broken.py" in verdict.output_tail


def test_e2e_buildup_four_patches_40_param_failures_lands_three_and_four_skips_stress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stress_marker = tmp_path / "stress_ran.flag"
    repo, base_sha = _init_real_repo(
        tmp_path,
        monkeypatch,
        {
            "data1.txt": "ok\n",
            "data2.txt": "ok\n",
            "mod3.py": "V = 1\n",
            "mod4.py": "V = 1\n",
            "tests/test_bulk.py": (
                "from pathlib import Path\nimport pytest\nimport mod3\nimport mod4\n\n"
                '@pytest.mark.parametrize("i", range(20))\n'
                "def test_part1(i):\n"
                '    msg = f"part1 failure detail {i} " + ("A" * 160)\n'
                '    assert Path("data1.txt").read_text().strip() == "ok", msg\n\n'
                '@pytest.mark.parametrize("i", range(20))\n'
                "def test_part2(i):\n"
                '    msg = f"part2 failure detail {i} " + ("B" * 160)\n'
                '    assert Path("data2.txt").read_text().strip() == "ok", msg\n\n'
                "def test_mods():\n"
                "    assert mod3.V >= 1 and mod4.V >= 1\n\n"
                "@pytest.mark.stress\n"
                "def test_stress_must_not_run():\n"
                f'    Path({str(stress_marker)!r}).write_text("ran")\n'
                '    raise AssertionError("stress must never run")\n'
            ),
        },
    )
    outcome, coord = _run_e2e_streaming(
        repo,
        base_sha,
        {
            "F1": ("data1.txt", "bad\n"),
            "F2": ("data2.txt", "bad\n"),
            "F3": ("mod3.py", "V = 2\n"),
            "F4": ("mod4.py", "V = 2\n"),
        },
        [("F1", "data1.txt"), ("F2", "data2.txt"), ("F3", "mod3.py"), ("F4", "mod4.py")],
    )

    assert outcome.pushed is True and outcome.error is None
    assert not stress_marker.exists()
    assert (repo / "data1.txt").read_text(encoding="utf-8") == "ok\n"
    assert (repo / "data2.txt").read_text(encoding="utf-8") == "ok\n"
    assert (repo / "mod3.py").read_text(encoding="utf-8") == "V = 2\n"
    assert (repo / "mod4.py").read_text(encoding="utf-8") == "V = 2\n"
    dropped_fids = {fid for drop in coord.dropped_patches for fid in drop.finding_ids}
    assert dropped_fids == {"F1", "F2"}
    assert all(drop.reason == "failed_verification" and drop.detail for drop in coord.dropped_patches)


def test_e2e_buildup_base_red_long_output_drops_breaker_and_lands_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_real_repo(
        tmp_path,
        monkeypatch,
        {
            "red.py": "OK = False\n",
            "other.py": "OK = True\n",
            "tests/test_base_red.py": (
                "import red\nimport other\n\n"
                "def test_red_at_base():\n"
                '    assert red.OK, "LONG_BASE_FAIL " + ("Z" * 5000)\n\n'
                "def test_other():\n"
                '    assert other.OK, "other broke"\n'
            ),
        },
    )
    outcome, coord = _run_e2e_streaming(
        repo,
        base_sha,
        {"F1": ("other.py", "OK = False\n"), "F2": ("red.py", "OK = True\n")},
        [("F1", "other.py"), ("F2", "red.py")],
    )

    assert outcome.pushed is True and outcome.error is None
    assert (repo / "red.py").read_text(encoding="utf-8") == "OK = True\n"
    assert (repo / "other.py").read_text(encoding="utf-8") == "OK = True\n"
    assert len(coord.dropped_patches) == 1
    assert coord.dropped_patches[0].finding_ids == ("F1",)
    assert coord.dropped_patches[0].reason == "failed_verification"


def test_e2e_combined_incomplete_after_lint_initial_falls_back_to_buildup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_real_repo(
        tmp_path,
        monkeypatch,
        {
            "data1.txt": "ok\n",
            "mod2.py": "V = 1\n",
            "mod3.py": "V = 1\n",
            "tests/test_bulk.py": (
                "from pathlib import Path\nimport pytest\nimport mod3\n\n"
                '@pytest.mark.parametrize("i", range(20))\n'
                "def test_part1(i):\n"
                '    msg = f"part1 failure detail {i} " + ("A" * 160)\n'
                '    assert Path("data1.txt").read_text().strip() == "ok", msg\n\n'
                "def test_mod3():\n"
                "    assert mod3.V >= 1\n"
            ),
        },
    )

    def lint_check(worktree: str) -> _ConsolidatedTreeVerdict | None:
        if "BAD_LINT" in (Path(worktree) / "mod2.py").read_text(encoding="utf-8"):
            return _ConsolidatedTreeVerdict(False, False, "uv run task lint", "lint error in mod2.py")
        return None

    monkeypatch.setattr(consolidated_verification, "_failed_lint", lint_check)
    monkeypatch.setattr(streaming_landing, "_failed_lint", lint_check)

    outcome, coord = _run_e2e_streaming(
        repo,
        base_sha,
        {
            "F1": ("data1.txt", "bad\n"),
            "F2": ("mod2.py", "BAD_LINT = 1\n"),
            "F3": ("mod3.py", "V = 2\n"),
        },
        [("F1", "data1.txt"), ("F2", "mod2.py"), ("F3", "mod3.py")],
    )

    assert outcome.pushed is True and outcome.error is None
    assert (repo / "data1.txt").read_text(encoding="utf-8") == "ok\n"
    assert (repo / "mod2.py").read_text(encoding="utf-8") == "V = 1\n"
    assert (repo / "mod3.py").read_text(encoding="utf-8") == "V = 2\n"
    dropped_fids = {fid for drop in coord.dropped_patches for fid in drop.finding_ids}
    assert dropped_fids == {"F1", "F2"}


def test_incomplete_failing_ids_not_accepted_or_mislabeled_as_preexisting() -> None:
    tail = "…\nFAILED tests/test_a.py::test_base\n2 failed in 0.1s"
    verdict = _ConsolidatedTreeVerdict(True, False, "targeted tests", tail)
    base_ids = frozenset({"tests/test_a.py::test_base"})
    baseline = _BaseBaseline(failed_ids=base_ids, lint_failed=False)
    round_ids: set[str] = set()

    assert _single_try_passes(verdict, baseline, True, round_ids) is False
    assert _failure_drop_detail(verdict, base_ids) == tail
    assert _failure_drop_detail(verdict, base_ids) != _ALREADY_FAILING_REASON


def test_verify_and_isolate_combined_skips_buildup_for_full_suite_initial_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_real_repo(
        tmp_path,
        monkeypatch,
        {
            "mod1.py": "V = 1\n",
            "tests/test_mod1.py": "import mod1\n\ndef test_mod1():\n    assert mod1.V >= 1\n",
            "tests/test_unselected.py": "import mod1\n\ndef test_unselected():\n    assert mod1.V == 1\n",
        },
    )
    base_snapshot = run_git(["rev-parse", "HEAD^{tree}"], cwd=str(repo)).stdout.strip()
    (repo / "mod1.py").write_text("V = 2\n", encoding="utf-8")
    patch_text = run_git(["diff"], cwd=str(repo)).stdout
    run_git(["checkout", "--", "mod1.py"], cwd=str(repo))

    incomplete_tail = "…\nFAILED tests/test_unselected.py::test_unselected\n2 failed in 0.1s"
    initial = _ConsolidatedTreeVerdict(
        True, False, "uv run task test", "FAILED tests/test_unselected.py::test_unselected", test_mode="full"
    )
    ctx = _SingleTryContext(
        worktree=str(repo),
        expected=base_sha,
        finding_ids_by_key={"k1": ("F1",)},
        single_verify=lambda _k, _wt: _ConsolidatedTreeVerdict(True, True),
        message_for=lambda keys: f"apply {','.join(keys)}",
        combined_verify=lambda _wt, _extra: _ConsolidatedTreeVerdict(True, False, "targeted tests", incomplete_tail),
        initial_verdict=initial,
    )
    baseline = _BaseBaseline(snapshot=base_snapshot, fixed_files=("tests/test_mod1.py",))
    sha, keys, drops, err, verdict = _verify_and_isolate_combined(
        ctx, [("k1", patch_text)], [], baseline, {"tests/test_unselected.py::test_unselected"}
    )

    assert sha == base_sha
    assert keys == ()
    assert verdict is None
    assert err is not None
    assert len(drops) == 1 and drops[0].finding_ids == ("F1",)
    assert run_git(["rev-parse", "HEAD"], cwd=str(repo)).stdout.strip() == base_sha
