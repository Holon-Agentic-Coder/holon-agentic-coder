from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import venv
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint.targeted_test_mode import run_targeted_selection
from sandbox_executor.entrypoint.test_failure_classify import ShortSummaryRunner
from sandbox_executor.entrypoint.test_measurement import TestMeasurement
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy
from sandbox_executor.flow.review import (
    consolidated_verification,
    local_tests,
    streaming_buildup,
    streaming_landing,
    streaming_singles,
)
from sandbox_executor.flow.review.ci_inspection import CiInspectionInputs
from sandbox_executor.flow.review.consolidated_verification import _ConsolidatedTreeVerdict
from sandbox_executor.flow.review.git_identity import _review_git_env
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.flow.review.streaming_buildup import _failure_drop_detail
from sandbox_executor.flow.review.streaming_consolidation import _consolidated_tree_verifier
from sandbox_executor.flow.review.streaming_dispatch import _StreamingConfig, _StreamingCoordinator
from sandbox_executor.flow.review.streaming_drops import _DroppedPatch
from sandbox_executor.flow.review.streaming_landing import (
    _ALREADY_FAILING_REASON,
    _collect_test_ids,
    _CollectionResult,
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

from tests.flow.helpers import DEFERRED_EXECUTION_BRANCH, deferred_stage_3_row

_OUTER_ENV_VARS = ("VIRTUAL_ENV", "UV_PROJECT", "PYTHONPATH", "PYTEST_ADDOPTS")
_STREAM_BRANCH = "feature/stream"
_RENAMED_TO = " => "
_BULK_TEST = (
    "from pathlib import Path\nimport pytest\n\n"
    '@pytest.mark.parametrize("i", range(20))\n'
    "def test_part1(i):\n"
    '    msg = f"part1 failure detail {i} " + ("A" * 160)\n'
    '    assert Path("data1.txt").read_text().strip() == "ok", msg\n\n'
    '@pytest.mark.parametrize("i", range(20))\n'
    "def test_part2(i):\n"
    '    msg = f"part2 failure detail {i} " + ("B" * 160)\n'
    '    assert Path("data2.txt").read_text().strip() == "ok", msg\n'
)
_BULK_FILES = {
    "data1.txt": "ok\n",
    "data2.txt": "ok\n",
    "mod3.py": "V = 1\n",
    "mod4.py": "V = 1\n",
    "tests/test_bulk.py": f"import mod3\nimport mod4\n{_BULK_TEST}",
}
_CONST_FILES = {
    "const.py": "LIMIT = 1\n",
    "tests/test_const.py": "from const import LIMIT\n\ndef test_limit():\n    assert LIMIT == 1\n",
}
_BULK_EDITS = {
    "F1": ("data1.txt", "bad\n"),
    "F2": ("data2.txt", "bad\n"),
    "F3": ("mod3.py", "V = 2\n"),
    "F4": ("mod4.py", "V = 2\n"),
}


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
    run_git(["checkout", "-b", _STREAM_BRANCH], cwd=str(repo))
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
    *,
    branch: str = _STREAM_BRANCH,
) -> tuple[ResolverOutcome, _StreamingCoordinator]:
    env = _review_git_env(os.environ)

    def resolve(*, findings: list[FindingRow], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        row = findings[0]
        if row.id not in edits:
            return ResolverOutcome(error="no patch")
        rel, content = edits[row.id]
        source, _, rel = rel.rpartition(_RENAMED_TO)
        if source:
            run_git(["mv", source, rel], cwd=worktree)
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
        review_target=branch,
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
        execution_branch=branch,
        intent_data={"target_branch": "main"},
        targeted_review_tests=True,
    )
    findings = [FindingRow(fid, "important", rel, 1, (), f"fix {fid}", f"update {rel}") for fid, rel in finding_specs]
    target = ReviewTarget(raw=branch, head_branch=branch, head_sha=base_sha, base_branch="main")
    cfg = _StreamingConfig(
        context=ctx,
        target=target,
        iteration=1,
        ci_inputs=ci_inputs,
        run_resolver_fn=resolve,
        push_fn=lambda *_a: (True, None),
        verify_fn=_consolidated_tree_verifier(ctx, findings),
        review_target=branch,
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
        local_tests,
        "run_in_process_group",
        lambda cmd, *_args: subprocess.CompletedProcess(cmd, 0, stdout="\n1 test collected in 0.01s\n", stderr=""),
    )
    col = _collect_test_ids(str(repo), ("tests/test_empty_out.py",))
    assert "tests/test_empty_out.py" in col.unreadable_files
    assert _resolve_extra_ids(str(repo), ("tests/test_empty_out.py::test_one",))[0] == (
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
    assert _resolve_extra_ids(str(repo), ("tests/test_no_venv.py::test_ok",))[0] == ("tests/test_no_venv.py::test_ok",)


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
            **_BULK_FILES,
            "tests/test_bulk.py": (
                f"import mod3\nimport mod4\n{_BULK_TEST}\n"
                "def test_mods():\n"
                "    assert mod3.V >= 1 and mod4.V >= 1\n\n"
                "@pytest.mark.stress\n"
                "def test_stress_must_not_run():\n"
                f'    Path({str(stress_marker)!r}).write_text("ran")\n'
                '    raise AssertionError("stress must never run")\n'
            ),
        },
    )
    specs = [(fid, rel) for fid, (rel, _content) in _BULK_EDITS.items()]
    outcome, coord = _run_e2e_streaming(repo, base_sha, _BULK_EDITS, specs)

    assert outcome.pushed is True and outcome.error is None
    assert not stress_marker.exists()
    _assert_only_edits_landed(repo, _BULK_EDITS, {"F3", "F4"})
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


