from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint.test_measurement import TestMeasurement, measure_command
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.review import local_tests
from sandbox_executor.flow.stages import codemod_executor
from sandbox_executor.flow.stages.execute import ExecuteStage
from sandbox_executor.flow.stages.plan_amend import AMENDMENT_IN_PLACE_KEY, InPlaceAmendment
from sandbox_executor.last_test_run import (
    KIND_CODEMOD,
    FailedTests,
    declared_suite_run_kind,
    forget_test_runs,
    last_failed_tests,
)

from tests.process_helpers import checked_git

PLAN = "I-1-x/P-2-claude-agent-claude-opus-5-5/_"
PLAN_PREFIX = PLAN.removesuffix("/_")
EXEC_BRANCH_RE = re.compile(rf"^{re.escape(PLAN_PREFIX)}/E-\d+-[^/]+/_$")
EXECUTE = "sandbox_executor.flow.stages.execute"


def _write(repo_dir: str, rel: str, content: str) -> None:
    path = Path(repo_dir) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def ok_gate(_repo_dir: str, _argv: tuple[str, ...]) -> int:
    return 0


def failing_gate(_repo_dir: str, _argv: tuple[str, ...]) -> int:
    return 1


@pytest.fixture(autouse=True)
def stub_codemod_test_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    passing = TestMeasurement(1.0, 2, 0, 0, 0, None, "")
    monkeypatch.setattr(local_tests, "run_measurement", lambda _workspace: passing)


@pytest.fixture
def repo_dir(tmp_path: Path) -> str:
    root = str(tmp_path)
    checked_git(root, "init", "-q")
    _write(root, "src/a.py", "import oldpkg\n\nvalue = oldpkg.thing\n")
    checked_git(root, "add", "--", ".")
    checked_git(root, "commit", "-q", "-m", "seed")
    checked_git(root, "checkout", "-q", "-b", PLAN)
    return root


def context_for(
    repo_dir: str, codemods: list[Any] | None = None, scope: tuple[str, ...] = ("src/a.py",)
) -> FlowContext:
    intent: dict[str, Any] = {"slug": "x", "scope": list(scope)}
    if codemods is not None:
        intent["codemods"] = codemods
    return FlowContext(
        repo_dir=repo_dir,
        plan_branch=PLAN,
        intent_data=intent,
        agent="claude-agent",
        model="claude-opus-5-5",
    )


def committed_ledger_rows(repo_dir: str, rel: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(repo_dir, rel).read_text(encoding="utf-8").splitlines()]


