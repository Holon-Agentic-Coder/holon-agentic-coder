from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

from sandbox_executor.entrypoint import executor_test_run
from sandbox_executor.entrypoint.executor.prompt import (
    ExecutionPromptInputs,
    build_execution_prompt,
    impacted_test_guidance,
)
from sandbox_executor.entrypoint.executor_test_run import (
    TEST_SOURCE_IMPACTED_PRECHECK,
    measure_executor_tests,
    measure_executor_tests_with_impacted_precheck,
    run_impacted_precheck,
)
from sandbox_executor.entrypoint.impacted_tests import (
    FULL_SUITE_COMMAND,
    ImpactedTests,
    discover_impacted_tests,
)
from sandbox_executor.entrypoint.test_measurement import run_test_task

PLAN_DATA = {
    "touch_set": [{"path": "src/app/pricing.py"}, {"path": "src/app/tax.py"}],
    "scope": ["src/app/pricing.py", "src/app/tax.py"],
}
INTENT_DATA = {"scope": ["src/app/pricing.py", "src/app/tax.py"]}


@dataclass(frozen=True)
class _RepoResult:
    returncode: int = 0
    stdout: str = ""


class _FakeRepo:
    def run(self, *_args: object, **_kwargs: object) -> _RepoResult:
        return _RepoResult()