def test_verify_and_isolate_combined_buildup_drops_patch_that_fails_outside_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {
        "mod1.py": "V = 1\n",
        "tests/test_mod1.py": "import mod1\n\ndef test_mod1():\n    assert mod1.V >= 1\n",
        "tests/test_unselected.py": "import mod1\n\ndef test_unselected():\n    assert mod1.V == 1\n",
    }
    repo, base_sha = _init_real_repo(tmp_path, monkeypatch, files)
    base_snapshot = run_git(["rev-parse", "HEAD^{tree}"], cwd=str(repo)).stdout.strip()
    patch_text = _patch_replacing(repo, "mod1.py", "V = 2\n")
    incomplete_tail = "…\nFAILED tests/test_unselected.py::test_unselected\n2 failed in 0.1s"
    initial = _ConsolidatedTreeVerdict(
        True, False, "uv run task test", "FAILED tests/test_unselected.py::test_unselected", test_mode="full"
    )
    combined = _ConsolidatedTreeVerdict(True, False, "targeted tests", incomplete_tail)
    ctx = _try_context(repo, base_sha, lambda _wt, _extra: combined, initial)
    baseline = _BaseBaseline(snapshot=base_snapshot, fixed_files=("tests/test_mod1.py",))
    buildup_entries = _record_buildup_entries(monkeypatch)
    sha, keys, drops, err, verdict = _verify_and_isolate_combined(
        ctx, [("k1", patch_text)], [], baseline, {"tests/test_unselected.py::test_unselected"}
    )

    assert buildup_entries == [("k1",)]
    assert sha == base_sha
    assert keys == ()
    assert verdict is None
    assert err is not None
    assert len(drops) == 1 and drops[0].finding_ids == ("F1",)
    assert run_git(["rev-parse", "HEAD"], cwd=str(repo)).stdout.strip() == base_sha