def committed_execution_row(repo_dir: str) -> dict[str, Any]:
    listed = checked_git(repo_dir, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
    ledger_files = [path for path in listed if path.startswith("holon-knowledge/ledger/") and path.endswith(".jsonl")]
    assert ledger_files, "no committed ledger file carries the execution row"
    (row,) = committed_ledger_rows(repo_dir, ledger_files[0])
    return row


def logged_test_runs(context: FlowContext) -> list[str]:
    return [line.split("] ", 1)[1] for line in context.logs if "codemod fast path test run" in line]


def committed_notes_rel(repo_dir: str) -> str:
    listed = checked_git(repo_dir, "ls-tree", "-r", "--name-only", "HEAD")
    return next(line for line in listed.splitlines() if line.startswith("executions/") and line.endswith(".md"))


class TestDeclaredCodemods:
    @pytest.mark.parametrize("declared", [None, [], "codemods", {}])
    def test_returns_empty_for_missing_or_invalid_declarations(self, declared):
        assert codemod_executor.declared_codemods({"codemods": declared}) == []

    def test_returns_the_declared_list_verbatim(self):
        codemods = [{"op": "delete_file", "path": "src/a.py"}]
        assert codemod_executor.declared_codemods({"codemods": codemods}) == codemods


class TestCodemodOperations:
    def test_delete_file_removes_the_target_on_a_new_execution_branch(self, repo_dir):
        context = context_for(repo_dir, [{"op": "delete_file", "path": "src/a.py"}])
        assert codemod_executor.run_codemod_execution(context, context.intent_data["codemods"], ok_gate) == 0
        assert not os.path.exists(os.path.join(repo_dir, "src/a.py"))
        assert EXEC_BRANCH_RE.match(checked_git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD"))
        assert any("0 LLM calls" in line for line in context.logs)

    def test_delete_file_is_idempotent_for_a_missing_file(self, repo_dir):
        context = context_for(repo_dir, [{"op": "delete_file", "path": "src/gone.py"}], scope=("src/gone.py",))
        assert codemod_executor.run_codemod_execution(context, context.intent_data["codemods"], ok_gate) == 0

    def test_replace_text_rewrites_every_occurrence(self, repo_dir):
        codemods = [{"op": "replace_text", "path": "src/a.py", "old": "oldpkg", "new": "newpkg"}]
        context = context_for(repo_dir, codemods)
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 0
        assert Path(repo_dir, "src/a.py").read_text(encoding="utf-8") == "import newpkg\n\nvalue = newpkg.thing\n"

    def test_replace_text_refuses_when_the_pattern_is_missing(self, repo_dir):
        codemods = [{"op": "replace_text", "path": "src/a.py", "old": "absent", "new": "x"}]
        context = context_for(repo_dir, codemods)
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 1
        assert Path(repo_dir, "src/a.py").read_text(encoding="utf-8") == "import oldpkg\n\nvalue = oldpkg.thing\n"
        assert any("no occurrence" in line for line in context.logs)

    def test_replace_import_rewrites_only_import_lines(self, repo_dir):
        _write(repo_dir, "src/a.py", "import oldpkg\nx = 'oldpkg in a string'\n")
        codemods = [{"op": "replace_import", "path": "src/a.py", "old": "oldpkg", "new": "newpkg"}]
        context = context_for(repo_dir, codemods)
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 0
        assert Path(repo_dir, "src/a.py").read_text(encoding="utf-8") == "import newpkg\nx = 'oldpkg in a string'\n"

    def test_replace_import_rewrites_the_from_module_position(self, repo_dir):
        _write(repo_dir, "src/a.py", "from oldpkg import thing\n")
        codemods = [{"op": "replace_import", "path": "src/a.py", "old": "oldpkg", "new": "newpkg"}]
        context = context_for(repo_dir, codemods)
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 0
        assert Path(repo_dir, "src/a.py").read_text(encoding="utf-8") == "from newpkg import thing\n"

    def test_replace_import_leaves_a_member_name_outside_module_position_alone(self, repo_dir):
        _write(repo_dir, "src/a.py", "from other import oldpkg\n")
        codemods = [{"op": "replace_import", "path": "src/a.py", "old": "oldpkg", "new": "newpkg"}]
        context = context_for(repo_dir, codemods)
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 1
        assert Path(repo_dir, "src/a.py").read_text(encoding="utf-8") == "from other import oldpkg\n"
        assert any("no import" in line for line in context.logs)

    def test_replace_import_inserts_the_new_value_verbatim(self, repo_dir):
        codemods = [{"op": "replace_import", "path": "src/a.py", "old": "oldpkg", "new": "new\\pkg"}]
        context = context_for(repo_dir, codemods)
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 0
        assert Path(repo_dir, "src/a.py").read_text(encoding="utf-8") == "import new\\pkg\n\nvalue = oldpkg.thing\n"

    def test_replace_import_refuses_without_a_matching_import(self, repo_dir):
        _write(repo_dir, "src/a.py", "x = 1\n")
        codemods = [{"op": "replace_import", "path": "src/a.py", "old": "oldpkg", "new": "newpkg"}]
        context = context_for(repo_dir, codemods)
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 1
        assert Path(repo_dir, "src/a.py").read_text(encoding="utf-8") == "x = 1\n"
        assert any("no import" in line for line in context.logs)

    def test_ruff_format_invokes_the_formatter_on_the_target(self, repo_dir, monkeypatch):
        calls: list[tuple[str, tuple[str, ...]]] = []
        monkeypatch.setattr(codemod_executor, "run_command", lambda repo, argv: calls.append((repo, argv)) or 0)
        codemods = [{"op": "ruff_format", "path": "src/a.py"}]
        context = context_for(repo_dir, codemods)
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 0
        assert (repo_dir, ("uv", "run", "ruff", "format", "src/a.py")) in calls

    def test_ruff_format_refuses_when_the_formatter_fails(self, repo_dir, monkeypatch):
        monkeypatch.setattr(codemod_executor, "run_command", lambda *_a: 1)
        codemods = [{"op": "ruff_format", "path": "src/a.py"}]
        context = context_for(repo_dir, codemods)
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 1
        assert Path(repo_dir, "src/a.py").read_text(encoding="utf-8") == "import oldpkg\n\nvalue = oldpkg.thing\n"
        assert any("ruff format failed" in line for line in context.logs)


class TestValidationRefusals:
    def test_unknown_op_is_refused_before_any_mutation(self, repo_dir):
        codemods = [{"op": "explode", "path": "src/a.py"}]
        context = context_for(repo_dir, codemods)
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 1
        assert Path(repo_dir, "src/a.py").read_text(encoding="utf-8").startswith("import oldpkg")
        assert checked_git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD") == PLAN
        assert any("unsupported codemod op" in line for line in context.logs)

    def test_missing_required_fields_are_refused(self, repo_dir):
        codemods = [{"op": "replace_text", "path": "src/a.py", "old": "oldpkg"}]
        context = context_for(repo_dir, codemods)
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 1
        assert any("needs string fields" in line for line in context.logs)

    def test_non_object_entries_are_refused(self, repo_dir):
        context = context_for(repo_dir, ["delete-file"])
        assert codemod_executor.run_codemod_execution(context, context.intent_data["codemods"], ok_gate) == 1
        assert any("JSON object" in line for line in context.logs)

    def test_out_of_touch_set_targets_are_refused(self, repo_dir):
        codemods = [{"op": "replace_text", "path": "src/a.py", "old": "oldpkg", "new": "newpkg"}]
        context = context_for(repo_dir, codemods, scope=("src/other.py",))
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 1
        assert Path(repo_dir, "src/a.py").read_text(encoding="utf-8").startswith("import oldpkg")
        assert any("outside the plan touch set" in line for line in context.logs)

    def test_missing_target_files_are_refused(self, repo_dir):
        codemods = [{"op": "replace_text", "path": "src/nope.py", "old": "a", "new": "b"}]
        context = context_for(repo_dir, codemods, scope=("src/nope.py",))
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 1
        assert any("do not exist" in line for line in context.logs)

    def test_parent_traversal_targets_are_refused_even_without_a_touch_set(self, repo_dir, tmp_path):
        outside = tmp_path / "outside.py"
        outside.write_text("keep\n", encoding="utf-8")
        codemods = [{"op": "replace_text", "path": "../outside.py", "old": "keep", "new": "gone"}]
        context = context_for(repo_dir, codemods, scope=())
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 1
        assert outside.read_text(encoding="utf-8") == "keep\n"
        assert any("escapes the target worktree" in line for line in context.logs)

    def test_absolute_targets_are_refused_even_without_a_touch_set(self, repo_dir, tmp_path):
        target = tmp_path / "abs.py"
        target.write_text("keep\n", encoding="utf-8")
        codemods = [{"op": "delete_file", "path": str(target)}]
        context = context_for(repo_dir, codemods, scope=())
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 1
        assert target.read_text(encoding="utf-8") == "keep\n"
        assert any("escapes the target worktree" in line for line in context.logs)
        assert checked_git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD") == PLAN


class TestExecutionArtifacts:
    def test_verification_failure_blocks_the_commit(self, repo_dir):
        codemods = [{"op": "replace_text", "path": "src/a.py", "old": "oldpkg", "new": "newpkg"}]
        context = context_for(repo_dir, codemods)
        assert codemod_executor.run_codemod_execution(context, codemods, failing_gate) == 1
        assert checked_git(repo_dir, "rev-list", "--count", "HEAD") == "1"
        assert any("verification gate" in line for line in context.logs)

    def test_lint_gate_failure_restores_the_plan_branch_and_worktree(self, repo_dir):
        codemods = [{"op": "replace_text", "path": "src/a.py", "old": "oldpkg", "new": "newpkg"}]
        context = context_for(repo_dir, codemods)
        assert codemod_executor.run_codemod_execution(context, codemods, failing_gate) == 1
        assert checked_git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD") == PLAN
        assert Path(repo_dir, "src/a.py").read_text(encoding="utf-8") == "import oldpkg\n\nvalue = oldpkg.thing\n"
        assert checked_git(repo_dir, "status", "--porcelain") == ""
        assert "E-" not in checked_git(repo_dir, "branch", "--list")

    def test_test_gate_failure_restores_the_plan_branch_and_worktree(self, repo_dir, monkeypatch):
        failing = TestMeasurement(0.0, 1, 1, 0, 1, None, "")
        monkeypatch.setattr(local_tests, "run_measurement", lambda _workspace: failing)
        codemods = [{"op": "replace_text", "path": "src/a.py", "old": "oldpkg", "new": "newpkg"}]
        context = context_for(repo_dir, codemods)
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 1
        assert checked_git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD") == PLAN
        assert Path(repo_dir, "src/a.py").read_text(encoding="utf-8") == "import oldpkg\n\nvalue = oldpkg.thing\n"
        assert checked_git(repo_dir, "status", "--porcelain") == ""
        assert "E-" not in checked_git(repo_dir, "branch", "--list")
        assert any("verification gate 'uv run task test' failed" in line for line in context.logs)

    def test_a_failing_test_gate_records_the_failed_tests_as_a_codemod_run(self, repo_dir, monkeypatch):
        kinds: list[str | None] = []

        def session(argv: list[str], *_args: object) -> subprocess.CompletedProcess[str]:
            kinds.append(declared_suite_run_kind())
            output = (
                "FAILED tests/test_a.py::test_x - assert 0\nERROR tests/test_b.py::test_y\n1 failed, 1 error in 0.1s"
            )
            return subprocess.CompletedProcess(argv, 1, output, "")

        measured = functools.partial(measure_command, ["uv", "run", "pytest"], limit=1.0, run=session)
        monkeypatch.setattr(local_tests, "run_measurement", measured)
        codemods = [{"op": "replace_text", "path": "src/a.py", "old": "oldpkg", "new": "newpkg"}]
        forget_test_runs()
        try:
            assert codemod_executor.run_codemod_execution(context_for(repo_dir, codemods), codemods, ok_gate) == 1
            assert last_failed_tests() == FailedTests(("tests/test_a.py::test_x", "tests/test_b.py::test_y"))
        finally:
            forget_test_runs()
        assert kinds == [KIND_CODEMOD]

    def test_a_failing_second_codemod_restores_every_earlier_edit(self, repo_dir):
        codemods = [
            {"op": "replace_text", "path": "src/a.py", "old": "oldpkg", "new": "newpkg"},
            {"op": "replace_text", "path": "src/a.py", "old": "absent", "new": "x"},
        ]
        context = context_for(repo_dir, codemods)
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 1
        assert checked_git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD") == PLAN
        assert Path(repo_dir, "src/a.py").read_text(encoding="utf-8") == "import oldpkg\n\nvalue = oldpkg.thing\n"
        assert checked_git(repo_dir, "status", "--porcelain") == ""
        assert "E-" not in checked_git(repo_dir, "branch", "--list")

    def test_a_non_utf8_target_restores_the_plan_branch_and_worktree(self, repo_dir):
        (Path(repo_dir) / "src/a.py").write_bytes(b"import oldpkg\nvalue = b'\xff'\n")
        checked_git(repo_dir, "add", "--", "src/a.py")
        checked_git(repo_dir, "commit", "-q", "-m", "non-utf-8 target")
        codemods = [{"op": "replace_text", "path": "src/a.py", "old": "oldpkg", "new": "newpkg"}]
        context = context_for(repo_dir, codemods)
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 1
        assert checked_git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD") == PLAN
        assert checked_git(repo_dir, "status", "--porcelain") == ""
        assert "E-" not in checked_git(repo_dir, "branch", "--list")
        assert any("could not finish" in line for line in context.logs)

    def test_commit_carries_the_report_and_a_success_ledger_row(self, repo_dir):
        codemods = [{"op": "replace_text", "path": "src/a.py", "old": "oldpkg", "new": "newpkg"}]
        context = context_for(repo_dir, codemods)
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 0
        listed = checked_git(repo_dir, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
        assert f"executions/{checked_git(repo_dir, 'rev-parse', '--abbrev-ref', 'HEAD').split('/')[-2]}.md" in listed
        row = committed_execution_row(repo_dir)
        assert row["status"] == "success"
        assert row["plan_branch"] == PLAN
        assert row["execution_id"] == checked_git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD").split("/")[-2]
        assert row["test_exit_code"] == 0
        assert row["test_pass_rate"] == 1.0
        assert row["tests_passed"] == 2
        assert row["tests_failed"] == 0
        notes = Path(repo_dir, committed_notes_rel(repo_dir)).read_text(encoding="utf-8")
        assert "test_pass_rate 1.000 (2 passed, 0 failed, 0 errored)" in notes
        for heading in ("# Execution Record:", "## Summary", "## Steps Executed", "## Tests Run", "## Actual Metrics"):
            assert heading in notes

    @pytest.mark.parametrize(("targeted", "mode"), [(False, "full"), (True, "targeted")])
    def test_a_passing_test_gate_leaves_its_mode_and_seconds_in_the_row_and_in_one_log_line(
        self, repo_dir, monkeypatch, targeted, mode
    ):
        measured = TestMeasurement(1.0, 2, 0, 0, 0, None, "", mode=mode, seconds=4.56789)
        selections: list[dict[str, Any]] = []
        monkeypatch.setattr(
            local_tests, "run_measurement", lambda _workspace, **selection: selections.append(selection) or measured
        )
        codemods = [{"op": "replace_text", "path": "src/a.py", "old": "oldpkg", "new": "newpkg"}]
        context = context_for(repo_dir, codemods)
        context.targeted_execute_tests = targeted
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 0
        assert [sorted(selection) for selection in selections] == [["targeted"] if targeted else []]
        row = committed_execution_row(repo_dir)
        assert (row["test_mode"], row["test_seconds"]) == (mode, 4.568)
        assert logged_test_runs(context) == [
            f"Stage 3: codemod fast path test run: test_mode={mode}, test_seconds=4.568."
        ]

    def test_a_failing_test_gate_logs_its_run_and_records_an_additive_row_on_the_plan_branch(
        self, repo_dir, tmp_path, monkeypatch
    ):
        origin = str(tmp_path.parent / f"{tmp_path.name}-origin.git")
        checked_git(str(tmp_path.parent), "init", "-q", "--bare", origin)
        checked_git(repo_dir, "remote", "add", "origin", origin)
        checked_git(repo_dir, "push", "-q", "-u", "origin", PLAN)
        failing = TestMeasurement(0.5, 1, 1, 0, 1, None, "", mode="targeted", seconds=3.0)
        monkeypatch.setattr(local_tests, "run_measurement", lambda _workspace, **_selection: failing)
        codemods = [{"op": "replace_text", "path": "src/a.py", "old": "oldpkg", "new": "newpkg"}]
        context = context_for(repo_dir, codemods)
        context.targeted_execute_tests = True
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 1
        assert logged_test_runs(context) == [
            "Stage 3: codemod fast path test run: test_mode=targeted, test_seconds=3.000."
        ]
        assert checked_git(repo_dir, "status", "--porcelain") == ""
        assert "E-" not in checked_git(repo_dir, "branch", "--list")
        (row,) = [
            json.loads(line)
            for rel in checked_git(origin, "ls-tree", "-r", "--name-only", PLAN).splitlines()
            if rel.startswith("holon-knowledge/ledger/") and rel.endswith(".jsonl")
            for line in checked_git(origin, "show", f"{PLAN}:{rel}").splitlines()
        ]
        assert (row["action"], row["outcome"], row["target"]) == ("codemod_test_gate", "failure", PLAN)
        assert (row["test_mode"], row["test_seconds"], row["test_exit_code"]) == ("targeted", 3.0, 1)
        assert "verification gate 'uv run task test' failed" in row["error_context"]

    def test_a_failing_lint_gate_starts_no_test_and_logs_no_test_run(self, repo_dir, monkeypatch):
        started: list[str] = []
        monkeypatch.setattr(local_tests, "run_measurement", lambda workspace, **_selection: started.append(workspace))
        codemods = [{"op": "replace_text", "path": "src/a.py", "old": "oldpkg", "new": "newpkg"}]
        context = context_for(repo_dir, codemods)
        assert codemod_executor.run_codemod_execution(context, codemods, failing_gate) == 1
        assert started == []
        assert logged_test_runs(context) == []

    def test_a_test_gate_without_recorded_seconds_logs_that_the_seconds_are_not_measured(self, repo_dir):
        codemods = [{"op": "replace_text", "path": "src/a.py", "old": "oldpkg", "new": "newpkg"}]
        context = context_for(repo_dir, codemods)
        assert codemod_executor.run_codemod_execution(context, codemods, ok_gate) == 0
        assert logged_test_runs(context) == [
            "Stage 3: codemod fast path test run: test_mode=full, test_seconds=not measured."
        ]


class TestExecuteStageDelegation:
    def _stub_dispatch_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(f"{EXECUTE}.replan_feedback_env", lambda *_a: contextlib.nullcontext())
        monkeypatch.setattr(f"{EXECUTE}.consume_target_merge_notice", lambda *_a: "")
        monkeypatch.setattr(f"{EXECUTE}.hold_unrecorded_executions", lambda _c, _p, before: set(before))
        monkeypatch.setattr(f"{EXECUTE}._record_execution_before_push", lambda *_a: None)
        monkeypatch.setattr(f"{EXECUTE}.publish_new_child_branches", lambda *_a, **_k: None)
        monkeypatch.setattr(f"{EXECUTE}.remote_error", lambda *_a: None)
        monkeypatch.setattr(f"{EXECUTE}.rejected_push_recovery", lambda *_a: None)
        monkeypatch.setattr(f"{EXECUTE}.held_execution_failure", lambda *_a: None)
        monkeypatch.setattr(f"{EXECUTE}.rejected_push_failure", lambda *_a: None)
        monkeypatch.setattr(f"{EXECUTE}._local_executions_before_dispatch", lambda *_a: set())

    def test_declared_codemods_take_the_zero_llm_path(self, repo_dir, monkeypatch):
        self._stub_dispatch_environment(monkeypatch)
        calls: list[list[Any]] = []
        monkeypatch.setattr(
            codemod_executor, "run_codemod_execution", lambda context, codemods: calls.append(codemods) or 0
        )

        def refuse_llm(*_a, **_k):
            raise AssertionError("the LLM executor container must not be dispatched")

        monkeypatch.setattr(f"{EXECUTE}._dispatch_role", refuse_llm)
        codemods = [{"op": "delete_file", "path": "src/a.py"}]
        stage = ExecuteStage(context_for(repo_dir, codemods))
        assert stage.dispatch_executor() is None
        assert calls == [codemods]
        assert stage.state.exit_code == 0

    def test_intents_without_codemods_keep_the_llm_dispatch(self, repo_dir, monkeypatch):
        self._stub_dispatch_environment(monkeypatch)
        dispatched: list[str] = []
        monkeypatch.setattr(f"{EXECUTE}._dispatch_role", lambda _c, role, _args: dispatched.append(role) or 0)
        monkeypatch.setattr(
            codemod_executor,
            "run_codemod_execution",
            lambda *_a, **_k: pytest.fail("the codemod fast path must not run without declared codemods"),
        )
        stage = ExecuteStage(context_for(repo_dir))
        assert stage.dispatch_executor() is None
        assert dispatched == ["executor"]


CONTINUED = f"{PLAN_PREFIX}/E-3-claude-agent-claude-opus-5-5/_"
REWRITE = [{"op": "replace_text", "path": "src/a.py", "old": "oldpkg", "new": "newpkg"}]


@pytest.fixture
def continued_context(repo_dir: str, tmp_path_factory: pytest.TempPathFactory) -> FlowContext:
    origin = str(tmp_path_factory.mktemp("origin") / "origin.git")
    checked_git(repo_dir, "init", "-q", "--bare", origin)
    checked_git(repo_dir, "checkout", "-q", "-b", CONTINUED)
    _write(repo_dir, "src/b.py", "earlier = 'run'\n")
    checked_git(repo_dir, "add", "--", ".")
    checked_git(repo_dir, "commit", "-q", "-m", "earlier run")
    checked_git(repo_dir, "checkout", "-q", PLAN)
    checked_git(repo_dir, "remote", "add", "origin", origin)
    checked_git(repo_dir, "push", "-q", "origin", PLAN, CONTINUED)
    context = context_for(repo_dir, REWRITE)
    context.intent_branch = "I-1-x/_"
    context.intent_data[AMENDMENT_IN_PLACE_KEY] = InPlaceAmendment(("goal",), PLAN, 1, CONTINUED, 0).as_metadata()
    return context


def execution_heads(repo_dir: str) -> list[str]:
    heads = checked_git(repo_dir, "for-each-ref", "--format=%(refname:short)", f"refs/heads/{PLAN_PREFIX}/")
    return [head for head in heads.split() if "/E-" in head]


class TestContinuedExecutionBranch:
    def test_codemod_continues_recorded_execution_branch(self, continued_context):
        repo_dir = continued_context.target_worktree
        earlier_tip = checked_git(repo_dir, "rev-parse", CONTINUED)

        assert codemod_executor.run_codemod_execution(continued_context, REWRITE, ok_gate) == 0

        assert checked_git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD") == CONTINUED
        assert checked_git(repo_dir, "rev-parse", f"{CONTINUED}~1") == earlier_tip
        assert checked_git(repo_dir, "show", f"{CONTINUED}:src/a.py").startswith("import newpkg")
        assert execution_heads(repo_dir) == [CONTINUED]
        assert Path(repo_dir, "executions/E-3-claude-agent-claude-opus-5-5.md").is_file()

    def test_failed_codemod_resets_continued_branch_without_deleting(self, continued_context):
        repo_dir = continued_context.target_worktree
        earlier_tip = checked_git(repo_dir, "rev-parse", CONTINUED)

        assert codemod_executor.run_codemod_execution(continued_context, REWRITE, failing_gate) == 1

        assert execution_heads(repo_dir) == [CONTINUED]
        assert checked_git(repo_dir, "rev-parse", CONTINUED) == earlier_tip
        assert checked_git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD") == PLAN
        assert checked_git(repo_dir, "status", "--porcelain") == ""

    def test_codemod_merges_the_revised_plan_into_the_continued_branch(self, continued_context):
        repo_dir = continued_context.target_worktree
        _write(repo_dir, "plans/revised.md", "revised plan\n")
        checked_git(repo_dir, "add", "--", ".")
        checked_git(repo_dir, "commit", "-q", "-m", "revised plan")
        revised_plan = checked_git(repo_dir, "rev-parse", PLAN)

        assert codemod_executor.run_codemod_execution(continued_context, REWRITE, ok_gate) == 0

        merged = ["merge-base", "--is-ancestor", revised_plan, CONTINUED]
        assert checked_git(repo_dir, *merged) == ""
        assert checked_git(repo_dir, "show", f"{CONTINUED}:plans/revised.md") == "revised plan"

    def test_a_conflicting_revised_plan_is_refused_and_leaves_the_branch(self, continued_context):
        repo_dir = continued_context.target_worktree
        _write(repo_dir, "src/b.py", "revised = 'plan'\n")
        checked_git(repo_dir, "add", "--", ".")
        checked_git(repo_dir, "commit", "-q", "-m", "conflicting plan")
        earlier_tip = checked_git(repo_dir, "rev-parse", CONTINUED)

        assert codemod_executor.run_codemod_execution(continued_context, REWRITE, ok_gate) == 1

        assert checked_git(repo_dir, "rev-parse", CONTINUED) == earlier_tip
        assert checked_git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD") == PLAN
        assert checked_git(repo_dir, "status", "--porcelain") == ""
        assert any("does not merge into the existing execution branch" in line for line in continued_context.logs)

    def test_a_ledger_only_conflict_is_reconciled_and_the_codemod_continues(self, continued_context):
        repo_dir = continued_context.target_worktree
        ledger_rel = "holon-knowledge/ledger/reviews.jsonl"
        earlier_row = '{"id": "earlier", "created_at": "2026-01-01T00:00:00Z"}\n'
        plan_row = '{"id": "plan", "created_at": "2026-01-02T00:00:00Z"}\n'
        checked_git(repo_dir, "checkout", "-q", CONTINUED)
        _write(repo_dir, ledger_rel, earlier_row)
        checked_git(repo_dir, "add", "--", ".")
        checked_git(repo_dir, "commit", "-q", "-m", "earlier ledger row")
        checked_git(repo_dir, "push", "-q", "origin", CONTINUED)
        checked_git(repo_dir, "checkout", "-q", PLAN)
        _write(repo_dir, ledger_rel, plan_row)
        checked_git(repo_dir, "add", "--", ".")
        checked_git(repo_dir, "commit", "-q", "-m", "plan ledger row")
        revised_plan = checked_git(repo_dir, "rev-parse", PLAN)

        assert codemod_executor.run_codemod_execution(continued_context, REWRITE, ok_gate) == 0

        assert checked_git(repo_dir, "merge-base", "--is-ancestor", revised_plan, CONTINUED) == ""
        merged_rows = {
            row["id"]
            for row in map(json.loads, checked_git(repo_dir, "show", f"{CONTINUED}:{ledger_rel}").splitlines())
        }
        assert merged_rows == {"earlier", "plan"}
        assert checked_git(repo_dir, "show", f"{CONTINUED}:src/a.py").startswith("import newpkg")

    def test_codemod_appends_its_run_to_the_earlier_notes(self, continued_context):
        repo_dir = continued_context.target_worktree
        notes_rel = "executions/E-3-claude-agent-claude-opus-5-5.md"
        checked_git(repo_dir, "checkout", "-q", CONTINUED)
        _write(repo_dir, notes_rel, "# Execution Record: E-3-claude-agent-claude-opus-5-5\n\nearlier run\n")
        checked_git(repo_dir, "add", "--", ".")
        checked_git(repo_dir, "commit", "-q", "-m", "earlier notes")
        checked_git(repo_dir, "push", "-q", "origin", CONTINUED)
        checked_git(repo_dir, "checkout", "-q", PLAN)

        assert codemod_executor.run_codemod_execution(continued_context, REWRITE, ok_gate) == 0

        notes = checked_git(repo_dir, "show", f"{CONTINUED}:{notes_rel}")
        assert notes.startswith("# Execution Record: E-3-claude-agent-claude-opus-5-5\n\nearlier run\n")
        assert "## Amended Run: Codemod Fast Path" in notes
        assert "`replace_text` on `src/a.py`" in notes
