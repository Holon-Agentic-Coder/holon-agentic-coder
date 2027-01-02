from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sandbox_executor.entrypoint.executor.criterion_proof as criterion_proof
import sandbox_executor.entrypoint.executor.criterion_proof_runs as proof_runs
from sandbox_executor.entrypoint.executor.criterion_proof import (
    CRITERION_PROOF_NOT_MEASURED_FIELD,
    CRITERION_PROOF_PROVEN_FIELD,
    CRITERION_PROOF_RUNS_FIELD,
    CRITERION_PROOF_UNPROVEN_FIELD,
    run_criterion_proof,
)
from sandbox_executor.entrypoint.executor.criterion_proof_runs import (
    BASE_STATUS_NOT_MEASURED,
    BASE_STATUS_NOT_PASSING,
    BASE_STATUS_PASSED,
    CRITERION_PROOF_BASE_SOURCE,
    CRITERION_PROOF_HEAD_SOURCE,
    run_base_proof_tests,
    run_head_proof_tests,
)
from sandbox_executor.entrypoint.failure_records import RunRecords, TestFailureRecord
from sandbox_executor.resolver_result import TEST_RUNS_KEY

from tests.process_helpers import checked_git


@pytest.fixture(autouse=True)
def _use_active_venv(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", sys.prefix)
    monkeypatch.setenv("UV_NO_SYNC", "1")


def _create_temp_repo(root: Path, files: dict[str, str]) -> Path:
    all_files = {"pyproject.toml": '[tool.pytest.ini_options]\npythonpath = ["src"]\n', **files}
    for rel, content in all_files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    checked_git(root, "init", "-q", "-b", "main")
    checked_git(root, "add", "-A")
    checked_git(root, "commit", "-q", "-m", "base commit")
    checked_git(root, "checkout", "-q", "-b", "exec-branch")
    return root


def _make_run(repo: Path, criteria: list[str], notes: str) -> SimpleNamespace:
    notes_rel = "executions/E-1-runs.md"
    notes_path = repo / notes_rel
    notes_path.parent.mkdir(parents=True, exist_ok=True)
    notes_path.write_text(notes, encoding="utf-8")
    return SimpleNamespace(
        repo_dir=str(repo),
        notes_rel=notes_rel,
        notes_path=str(notes_path),
        exec_branch="exec-branch",
        exec_status="success",
        failure_reason=None,
        summary="Plan executed successfully",
        intent_data={"intent_id": "I-1", "target_branch": "main", "acceptance_criteria": criteria},
        args=SimpleNamespace(agent_name="codex", model_name="m"),
    )


def test_real_pytest_happy_path_proves_change_and_records_two_runs(tmp_path: Path) -> None:
    repo = _create_temp_repo(
        tmp_path,
        {
            "src/calc.py": "def double(x):\n    return x\n",
            "tests/test_calc.py": "from calc import double\n\ndef test_double():\n    assert double(2) == 2\n",
        },
    )
    (repo / "src" / "calc.py").write_text("def double(x):\n    return x * 2\n", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text(
        "from calc import double\n\ndef test_double():\n    assert double(2) == 4\n", encoding="utf-8"
    )
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-q", "-m", "double value")

    notes = (
        "## Acceptance Criteria Proof\n\n"
        "- Criterion: double(2) returns 4\n"
        "- Tests: tests/test_calc.py::test_double\n"
        "- Entry point: calc.double\n"
    )
    run = _make_run(repo, ["double(2) returns 4"], notes)

    fields = run_criterion_proof(run)

    assert fields[CRITERION_PROOF_PROVEN_FIELD] == 1
    assert fields[CRITERION_PROOF_UNPROVEN_FIELD] == []
    assert fields[CRITERION_PROOF_RUNS_FIELD] == 2
    sources = [entry["source"] for entry in fields[TEST_RUNS_KEY]]
    assert sources == [CRITERION_PROOF_HEAD_SOURCE, CRITERION_PROOF_BASE_SOURCE]


def test_new_module_import_error_on_target_branch_counts_as_proven(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _create_temp_repo(tmp_path, {"README.md": "hello\n"})
    (repo / "src").mkdir()
    (repo / "src" / "new_feature.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_new_feature.py").write_text(
        "from new_feature import greet\n\ndef test_greet():\n    assert greet() == 'hi'\n", encoding="utf-8"
    )
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-q", "-m", "add new feature")

    notes = (
        "## Acceptance Criteria Proof\n\n"
        "- Criterion: greet() returns hi\n"
        "- Tests: tests/test_new_feature.py::test_greet\n"
        "- Entry point: new_feature.greet\n"
    )
    run = _make_run(repo, ["greet() returns hi"], notes)

    fields = run_criterion_proof(run)

    assert fields[CRITERION_PROOF_PROVEN_FIELD] == 1
    assert fields[CRITERION_PROOF_UNPROVEN_FIELD] == []
    assert "Criterion proof target-branch failure:" in capsys.readouterr().out


def test_doc_criterion_verified_by_test_reading_modified_doc_file(tmp_path: Path) -> None:
    repo = _create_temp_repo(tmp_path, {"docs/guide.md": "# Guide\n"})
    (repo / "docs" / "guide.md").write_text("# Guide\n\nIncludes criterion proof.\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_guide.py").write_text(
        "from pathlib import Path\n\n"
        "def test_guide_mentions_proof():\n"
        "    assert 'criterion proof' in Path('docs/guide.md').read_text(encoding='utf-8')\n",
        encoding="utf-8",
    )
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-q", "-m", "update guide")

    notes = (
        "## Acceptance Criteria Proof\n\n"
        "- Criterion: docs/guide.md mentions criterion proof\n"
        "- Tests: tests/test_guide.py::test_guide_mentions_proof\n"
        "- Entry point: docs/guide.md\n"
    )
    run = _make_run(repo, ["docs/guide.md mentions criterion proof"], notes)

    fields = run_criterion_proof(run)

    assert fields[CRITERION_PROOF_PROVEN_FIELD] == 1
    assert fields[CRITERION_PROOF_UNPROVEN_FIELD] == []


def test_tautology_test_passing_on_both_branches_triggers_one_repair_and_reports_unproven(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _create_temp_repo(tmp_path, {"src/app.py": "X = 1\n"})
    (repo / "src" / "app.py").write_text("X = 2\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_tautology.py").write_text("def test_always_true():\n    assert True\n", encoding="utf-8")
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-q", "-m", "add tautology")

    notes = (
        "## Acceptance Criteria Proof\n\n"
        "- Criterion: X is updated to 2\n"
        "- Tests: tests/test_tautology.py::test_always_true\n"
        "- Entry point: app.X\n"
    )
    run = _make_run(repo, ["X is updated to 2"], notes)
    repairs: list[str] = []
    monkeypatch.setattr(
        criterion_proof,
        "run_agent_turn",
        lambda _repo, _agent, _model, prompt: repairs.append(prompt) or None,
    )

    fields = run_criterion_proof(run)

    assert len(repairs) == 1
    assert "X is updated to 2" in repairs[0]
    assert "tests/test_tautology.py::test_always_true" in repairs[0]
    assert fields[CRITERION_PROOF_PROVEN_FIELD] == 0
    assert fields[CRITERION_PROOF_UNPROVEN_FIELD][0]["criterion"] == "X is updated to 2"
    assert fields[CRITERION_PROOF_RUNS_FIELD] == 4


def test_head_runner_rejects_missing_skipped_failing_and_unreadable_runs(tmp_path: Path) -> None:
    repo = _create_temp_repo(
        tmp_path,
        {
            "tests/test_cases.py": (
                "import pytest\n\n"
                "def test_pass():\n    assert True\n\n"
                "def test_fail():\n    assert False\n\n"
                "@pytest.mark.skip(reason='skip')\n"
                "def test_skip():\n    assert True\n"
            )
        },
    )

    head = run_head_proof_tests(
        str(repo),
        [
            "tests/test_cases.py::test_pass",
            "tests/test_cases.py::test_fail",
            "tests/test_cases.py::test_skip",
        ],
    )

    assert head.results["tests/test_cases.py::test_pass"].passed is True
    assert head.results["tests/test_cases.py::test_fail"].passed is False
    assert head.results["tests/test_cases.py::test_skip"].passed is False
    assert "skipped" in head.results["tests/test_cases.py::test_skip"].reason

    missing = run_head_proof_tests(str(repo), ["tests/test_cases.py::test_nonexistent"])
    assert missing.results["tests/test_cases.py::test_nonexistent"].passed is False

    def crash_session(*_args: Any) -> subprocess.CompletedProcess[str]:
        raise OSError("cannot launch pytest")

    crashed = run_head_proof_tests(str(repo), ["tests/test_cases.py::test_pass"], session=crash_session)
    assert crashed.results["tests/test_cases.py::test_pass"].passed is False


def test_base_runner_reports_not_measured_when_merge_base_missing_or_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _create_temp_repo(
        tmp_path,
        {"tests/test_only.py": "def test_one():\n    assert True\n"},
    )
    missing_base = run_base_proof_tests(str(repo), "no-such-branch", ["tests/test_only.py::test_one"])
    assert missing_base.results["tests/test_only.py::test_one"].status == BASE_STATUS_NOT_MEASURED

    def timeout_session(argv: list[str], *_args: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(argv, 1.0)

    timed_out = run_base_proof_tests(str(repo), "main", ["tests/test_only.py::test_one"], session=timeout_session)
    assert timed_out.results["tests/test_only.py::test_one"].status == BASE_STATUS_NOT_MEASURED

    notes = (
        "## Acceptance Criteria Proof\n\n"
        "- Criterion: Feature works\n"
        "- Tests: tests/test_only.py::test_one\n"
        "- Entry point: main\n"
    )
    run = _make_run(repo, ["Feature works"], notes)
    run.intent_data["target_branch"] = "no-such-branch"
    monkeypatch.setattr(criterion_proof, "run_agent_turn", lambda *_a, **_kw: pytest.fail("should not repair"))

    fields = run_criterion_proof(run)

    assert fields[CRITERION_PROOF_PROVEN_FIELD] == 0
    assert fields[CRITERION_PROOF_UNPROVEN_FIELD] == []
    assert fields[CRITERION_PROOF_NOT_MEASURED_FIELD][0]["criterion"] == "Feature works"


def test_base_runner_classifies_passing_and_failing_selectors_in_one_process(tmp_path: Path) -> None:
    repo = _create_temp_repo(tmp_path, {"src/val.py": "V = 1\n"})
    (repo / "src" / "val.py").write_text("V = 2\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_val.py").write_text(
        "from val import V\n\n"
        "def test_changed():\n    assert V == 2\n\n"
        "def test_unchanged():\n    assert isinstance(V, int)\n",
        encoding="utf-8",
    )
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-q", "-m", "update val")

    calls = 0
    real_run = proof_runs.run_in_process_group

    def counting_session(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return real_run(*args, **kwargs)

    base = run_base_proof_tests(
        str(repo),
        "main",
        ["tests/test_val.py::test_changed", "tests/test_val.py::test_unchanged"],
        session=counting_session,
    )

    assert calls == 1
    assert base.results["tests/test_val.py::test_changed"].status == BASE_STATUS_NOT_PASSING
    assert base.results["tests/test_val.py::test_unchanged"].status == BASE_STATUS_PASSED


def test_base_runner_new_module_import_error_does_not_mask_tautology_in_other_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _create_temp_repo(tmp_path, {"src/app.py": "X = 1\n"})
    (repo / "src" / "app.py").write_text("X = 2\n", encoding="utf-8")
    (repo / "src" / "new_feature.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_new_feature.py").write_text(
        "from new_feature import greet\n\ndef test_greet():\n    assert greet() == 'hi'\n", encoding="utf-8"
    )
    (repo / "tests" / "test_tautology.py").write_text("def test_always_true():\n    assert True\n", encoding="utf-8")
    checked_git(repo, "add", "-A")
    checked_git(repo, "commit", "-q", "-m", "add new feature and tautology")

    calls = 0
    real_run = proof_runs.run_in_process_group

    def counting_session(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return real_run(*args, **kwargs)

    base = run_base_proof_tests(
        str(repo),
        "main",
        ["tests/test_new_feature.py::test_greet", "tests/test_tautology.py::test_always_true"],
        session=counting_session,
    )

    assert calls == 1
    assert base.results["tests/test_new_feature.py::test_greet"].status == BASE_STATUS_NOT_PASSING
    assert base.results["tests/test_tautology.py::test_always_true"].status == BASE_STATUS_PASSED

    notes = (
        "## Acceptance Criteria Proof\n\n"
        "- Criterion: greet() returns hi\n"
        "- Tests: tests/test_new_feature.py::test_greet\n"
        "- Entry point: new_feature.greet\n\n"
        "- Criterion: X is updated to 2\n"
        "- Tests: tests/test_tautology.py::test_always_true\n"
        "- Entry point: app.X\n"
    )
    run = _make_run(repo, ["greet() returns hi", "X is updated to 2"], notes)
    monkeypatch.setattr(criterion_proof, "run_agent_turn", lambda *_a, **_kw: None)

    fields = run_criterion_proof(run)

    assert fields[CRITERION_PROOF_PROVEN_FIELD] == 1
    assert [item["criterion"] for item in fields[CRITERION_PROOF_UNPROVEN_FIELD]] == ["X is updated to 2"]


def test_head_runner_nonexistent_selector_does_not_abort_valid_selector(tmp_path: Path) -> None:
    repo = _create_temp_repo(
        tmp_path,
        {
            "tests/test_cases.py": "def test_pass():\n    assert True\n\ndef test_other():\n    assert False\n",
        },
    )
    calls = 0
    real_run = proof_runs.run_in_process_group

    def counting_session(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return real_run(*args, **kwargs)

    head = run_head_proof_tests(
        str(repo),
        ["tests/test_cases.py::test_pass", "tests/test_cases.py::test_nonexistent"],
        session=counting_session,
    )

    assert calls == 1
    assert head.results["tests/test_cases.py::test_pass"].passed is True
    assert head.results["tests/test_cases.py::test_nonexistent"].passed is False


def test_base_classify_unreadable_exit_codes_as_not_measured_and_records_zero_seconds() -> None:
    rerun = proof_runs.RerunResult(
        passed=False,
        failing_ids=(),
        ran=True,
        output="fatal error before junitxml",
        exit_code=2,
        seconds=0.0,
        cwd="",
        records=None,
    )

    classified = proof_runs._classify_base_run(("tests/test_a.py::test_one",), rerun)

    assert classified.results["tests/test_a.py::test_one"].status == BASE_STATUS_NOT_MEASURED
    assert classified.run_entry is not None
    assert classified.run_entry["test_seconds"] == 0.0


def test_base_collection_error_ignores_stdlib_init_and_other_dir_conftest(tmp_path: Path) -> None:
    snapshot_root = tmp_path / "snap"
    snapshot_root.mkdir()
    records = RunRecords(
        tests=2,
        failures=0,
        errors=2,
        skipped=0,
        records=(
            TestFailureRecord(
                node_id="",
                outcome="error",
                phase="collect",
                message="collection failure",
                text=(
                    f"ImportError while importing test module '{snapshot_root}/tests/test_broken.py'.\n"
                    "Traceback:\n"
                    "/usr/local/lib/python3.13/importlib/__init__.py:88: in import_module\n"
                    "tests/test_broken.py:1: in <module>\n"
                    "E   ModuleNotFoundError: No module named 'missing_mod'"
                ),
                system_out="",
                system_err="",
            ),
            TestFailureRecord(
                node_id="",
                outcome="error",
                phase="collect",
                message="collection failure",
                text=(
                    f"ImportError while loading conftest '{snapshot_root}/other_pkg/conftest.py'.\n"
                    "other_pkg/conftest.py:1: in <module>\n"
                    "E   ModuleNotFoundError: No module named 'other_dep'"
                ),
                system_out="",
                system_err="",
            ),
        ),
    )
    rerun = proof_runs.RerunResult(
        passed=False,
        failing_ids=(),
        ran=True,
        output="",
        exit_code=2,
        seconds=0.1,
        cwd=str(snapshot_root),
        records=records,
    )

    classified = proof_runs._classify_base_run(
        (
            "tests/test_broken.py::test_one",
            "other_pkg/test_dep.py::test_two",
            "tests/test_unrelated.py::test_three",
        ),
        rerun,
    )

    assert classified.results["tests/test_broken.py::test_one"].status == BASE_STATUS_NOT_PASSING
    assert classified.results["other_pkg/test_dep.py::test_two"].status == BASE_STATUS_NOT_PASSING
    assert classified.results["tests/test_unrelated.py::test_three"].status == BASE_STATUS_NOT_MEASURED

    root_conftest_records = RunRecords(
        tests=1,
        failures=0,
        errors=1,
        skipped=0,
        records=(
            TestFailureRecord(
                node_id="",
                outcome="error",
                phase="collect",
                message="collection failure",
                text=(
                    f"ImportError while loading conftest '{snapshot_root}/conftest.py'.\n"
                    "E   ModuleNotFoundError: No module named 'root_dep'"
                ),
                system_out="",
                system_err="",
            ),
        ),
    )
    root_rerun = proof_runs.RerunResult(
        passed=False,
        failing_ids=(),
        ran=True,
        output="",
        exit_code=2,
        seconds=0.1,
        cwd=str(snapshot_root),
        records=root_conftest_records,
    )

    root_classified = proof_runs._classify_base_run(("tests/test_unrelated.py::test_three",), root_rerun)
    assert root_classified.results["tests/test_unrelated.py::test_three"].status == BASE_STATUS_NOT_PASSING


def test_head_runner_handles_child_pyproject_root_mismatch(tmp_path: Path) -> None:
    pkg = tmp_path / "apps" / "pkg"
    (pkg / "src").mkdir(parents=True)
    (pkg / "tests").mkdir(parents=True)
    (pkg / "pyproject.toml").write_text('[tool.pytest.ini_options]\npythonpath = ["src"]\n', encoding="utf-8")
    (pkg / "src" / "calc.py").write_text("def double(x):\n    return x * 2\n", encoding="utf-8")
    (pkg / "tests" / "test_calc.py").write_text(
        "from calc import double\n\ndef test_double():\n    assert double(2) == 4\n",
        encoding="utf-8",
    )
    checked_git(tmp_path, "init", "-q", "-b", "main")
    checked_git(tmp_path, "add", "-A")
    checked_git(tmp_path, "commit", "-q", "-m", "base commit")

    head = run_head_proof_tests(str(tmp_path), ("apps/pkg/tests/test_calc.py::test_double",))

    assert head.results["apps/pkg/tests/test_calc.py::test_double"].passed is True