def _record_buildup_entries(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    entries: list[tuple[str, ...]] = []
    real_buildup = streaming_singles._build_up_patches

    def recording_buildup(ctx: Any, patches: Sequence[tuple[str, str]], *args: Any) -> Any:
        entries.append(tuple(key for key, _ in patches))
        return real_buildup(ctx, patches, *args)

    monkeypatch.setattr(streaming_singles, "_build_up_patches", recording_buildup)
    return entries


def _single_drop_by_finding(coord: _StreamingCoordinator) -> dict[str, _DroppedPatch]:
    drops = {fid: drop for drop in coord.dropped_patches for fid in drop.finding_ids}
    assert len(drops) == len(coord.dropped_patches)
    return drops


def _assert_only_edits_landed(repo: Path, edits: Mapping[str, tuple[str, str]], landed: set[str]) -> None:
    for fid, (rel, content) in edits.items():
        path = repo / rel
        pushed = path.exists() and path.read_text(encoding="utf-8") == content
        assert pushed is (fid in landed), f"{fid}: {rel}"


def _assert_bulk_breakers_named_with_own_test(drops: Mapping[str, _DroppedPatch]) -> None:
    for fid, own, other in (("F1", "test_part1", "test_part2"), ("F2", "test_part2", "test_part1")):
        assert drops[fid].reason == "failed_verification"
        assert f"FAILED tests/test_bulk.py::{own}" in drops[fid].detail
        assert other not in drops[fid].detail


def test_rule_b_cut_complete_first_run_lands_nothing_and_names_every_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {
        **_BULK_FILES,
        "tests/test_bulk.py": _BULK_TEST,
        "tests/test_mods.py": "import mod3\nimport mod4\n\ndef test_mods():\n    assert mod3.V >= 1 and mod4.V >= 1\n",
        "holon-knowledge/ledger/executions.jsonl": json.dumps(deferred_stage_3_row("a" * 40)) + "\n",
    }
    repo, base_sha = _init_real_repo(tmp_path, monkeypatch, files)
    run_git(["branch", "-m", DEFERRED_EXECUTION_BRANCH], cwd=str(repo))
    measured_modes: list[str] = []

    def measure(tree: str, **targeted: Any) -> TestMeasurement:
        if targeted:
            measurement = local_tests._measure_with_short_summary(tree, **targeted)
        else:
            measurement = replace(run_targeted_selection(tree, ["tests"], ShortSummaryRunner()), mode="full")
        measured_modes.append(measurement.mode)
        return measurement

    monkeypatch.setattr(local_tests, "run_measurement", measure)
    monkeypatch.setattr(local_tests, "_targeted_request", lambda *_args: {})
    buildup_entries = _record_buildup_entries(monkeypatch)

    specs = [(fid, rel) for fid, (rel, _content) in _BULK_EDITS.items()]
    outcome, coord = _run_e2e_streaming(repo, base_sha, _BULK_EDITS, specs, branch=DEFERRED_EXECUTION_BRANCH)

    unknown = "the failures of the complete test run are not fully known"
    assert outcome.pushed is False
    assert outcome.error is not None and unknown in outcome.error
    assert run_git(["rev-parse", DEFERRED_EXECUTION_BRANCH], cwd=str(repo)).stdout.strip() == base_sha
    _assert_only_edits_landed(repo, _BULK_EDITS, set())
    drops = _single_drop_by_finding(coord)
    assert set(drops) == {"F1", "F2", "F3", "F4"}
    assert all(drop.reason == "failed_verification" and drop.detail.startswith(unknown) for drop in drops.values())
    assert measured_modes == ["full"]
    assert buildup_entries == []


@pytest.mark.parametrize(
    ("tail", "fully_known"),
    [
        ("FAILED tests/test_a.py::test_x - assert 0\n1 failed, 3 passed in 0.1s", True),
        ("FAILED tests/test_a.py::test_x - assert 0\n2 failed in 0.1s", False),
        (
            "ERROR tests/test_a.py - ImportError: gone\n"
            "!!! Interrupted: 1 error during collection !!!\n1 error in 0.1s",
            False,
        ),
        ("FAILED tests/test_a.py::test_x - assert 0\n!!! stopping after 1 failures !!!\n1 failed in 0.1s", False),
    ],
)
def test_rule_b_complete_run_is_fully_known_only_when_every_test_ran_and_is_named(tail: str, fully_known: bool) -> None:
    verdict = _ConsolidatedTreeVerdict(True, False, "targeted tests", tail, test_mode="full")
    assert streaming_singles._complete_run_failures_unknown(verdict) is not fully_known
    targeted = replace(verdict, test_mode="targeted")
    assert streaming_singles._complete_run_failures_unknown(targeted) is False


def test_rule_a_short_import_error_in_first_run_still_lands_good_patches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_real_repo(tmp_path, monkeypatch, {**_BULK_FILES, **_CONST_FILES})
    buildup_entries = _record_buildup_entries(monkeypatch)
    edits = {**_BULK_EDITS, "F5": ("const.py", "RENAMED = 1\n")}

    outcome, coord = _run_e2e_streaming(repo, base_sha, edits, [(fid, rel) for fid, (rel, _content) in edits.items()])

    assert outcome.pushed is True and outcome.error is None
    assert len(buildup_entries) == 1
    _assert_only_edits_landed(repo, edits, {"F3", "F4"})
    drops = _single_drop_by_finding(coord)
    assert set(drops) == {"F1", "F2", "F5"}
    _assert_bulk_breakers_named_with_own_test(drops)
    assert "tests/test_const.py" in drops["F5"].detail and "ImportError" in drops["F5"].detail


def test_rule_a_lint_only_first_verdict_still_lands_good_patches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_real_repo(tmp_path, monkeypatch, _BULK_FILES)

    def lint_check(worktree: str) -> _ConsolidatedTreeVerdict | None:
        if (Path(worktree) / "lint_only.py").exists():
            return _ConsolidatedTreeVerdict(False, False, "uv run task lint", "lint error in lint_only.py")
        return None

    monkeypatch.setattr(consolidated_verification, "_failed_lint", lint_check)
    monkeypatch.setattr(streaming_landing, "_failed_lint", lint_check)
    buildup_entries = _record_buildup_entries(monkeypatch)
    edits = {**_BULK_EDITS, "F5": ("lint_only.py", "import os\n")}

    outcome, coord = _run_e2e_streaming(repo, base_sha, edits, [(fid, rel) for fid, (rel, _content) in edits.items()])

    assert outcome.pushed is True and outcome.error is None
    assert len(buildup_entries) == 1
    _assert_only_edits_landed(repo, edits, {"F3", "F4"})
    drops = _single_drop_by_finding(coord)
    assert set(drops) == {"F1", "F2", "F5"}
    _assert_bulk_breakers_named_with_own_test(drops)
    assert drops["F5"].check == "uv run task lint" and "lint error in lint_only.py" in drops["F5"].detail


def test_rule_a_cut_ids_only_in_leave_one_out_run_still_land_good_patches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_real_repo(
        tmp_path,
        monkeypatch,
        {
            **_BULK_FILES,
            "five.py": "V = 1\n",
            "six.py": "V = 1\n",
            "tests/test_sum.py": (
                "import five\nimport six\n\n"
                "if five.V + six.V > 3:\n"
                '    raise ImportError("five and six do not fit together")\n\n'
                "def test_sum():\n    assert five.V + six.V <= 3\n"
            ),
        },
    )
    buildup_entries = _record_buildup_entries(monkeypatch)
    edits = {**_BULK_EDITS, "F5": ("five.py", "V = 2\n"), "F6": ("six.py", "V = 2\n")}

    outcome, coord = _run_e2e_streaming(repo, base_sha, edits, [(fid, rel) for fid, (rel, _content) in edits.items()])

    assert outcome.pushed is True and outcome.error is None
    assert [len(keys) for keys in buildup_entries] == [6]
    _assert_only_edits_landed(repo, edits, {"F3", "F4", "F5"})
    drops = _single_drop_by_finding(coord)
    assert set(drops) == {"F1", "F2", "F6"}
    _assert_bulk_breakers_named_with_own_test(drops)
    assert "tests/test_sum.py" in drops["F6"].detail
    assert "five and six do not fit together" in drops["F6"].detail


def test_rule_a_cut_base_run_is_repeated_with_the_fixed_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {**_BULK_FILES, **_CONST_FILES, "data1.txt": "bad\n"}
    repo, base_sha = _init_real_repo(tmp_path, monkeypatch, files)
    verified_heads: list[str] = []
    real_verify = streaming_buildup._verify_fixed_selection

    def recording_verify(worktree: str, fixed_files: Sequence[str]) -> _ConsolidatedTreeVerdict:
        verified_heads.append(run_git(["rev-parse", "HEAD"], cwd=worktree).stdout.strip())
        return real_verify(worktree, fixed_files)

    monkeypatch.setattr(streaming_buildup, "_verify_fixed_selection", recording_verify)
    edits = {"F1": ("data1.txt", "ok\n"), "F3": ("mod3.py", "V = 2\n"), "F5": ("const.py", "RENAMED = 1\n")}

    outcome, coord = _run_e2e_streaming(repo, base_sha, edits, [(fid, rel) for fid, (rel, _content) in edits.items()])

    assert outcome.pushed is True and outcome.error is None
    assert verified_heads[0] == base_sha
    _assert_only_edits_landed(repo, edits, {"F1", "F3"})
    drops = _single_drop_by_finding(coord)
    assert set(drops) == {"F5"} and "tests/test_const.py" in drops["F5"].detail


def test_buildup_on_a_red_base_reads_ids_beside_a_file_with_only_deselected_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {
        **_BULK_FILES,
        "data1.txt": "bad\n",
        "const.py": "LIMIT = 1\n",
        "tests/test_const.py": "from const import LIMIT\n\ndef test_limit():\n    assert LIMIT == 1\n",
        "tests/test_slow.py": "import mod3\nimport pytest\n\n@pytest.mark.stress\ndef test_slow():\n    assert False\n",
    }
    repo, base_sha = _init_real_repo(tmp_path, monkeypatch, files)
    buildup_entries = _record_buildup_entries(monkeypatch)
    edits = {"F3": ("mod3.py", "V = 2\n"), "F1": ("data1.txt", "ok\n"), "F5": ("const.py", "LIMIT = 2\n")}

    outcome, coord = _run_e2e_streaming(repo, base_sha, edits, [(fid, rel) for fid, (rel, _content) in edits.items()])

    assert outcome.pushed is True and outcome.error is None
    assert len(buildup_entries) == 1
    _assert_only_edits_landed(repo, edits, {"F1", "F3"})
    drops = _single_drop_by_finding(coord)
    assert set(drops) == {"F5"} and "FAILED tests/test_const.py::test_limit" in drops["F5"].detail


def _try_context(
    repo: Path, base_sha: str, combined_verify: Any, initial: _ConsolidatedTreeVerdict
) -> _SingleTryContext:
    return _SingleTryContext(
        worktree=str(repo),
        expected=base_sha,
        finding_ids_by_key={f"k{n}": (f"F{n}",) for n in range(5)},
        single_verify=lambda _k, _wt: _ConsolidatedTreeVerdict(True, True),
        message_for=lambda keys: f"apply {','.join(keys)}",
        combined_verify=combined_verify,
        initial_verdict=initial,
    )


def _patch_replacing(repo: Path, rel: str, content: str) -> str:
    (repo / rel).write_text(content, encoding="utf-8")
    patch_text = run_git(["diff"], cwd=str(repo)).stdout
    run_git(["checkout", "--", rel], cwd=str(repo))
    return patch_text


_SHORT_FAILURE = "FAILED tests/test_mods.py::test_mods - assert 0\n1 failed in 0.1s"
_CUT_FAILURE = "…\nFAILED tests/test_mods.py::test_mods\n9 failed in 0.1s"


@pytest.mark.parametrize(
    ("initial", "combined_verdicts"),
    [
        (
            _ConsolidatedTreeVerdict(True, False, "targeted tests", _SHORT_FAILURE, test_mode="targeted"),
            [
                _ConsolidatedTreeVerdict(True, False, "targeted tests", _SHORT_FAILURE),
                _ConsolidatedTreeVerdict(True, False, "targeted tests", _CUT_FAILURE),
                _ConsolidatedTreeVerdict(True, True),
            ],
        ),
        (
            _ConsolidatedTreeVerdict(True, False, "targeted tests", _SHORT_FAILURE, test_mode="full"),
            [_ConsolidatedTreeVerdict(True, False, "targeted tests", _CUT_FAILURE)],
        ),
    ],
    ids=["cut_leave_one_out_before_a_passing_one", "cut_final_after_known_complete_first_run"],
)
def test_rule_a_cut_combined_verdict_starts_buildup_with_all_patches_that_applied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    initial: _ConsolidatedTreeVerdict,
    combined_verdicts: list[_ConsolidatedTreeVerdict],
) -> None:
    mods = {f"mod{n}.py": "V = 1\n" for n in (1, 2, 3)}
    mods_test = "import mod1\nimport mod2\nimport mod3\n\ndef test_mods():\n    assert mod1.V + mod2.V + mod3.V >= 3\n"
    repo, base_sha = _init_real_repo(tmp_path, monkeypatch, {**mods, "tests/test_mods.py": mods_test})
    base_snapshot = run_git(["rev-parse", "HEAD^{tree}"], cwd=str(repo)).stdout.strip()
    accepted = [(f"k{n}", _patch_replacing(repo, f"mod{n}.py", "V = 2\n")) for n in (1, 2, 3)]
    accepted.append(("k4", _patch_replacing(repo, "mod1.py", "V = 7\n")))
    scripted = iter(combined_verdicts)
    ctx = _try_context(repo, base_sha, lambda _wt, _extra: next(scripted), initial)
    single_drop = _DroppedPatch("k0", ("F0",), "failed_verification", "own failure", check="targeted tests")
    buildup_entries = _record_buildup_entries(monkeypatch)

    _sha, keys, drops, err, verdict = _verify_and_isolate_combined(
        ctx,
        accepted,
        [single_drop],
        _BaseBaseline(snapshot=base_snapshot, fixed_files=("tests/test_mods.py",)),
        {"tests/test_mods.py::test_mods"},
    )

    assert buildup_entries == [("k1", "k2", "k3")]
    assert keys == ("k1", "k2", "k3") and err is None
    assert verdict is not None and verdict.tests_passed
    assert [(drop.issue_key, drop.reason) for drop in drops] == [("k0", "failed_verification"), ("k4", "conflict")]
    assert drops[0] == single_drop and drops[1].paths == ("mod1.py",)