def _repo_file(root: Path, relative: str, content: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def _seeded_repo(tmp_path: Path) -> Path:
    _repo_file(tmp_path, "src/app/__init__.py", "")
    _repo_file(tmp_path, "src/app/pricing.py", "PRICE = 1\n")
    _repo_file(tmp_path, "src/app/tax.py", "RATE = 0.1\n")
    _repo_file(tmp_path, "tests/test_pricing.py", "from app.pricing import PRICE\n")
    _repo_file(tmp_path, "tests/test_tax.py", "import app.tax\n")
    _repo_file(tmp_path, "tests/test_unrelated.py", "import json\n")
    return tmp_path


def test_direct_touch_set_test_files_are_included(tmp_path: Path) -> None:
    _seeded_repo(tmp_path)
    impacted = discover_impacted_tests(
        str(tmp_path), {"touch_set": ["tests/test_unrelated.py"]}, {"scope": ["tests/test_unrelated.py"]}
    )
    assert impacted.test_paths == ("tests/test_unrelated.py",)
    assert impacted.pytest_command() == "uv run pytest tests/test_unrelated.py"


def test_ast_import_and_from_import_discovery(tmp_path: Path) -> None:
    _seeded_repo(tmp_path)
    impacted = discover_impacted_tests(str(tmp_path), PLAN_DATA, INTENT_DATA)
    assert impacted.test_paths == ("tests/test_pricing.py", "tests/test_tax.py")


def test_from_import_of_module_resolves(tmp_path: Path) -> None:
    _seeded_repo(tmp_path)
    _repo_file(tmp_path, "tests/test_from_import.py", "from app import pricing\n")
    impacted = discover_impacted_tests(str(tmp_path), PLAN_DATA, INTENT_DATA)
    assert impacted.test_paths == ("tests/test_from_import.py", "tests/test_pricing.py", "tests/test_tax.py")


def test_unparseable_and_unreadable_test_files_are_skipped(tmp_path: Path) -> None:
    _seeded_repo(tmp_path)
    _repo_file(tmp_path, "tests/test_broken.py", "def broken(:\n    pass\n")
    impacted = discover_impacted_tests(str(tmp_path), PLAN_DATA, INTENT_DATA)
    assert impacted.test_paths == ("tests/test_pricing.py", "tests/test_tax.py")


def test_non_python_candidate_files_are_not_parsed(tmp_path: Path) -> None:
    _seeded_repo(tmp_path)
    _repo_file(tmp_path, "tests/test_notes.md", "# not a test module\n")
    _repo_file(tmp_path, "tests/helper_test.txt", "import app.pricing\n")
    impacted = discover_impacted_tests(str(tmp_path), PLAN_DATA, INTENT_DATA)
    assert impacted.test_paths == ("tests/test_pricing.py", "tests/test_tax.py")


def test_missing_touch_set_paths_resolve_nothing(tmp_path: Path) -> None:
    _seeded_repo(tmp_path)
    impacted = discover_impacted_tests(str(tmp_path), {"touch_set": ["src/ghost.py"]}, {"scope": ["src/ghost.py"]})
    assert not impacted.has_targeted_tests()
    assert impacted.pytest_command() == FULL_SUITE_COMMAND


def test_empty_touch_set_falls_back_to_full_suite(tmp_path: Path) -> None:
    _seeded_repo(tmp_path)
    impacted = discover_impacted_tests(str(tmp_path), {}, {})
    assert not impacted.has_targeted_tests()
    assert impacted.pytest_command() == FULL_SUITE_COMMAND


def test_cap_exceeded_falls_back_to_full_suite(tmp_path: Path) -> None:
    _seeded_repo(tmp_path)
    impacted = discover_impacted_tests(str(tmp_path), PLAN_DATA, INTENT_DATA, max_paths=1)
    assert not impacted.has_targeted_tests()
    assert impacted.pytest_command() == FULL_SUITE_COMMAND


def test_prompt_appends_impacted_guidance(tmp_path: Path) -> None:
    _seeded_repo(tmp_path)
    inputs = ExecutionPromptInputs(PLAN_DATA, "plan body", INTENT_DATA)
    rendered = build_execution_prompt(str(tmp_path), "I-branch", inputs, "E-1")
    assert "Execute plan I-branch." in rendered
    assert "uv run pytest tests/test_pricing.py tests/test_tax.py" in rendered
    assert "`uv run task test`" in rendered


def test_prompt_without_impacted_tests_keeps_existing_output(tmp_path: Path) -> None:
    _seeded_repo(tmp_path)
    inputs = ExecutionPromptInputs({"touch_set": []}, "plan body", {"scope": []})
    rendered = build_execution_prompt(str(tmp_path), "I-branch", inputs, "E-1")
    intent_json = json.dumps({"scope": []}, indent=2)
    assert rendered == f"Execute plan I-branch.\n\nPlan content:\nplan body\n\nIntent data:\n{intent_json}"
    assert impacted_test_guidance(str(tmp_path), {}, {}) == ""


def test_impacted_guidance_renders_nothing_without_touch_set(tmp_path: Path) -> None:
    _seeded_repo(tmp_path)
    assert impacted_test_guidance(str(tmp_path), {"touch_set": ["docs/x.md"]}, {}) == ""


def _fake_completed(returncode: int, stdout: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["uv", "run", "pytest"], returncode, stdout=stdout, stderr="")


def _fake_run(monkeypatch, returncode: int, stdout: str, commands: list[list[str]]) -> None:
    def run(argv, cwd, limit):
        commands.append(list(argv))
        return _fake_completed(returncode, stdout)

    monkeypatch.setattr(executor_test_run, "run_in_process_group", run)


def _fake_full_suite(monkeypatch, stdout: str, returncode: int) -> None:
    def fake(workspace, runner=None, timeout=None):
        def run(argv, cwd, limit):
            return _fake_completed(returncode, stdout)

        return run_test_task(workspace, run, timeout=1)

    monkeypatch.setattr(executor_test_run, "run_test_task", fake)


def test_precheck_returns_none_without_targeted_tests(tmp_path: Path) -> None:
    assert run_impacted_precheck(str(tmp_path), ImpactedTests()) is None


def test_precheck_failure_fast_fails_before_full_suite(monkeypatch, tmp_path: Path) -> None:
    commands: list[list[str]] = []
    _fake_run(monkeypatch, 1, "1 failed, 2 passed in 3s", commands)
    _fake_full_suite(monkeypatch, "9999 passed in 600s", 0)
    fields = measure_executor_tests_with_impacted_precheck(
        str(tmp_path), _FakeRepo(), "success", ImpactedTests(("tests/test_pricing.py",))
    )
    assert commands == [["uv", "run", "pytest", "tests/test_pricing.py"]]
    assert fields["test_source"] == TEST_SOURCE_IMPACTED_PRECHECK
    assert fields["tests_passed"] == 2 and fields["tests_failed"] == 1
    assert fields["test_exit_code"] == 1


def test_precheck_pass_then_full_suite_still_runs(monkeypatch, tmp_path: Path) -> None:
    commands: list[list[str]] = []
    _fake_run(monkeypatch, 0, "5 passed in 2s", commands)
    _fake_full_suite(monkeypatch, "15000 passed in 600s", 0)
    fields = measure_executor_tests_with_impacted_precheck(
        str(tmp_path), _FakeRepo(), "success", ImpactedTests(("tests/test_pricing.py",))
    )
    assert commands == [["uv", "run", "pytest", "tests/test_pricing.py"]]
    assert fields["test_source"] == "stage_3"
    assert fields["tests_passed"] == 15000


def test_no_impacted_tests_goes_straight_to_full_suite(monkeypatch, tmp_path: Path) -> None:
    commands: list[list[str]] = []
    _fake_run(monkeypatch, 0, "5 passed in 2s", commands)
    _fake_full_suite(monkeypatch, "15000 passed in 600s", 0)
    fields = measure_executor_tests_with_impacted_precheck(str(tmp_path), _FakeRepo(), "success", ImpactedTests())
    assert commands == []
    assert fields["test_source"] == "stage_3"
    assert fields["tests_passed"] == 15000


def test_failed_execution_skips_precheck_and_full_suite(tmp_path: Path) -> None:
    fields = measure_executor_tests_with_impacted_precheck(
        str(tmp_path), _FakeRepo(), "failed", ImpactedTests(("tests/test_pricing.py",))
    )
    assert fields == {}
    assert measure_executor_tests(str(tmp_path), _FakeRepo(), "failed") == {}