@pytest.mark.parametrize(
    ("finding_ids", "landed"), [(("F1", "F4"), {"F4"}), (("F1", "F2", "F3", "F4"), {"F3", "F4"})], ids=["two", "four"]
)
def test_search_that_ends_without_a_passing_tree_returns_its_drops_to_the_buildup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, finding_ids: tuple[str, ...], landed: set[str]
) -> None:
    joint_test = (
        "from pathlib import Path\nimport mod3\nimport mod4\n\ndef test_own():\n"
        '    assert Path("data1.txt").read_text() == Path("data2.txt").read_text() == "ok\\n"\n\n'
        "def test_joint():\n"
        '    assert Path("data1.txt").read_text() == "ok\\n" or mod4.V == 1\n'
    )
    repo, base_sha = _init_real_repo(tmp_path, monkeypatch, {**_BULK_FILES, "tests/test_bulk.py": joint_test})
    buildup_entries = _record_buildup_entries(monkeypatch)
    edits = {fid: _BULK_EDITS[fid] for fid in finding_ids}

    outcome, coord = _run_e2e_streaming(repo, base_sha, edits, [(fid, rel) for fid, (rel, _content) in edits.items()])

    assert outcome.pushed is True and outcome.error is None
    assert [len(keys) for keys in buildup_entries] == [len(finding_ids)]
    _assert_only_edits_landed(repo, edits, landed)
    drops = _single_drop_by_finding(coord)
    assert set(drops) == set(finding_ids) - landed
    assert all("FAILED tests/test_bulk.py::test_own" in drop.detail for drop in drops.values())
