import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest
import uuid
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import MagicMock, patch

import pytest
from sandbox_executor import formatting
from sandbox_executor.budgets import DEFAULT_ENTROPY_BUDGET, BudgetBreach
from sandbox_executor.calibration_format import LINT_DOCS_PRETTIER, PRETTIER_PASSES
from sandbox_executor.decomposition_rule import (
    DECISION_DECOMPOSED,
    DECISION_EXECUTE,
    DECISION_OVER_BUDGET,
    DecompositionDecision,
    parse_sub_intent_list,
    should_decompose,
)
from sandbox_executor.entrypoint import planner
from sandbox_executor.ledger import read_merged_rows
from sandbox_executor.plan_attempt import PLAN_FAILURE_DETAIL_REL
from sandbox_executor.turns import TurnResult

from tests.leak_assertions import assert_no_fragment, make_gh_probe


@patch.dict("os.environ", {"HOLON_AGENT_KEY": "dummy"})
class TestPlanner(unittest.TestCase):
    def test_get_file_structure(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = pathlib.Path(tmp_dir)
            (tmp_path / "dir1").mkdir()
            (tmp_path / "dir1" / "file1.py").write_text("print('hello')")
            (tmp_path / "dir2").mkdir()
            (tmp_path / ".git").mkdir()
            (tmp_path / "dir1" / ".hidden").write_text("hidden")

            structure = planner.get_file_structure(str(tmp_path))
            self.assertIn("dir1/", structure)
            self.assertIn("file1.py", structure)
            self.assertNotIn(".git", structure)
            self.assertNotIn(".hidden", structure)

    def test_parse_metrics(self):
        content = """
# Plan

| metric              | value                 |
|---------------------|-----------------------|
| p_success_pred      | 0.85                  |
| entropy_pred        | 2.1                   |
| impact_pred         | 1.0                   |
| cost_pred           | 0.4                   |
| learning_value_pred | 3.5                   |
| ev_pred             | 4.2                   |
"""
        metrics = planner.parse_metrics(content)
        self.assertEqual(metrics.get("p_success"), 0.85)
        self.assertEqual(metrics.get("entropy"), 2.1)
        self.assertEqual(metrics.get("impact"), 1.0)
        self.assertEqual(metrics.get("cost"), 0.4)
        self.assertEqual(metrics.get("learning_value"), 3.5)

    def test_parse_metrics_prefers_overall_section_over_step_tables(self):
        content = """
# Plan

## Overall Plan Metrics

| metric              | value |
| ------------------- | ----- |
| p_success_pred      | 0.80  |
| entropy_pred        | 5.8   |
| impact_pred         | 85.0  |
| cost_pred           | 16.0  |
| learning_value_pred | 4.0   |
| ev_pred             | 52.26 |

### Strategy Rationale

Subsections of the overall section are still in scope.

## Proposed Steps

### Step 5

#### Metrics

| metric              | value |
| ------------------- | ----- |
| p_success_pred      | 0.9   |
| entropy_pred        | 0.4   |
| impact_pred         | 10.0  |
| cost_pred           | 2.0   |
| learning_value_pred | 1.0   |
| ev_pred             | 7.38  |
"""
        metrics = planner.parse_metrics(content)
        self.assertEqual(metrics.get("p_success"), 0.80)
        self.assertEqual(metrics.get("entropy"), 5.8)
        self.assertEqual(metrics.get("impact"), 85.0)
        self.assertEqual(metrics.get("cost"), 16.0)
        self.assertEqual(metrics.get("learning_value"), 4.0)
        self.assertEqual(metrics.get("ev"), 52.26)

    def test_parse_metrics_overall_section_at_end_of_document(self):
        content = """
# Plan

### Step 1 Metrics

| metric         | value |
| -------------- | ----- |
| impact_pred    | 3.0   |

## Overall Plan Metrics

| metric         | value |
| -------------- | ----- |
| impact_pred    | 42.0  |
"""
        metrics = planner.parse_metrics(content)
        self.assertEqual(metrics, {"impact": 42.0})

    def test_load_metrics_config(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            config = planner.load_metrics_config(tmp_dir)
            self.assertEqual(config["lambda"], 0.3)
            self.assertEqual(config["mu"], 0.5)

            metrics_dir = pathlib.Path(tmp_dir) / "holon-config" / "metrics"
            metrics_dir.mkdir(parents=True)
            ev_file = metrics_dir / "ev_config.json"
            ev_file.write_text(json.dumps({"lambda": 0.4, "mu": 0.6}))

            config2 = planner.load_metrics_config(tmp_dir)
            self.assertEqual(config2["lambda"], 0.4)
            self.assertEqual(config2["mu"], 0.6)

            ev_file.write_text("not valid json")
            config3 = planner.load_metrics_config(tmp_dir)
            self.assertEqual(config3["lambda"], 0.3)
            self.assertEqual(config3["mu"], 0.5)

            ev_file.write_text(json.dumps({"lambda": 0.2}))
            config4 = planner.load_metrics_config(tmp_dir)
            self.assertEqual(config4["lambda"], 0.2)
            self.assertEqual(config4["mu"], 0.5)

            ev_file.write_text(json.dumps({"lambda": "abc", "mu": 0.5}))
            config5 = planner.load_metrics_config(tmp_dir)
            self.assertEqual(config5["lambda"], 0.3)
            self.assertEqual(config5["mu"], 0.5)

            ev_file.write_text(json.dumps({"lambda": -1.0, "mu": 2.0}))
            config6 = planner.load_metrics_config(tmp_dir)
            self.assertEqual(config6["lambda"], 0.3)
            self.assertEqual(config6["mu"], 0.5)


VALID_PLAN = """# Plan for I-12345

- **Plan ID:** P-test

## Overall Plan Metrics

| metric              | value |
| ------------------- | ----- |
| p_success_pred      | 0.8   |
| entropy_pred        | 2.5   |
| impact_pred         | 10.0  |
| cost_pred           | 0.5   |
| learning_value_pred | 0.5   |
| ev_pred             | 6.0   |

### Strategy Rationale

The plan validates the artefact on disk before anything is committed, so a truncated final message cannot lose work.

## Step 1: Add the validator

- **Step Type:** IMPLEMENTATION
- **Implementation:** add a validator module, wire it into the planner entrypoint and cover it with tests that use a
  temporary workspace and a scripted fake agent rather than any real runner process.

| metric         | value |
| -------------- | ----- |
| p_success_pred | 0.9   |
| entropy_pred   | 1.0   |

## Step 2: Document the behaviour

- **Step Type:** DOCUMENTATION
- **Implementation:** describe the incremental write protocol and the stdout fallback warning in the sandbox docs.
"""

PARTIAL_PLAN = VALID_PLAN.replace(
    "### Strategy Rationale\n\nThe plan validates the artefact on disk before anything is committed, "
    "so a truncated final message cannot lose work.\n\n",
    "",
)

REAL_WHICH = shutil.which

INTENT = {
    "branch": "I-12345",
    "intent_id": "I-12345",
    "description": "Test description",
    "goal": "Test goal",
    "entropy_budget": "15.0",
}


class _PlannerHarness:
    def __init__(self, testcase, agent_turns, model="gemini", env=None, build_cmd=None, intent=None, template=None):  # noqa: PLR0913
        self.testcase = testcase
        self.intent = INTENT if intent is None else intent
        self.template = template or "Template {intent_json} {plan_id} {safe_model}"
        self.build_cmd = build_cmd or (lambda model, pf, inf, prompt: ["pi", "-p", "--model", model, prompt])
        self.agent_turns = list(agent_turns)
        self.model = model
        self.env = env or {}
        self.git_cmds = []
        self.turn_prompts = []
        self.exit_code = None
        self.stdout = ""
        self.stderr = ""
        self.converge_side_effect = None
        self.prettier_check = lambda _text: True
        self.prettier_write_returncode = 0
        self.npx_path = "/usr/bin/npx"
        self.prettier_calls = []

    def _which(self, name):
        return self.npx_path if name == "npx" else REAL_WHICH(name)

    def _repository_prettier(self, mode, plan_rel, repo_dir):
        argv = [*LINT_DOCS_PRETTIER, mode, plan_rel]
        self.prettier_calls.append((mode, plan_rel, repo_dir))
        if mode == "--write":
            if self.prettier_write_returncode == 0 and self.converge_side_effect is not None:
                self.converge_side_effect(plan_rel, repo_dir)
            return subprocess.CompletedProcess(argv, self.prettier_write_returncode, stdout="", stderr="[error] boom\n")
        passes = self.prettier_check(pathlib.Path(repo_dir, plan_rel).read_text(encoding="utf-8"))
        return subprocess.CompletedProcess(argv, 0 if passes else 1, stdout="" if passes else f"[warn] {plan_rel}\n")

    def _fake_run_cmd(self, args, cwd=None, env=None, check=True):
        self.git_cmds.append(list(args))
        result = MagicMock()
        result.returncode = 0
        result.stdout = ""
        result.stderr = ""
        return result

    def _fake_start_branch(self, repo, repo_dir, base_branch, new_branch):
        # why: the host already fetched the base, so the branch is created locally from it
        self.git_cmds.append(["git", "checkout", "-B", new_branch, base_branch])
        self.branch_args = (repo_dir, base_branch, new_branch)

    def _seed_workspace(self):
        ledger = pathlib.Path(self.repo_dir) / "holon-knowledge" / "ledger"
        ledger.mkdir(parents=True, exist_ok=True)
        (ledger / "intents.jsonl").write_text(json.dumps(self.intent) + "\n")
        prompts = pathlib.Path(self.repo_dir) / "holon-config" / "prompts"
        prompts.mkdir(parents=True, exist_ok=True)
        (prompts / "planner.template.md").write_text(self.template)

    def _fake_run_turn(self, cmd, **kwargs):
        self.turn_prompts.append(cmd[-1])
        self.testcase.assertTrue(self.agent_turns, "planner ran more agent turns than scripted")
        return self.agent_turns.pop(0)(cmd, kwargs["watch_path"])

    def run(self):
        runner = MagicMock()
        runner.get_version.return_value = "1.0.0"
        runner.build_cmd.side_effect = self.build_cmd
        self.runner = runner
        self.tmp = tempfile.TemporaryDirectory()
        self.repo_dir = self.tmp.name
        self._seed_workspace()
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.dict(os.environ, {"HOLON_TARGET_WORKTREE": self.repo_dir, **self.env}),
            patch("sys.argv", ["planner.py", "I-12345/_", "pi-agent", self.model]),
            patch.object(planner, "get_workspace_dir", return_value=self.repo_dir),
            patch.object(planner, "start_branch_from_host_fetch", side_effect=self._fake_start_branch),
            patch.object(planner, "get_runner", return_value=runner),
            patch.object(planner, "run_cmd", side_effect=self._fake_run_cmd),
            patch.object(planner, "run_turn", side_effect=self._fake_run_turn),
            patch.object(formatting, "_repository_prettier", side_effect=self._repository_prettier),
            patch.object(formatting.shutil, "which", side_effect=self._which),
            patch("sandbox_executor.flow.stage_conflicts.check_and_resolve_stage_conflicts"),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            try:
                planner.main()
                self.exit_code = 0
            except SystemExit as exc:
                self.exit_code = exc.code
        self.stdout, self.stderr = out.getvalue(), err.getvalue()
        return self

    def ledger_lines(self, name):
        return read_merged_rows(str(pathlib.Path(self.repo_dir) / "holon-knowledge" / "ledger" / name))

    def committed(self):
        n = len(planner.PLANNER_GIT_IDENTITY)
        return any(
            cmd[:n] == list(planner.PLANNER_GIT_IDENTITY) and cmd[n : n + 1] == ["commit"] for cmd in self.git_cmds
        )

    def cleanup(self):
        self.tmp.cleanup()


ALIGNED_STEP_TABLE = (
    "| metric         | value |\n| -------------- | ----- |\n| p_success_pred | 0.9   |\n| entropy_pred   | 1.0   |\n"
)
MISALIGNED_STEP_TABLE = "| metric | value |\n|---|---|\n| p_success_pred | 0.9 |\n| entropy_pred | 1.0 |\n"
MISALIGNED_TABLE_PLAN = VALID_PLAN.replace(ALIGNED_STEP_TABLE, MISALIGNED_STEP_TABLE, 1)


def align_step_table(plan_rel, repo_dir):
    path = pathlib.Path(repo_dir) / plan_rel
    aligned = path.read_text(encoding="utf-8").replace(MISALIGNED_STEP_TABLE, ALIGNED_STEP_TABLE)
    path.write_text(aligned, encoding="utf-8")


def passes_repository_prettier_table_check(text):
    return MISALIGNED_STEP_TABLE not in text and ALIGNED_STEP_TABLE in text


REMOTE_GIT_VERBS = {"clone", "fetch", "pull", "push", "ls-remote"}


def remote_git_cmds(cmds):
    return [cmd for cmd in cmds if cmd[:1] == ["git"] and REMOTE_GIT_VERBS & set(cmd[1:3])]


def write_file(content, returncode=0, stdout="", breach=None):
    def turn(cmd, watch_path):
        if content is not None:
            with open(watch_path, "w", encoding="utf-8") as f:
                f.write(content)
        return TurnResult(returncode=returncode, stdout=stdout, breach=breach, stop_reason=None)

    return turn


def write_file_in_git_repo(content):
    def turn(cmd, watch_path):
        subprocess.run(["git", "init", "-q", str(pathlib.Path(watch_path).parents[2])], check=True)
        return write_file(content)(cmd, watch_path)

    return turn


def append_file(content, returncode=0):
    def turn(cmd, watch_path):
        with open(watch_path, "a", encoding="utf-8") as f:
            f.write(content)
        return TurnResult(returncode=returncode)

    return turn


API_ERROR_LINE = (
    'API Error: 400 {"type":"error","error":{"type":"invalid_request_error","message":"system.2.cache_control.ttl: '
    "a ttl='1h' cache_control block must not come after a ttl='5m' cache_control block\"}}"
)


def stdout_only(stdout, returncode=0):
    return lambda cmd, watch_path: TurnResult(returncode=returncode, stdout=stdout)


@patch.dict("os.environ", {"HOLON_AGENT_KEY": "dummy"})
class TestPlannerMain(unittest.TestCase):
    def test_partial_fixture_lacks_only_the_rationale(self):
        self.assertNotEqual(PARTIAL_PLAN, VALID_PLAN)
        self.assertIn("## Step 1", PARTIAL_PLAN)

    def harness(self, turns, **kwargs):
        h = _PlannerHarness(self, turns, **kwargs).run()
        self.addCleanup(h.cleanup)
        return h

    def test_valid_plan_file_is_committed_with_its_metrics(self):
        h = self.harness([write_file(VALID_PLAN)])
        self.assertEqual(h.exit_code, 0, h.stderr)
        entries = h.ledger_lines("plans.jsonl")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["p_success"], 0.8)
        self.assertEqual(entries[0]["entropy"], 2.5)
        self.assertTrue(h.committed())
        self.assertEqual(h.branch_args, (h.repo_dir, "I-12345/_", h.branch_args[2]))
        self.assertTrue(h.branch_args[2].startswith("I-12345/"))
        self.assertEqual(remote_git_cmds(h.git_cmds), [])
        self.assertRegex(h.stdout, r"plan: ok \(\d+\.\d min / 35 min\)")

    def test_plan_row_persists_the_budget_shown_to_the_agent(self):
        intent = {**INTENT, "entropy_budget": 16.0}
        h = self.harness([write_file(VALID_PLAN)], intent=intent, template="Budget is {budget_from_intent}.")
        self.assertEqual(h.exit_code, 0, h.stderr)
        self.assertIn("Budget is 16.0.", h.turn_prompts[0])
        self.assertEqual(h.ledger_lines("plans.jsonl")[0]["entropy_budget"], 16.0)

    def test_missing_intent_budget_uses_the_shared_default(self):
        intent = {k: v for k, v in INTENT.items() if k != "entropy_budget"}
        h = self.harness([write_file(VALID_PLAN)], intent=intent, template="Budget is {budget_from_intent}.")
        self.assertEqual(h.exit_code, 0, h.stderr)
        self.assertIn(f"Budget is {DEFAULT_ENTROPY_BUDGET}.", h.turn_prompts[0])
        self.assertEqual(h.ledger_lines("plans.jsonl")[0]["entropy_budget"], DEFAULT_ENTROPY_BUDGET)

    def test_invalid_intent_budget_shows_and_persists_the_shared_default(self):
        for budget in (None, -1, "lots"):
            with self.subTest(budget=budget):
                intent = {**INTENT, "entropy_budget": budget}
                h = self.harness([write_file(VALID_PLAN)], intent=intent, template="Budget is {budget_from_intent}.")
                self.assertEqual(h.exit_code, 0, h.stderr)
                self.assertIn(f"Budget is {DEFAULT_ENTROPY_BUDGET}.", h.turn_prompts[0])
                self.assertEqual(h.ledger_lines("plans.jsonl")[0]["entropy_budget"], DEFAULT_ENTROPY_BUDGET)

    def test_integer_intent_budget_is_shown_as_the_resolved_float(self):
        intent = {**INTENT, "entropy_budget": 7}
        h = self.harness([write_file(VALID_PLAN)], intent=intent, template="Budget is {budget_from_intent}.")
        self.assertEqual(h.exit_code, 0, h.stderr)
        self.assertIn("Budget is 7.0.", h.turn_prompts[0])
        self.assertEqual(h.ledger_lines("plans.jsonl")[0]["entropy_budget"], 7.0)

    def test_replan_feedback_reaches_the_prompt_but_never_the_row(self):
        feedback = "The previous plan has entropy 12.6, above the entropy budget 5."
        h = self.harness(
            [write_file(VALID_PLAN)],
            intent={**INTENT, "entropy_budget": 5.0},
            env={"HOLON_REPLAN_FEEDBACK": feedback},
        )
        self.assertEqual(h.exit_code, 0, h.stderr)
        self.assertIn("## Re-plan request", h.turn_prompts[0])
        self.assertIn(feedback, h.turn_prompts[0])
        self.assertIn("entropy budget of 5.0", h.turn_prompts[0])
        row = h.ledger_lines("plans.jsonl")[0]
        self.assertNotIn("replan_feedback", row)
        self.assertNotIn(feedback, json.dumps(row))
        self.assertNotIn(feedback, json.dumps(h.ledger_lines("intents.jsonl")))

    def test_replan_feedback_reaches_the_temporary_intent_file(self):
        feedback = "The previous plan has entropy 12.6, above the entropy budget 5."
        h = self.harness([write_file(VALID_PLAN)], env={"HOLON_REPLAN_FEEDBACK": feedback})
        self.assertEqual(h.exit_code, 0, h.stderr)
        intent_metadata = h.turn_prompts[0].split("Intent metadata:\n", 1)[1]
        self.assertIn(json.dumps({"replan_feedback": feedback})[1:-1], intent_metadata)

    def test_replan_paragraph_names_the_feedback_the_budget_and_the_sub_intent_heading(self):
        self.assertEqual(
            planner.build_replan_paragraph("Entropy 12.6 is above the budget 5.", 5.0),
            "\n\n## Re-plan request\n\n"
            "Entropy 12.6 is above the budget 5.\n\n"
            "Write a smaller plan whose overall entropy_pred is at or below the entropy budget of 5.0. Only if the "
            "request above offers a sub-intent list and the work cannot fit, add a level-2 heading "
            "'## Sub-intent list' followed by one bullet per concrete child intent.\n",
        )

    def test_unique_temp_file_closes_its_descriptor(self):
        opened = []
        original = planner.tempfile.mkstemp

        def spy(**kwargs):
            fd, path = original(**kwargs)
            opened.append(fd)
            return fd, path

        with patch.object(planner.tempfile, "mkstemp", side_effect=spy):
            path = planner._unique_temp_file("plan_prompt-1-", ".md")
        self.addCleanup(os.remove, path)
        self.assertEqual(len(opened), 1)
        with self.assertRaises(OSError):
            os.fstat(opened[0])

    def test_ephemeral_credentials_are_cleaned_up_after_the_turn(self):
        for turns in ([write_file(VALID_PLAN)], []):
            with self.subTest(turns=len(turns)):
                # why: with no scripted turn the agent turn raises; the credentials must still be removed
                h = self.harness(turns)
                h.runner.cleanup_ephemeral_credentials.assert_called_once_with()

    def test_temp_file_removed_during_the_run_is_not_an_error(self):
        def build_cmd(model, prompt_file, intent_file, prompt):
            os.remove(prompt_file)
            return ["pi", "-p", "--model", model, prompt]

        h = self.harness([write_file(VALID_PLAN)], build_cmd=build_cmd)
        self.assertEqual(h.exit_code, 0, h.stderr)

    def test_whitespace_only_replan_feedback_is_ignored(self):
        h = self.harness([write_file(VALID_PLAN)], env={"HOLON_REPLAN_FEEDBACK": " \n\t "})
        self.assertEqual(h.exit_code, 0, h.stderr)
        self.assertNotIn("## Re-plan request", h.turn_prompts[0])
        self.assertNotIn("replan_feedback", h.turn_prompts[0])

    def test_plans_started_in_the_same_second_use_distinct_temp_files(self):
        paths = []

        def build_cmd(model, prompt_file, intent_file, prompt):
            paths.append((prompt_file, intent_file))
            self.assertTrue(os.path.exists(prompt_file) and os.path.exists(intent_file))
            return ["pi", "-p", "--model", model, prompt]

        with patch.object(planner, "time", MagicMock(time=MagicMock(return_value=1792992691.0))):
            first = self.harness([write_file(VALID_PLAN)], build_cmd=build_cmd)
            second = self.harness([write_file(VALID_PLAN)], build_cmd=build_cmd)
        self.assertEqual((first.exit_code, second.exit_code), (0, 0), first.stderr + second.stderr)
        self.assertEqual(len(paths), 2)
        self.assertEqual(len({p for pair in paths for p in pair}), 4)
        for prompt_file, intent_file in paths:
            self.assertIn("plan_prompt-1792992691-", os.path.basename(prompt_file))
            self.assertIn("intent-1792992691-", os.path.basename(intent_file))
            self.assertFalse(os.path.exists(prompt_file) or os.path.exists(intent_file))

    def test_temp_files_are_removed_when_writing_the_prompt_raises(self):
        # why: both temp files exist before the prompt is written, so a failure while writing it leaks neither
        for target in ("get_file_structure", "build_replan_paragraph"):
            with self.subTest(target=target):
                created = self._temp_files_left_when_raising(target)
                self.assertEqual(len(created), 2)
                self.assertFalse(any(os.path.exists(path) for path in created), created)

    def test_prompt_temp_file_is_removed_when_creating_the_intent_temp_file_raises(self):
        # why: mkstemp can fail on the later intent temp file (ENOSPC, inode exhaustion) after the prompt one exists
        original = planner._unique_temp_file
        created = []

        def record(prefix, suffix):
            if created:
                raise OSError(28, "No space left on device")
            created.append(original(prefix, suffix))
            return created[-1]

        h = _PlannerHarness(self, [])
        with (
            patch.object(planner, "_unique_temp_file", side_effect=record),
            self.assertRaisesRegex(OSError, "No space left on device"),
        ):
            h.run()
        h.tmp.cleanup()
        self.assertEqual(len(created), 1)
        self.assertFalse(os.path.exists(created[0]), created)

    def _temp_files_left_when_raising(self, target):
        original = planner._unique_temp_file
        created = []

        def record(prefix, suffix):
            created.append(original(prefix, suffix))
            return created[-1]

        h = _PlannerHarness(self, [], env={"HOLON_REPLAN_FEEDBACK": "Entropy 12.6 is above the budget."})
        with (
            patch.object(planner, "_unique_temp_file", side_effect=record),
            patch.object(planner, target, side_effect=RuntimeError("boom")),
            self.assertRaisesRegex(RuntimeError, "boom"),
        ):
            h.run()
        h.tmp.cleanup()
        return created

    def test_prompt_requires_incremental_file_writes(self):
        h = self.harness([write_file(VALID_PLAN)])
        prompt = h.turn_prompts[0]
        self.assertIn("WRITE PROTOCOL", prompt)
        self.assertIn("plans/I-12345/P-", prompt)
        self.assertNotIn("Output the complete markdown plan directly", prompt)

    def test_truncated_final_message_after_valid_plan_file_still_commits(self):
        truncated = '{"type":"message_end","stopReason":"length"}'
        turn = write_file(VALID_PLAN, returncode=1, stdout=truncated)

        def truncating_turn(cmd, watch_path):
            result = turn(cmd, watch_path)
            result.stop_reason = "length"
            return result

        h = self.harness([truncating_turn])
        self.assertEqual(h.exit_code, 0, h.stderr)
        self.assertEqual(len(h.ledger_lines("plans.jsonl")), 1)
        self.assertTrue(h.committed())
        self.assertIn("treating the exit status as informational", h.stdout)

    def test_no_file_and_empty_stdout_fails_metrics_validation(self):
        h = self.harness([stdout_only("")])
        self.assertEqual(h.exit_code, 1)
        self.assertIn("metrics validation failed", h.stderr)
        self.assertEqual(h.ledger_lines("plans.jsonl"), [])
        self.assertFalse(h.committed())

    def test_agent_failure_without_output_fails_fast(self):
        h = self.harness([stdout_only("", returncode=1)])
        self.assertEqual(h.exit_code, 1)
        self.assertFalse(h.committed())

    def test_conversational_stdout_fails_validation(self):
        h = self.harness([stdout_only("I will search for files in the repository to locate safety.md and files.")])
        self.assertEqual(h.exit_code, 1)
        self.assertIn("metrics validation failed", h.stderr)
        self.assertEqual(h.ledger_lines("plans.jsonl"), [])

    def test_step_table_before_overall_section_does_not_reach_the_ledger(self):
        # why: the gate and the plans.jsonl row both read `## Overall Plan Metrics`
        step_first = VALID_PLAN.replace(
            "## Overall Plan Metrics",
            "## Step 0: Survey\n\n| metric | value |\n| --- | --- |\n| p_success_pred | 0.1 |\n"
            "| entropy_pred | 9.0 |\n| impact_pred | 1.0 |\n| cost_pred | 7.0 |\n| learning_value_pred | 0.2 |\n\n"
            "## Overall Plan Metrics",
            1,
        )
        self.assertNotEqual(step_first, VALID_PLAN)
        h = self.harness([write_file(step_first)])
        self.assertEqual(h.exit_code, 0, h.stderr)
        rows = h.ledger_lines("plans.jsonl")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(
            (row["p_success"], row["entropy"], row["impact"], row["cost"], row["learning_value"]),
            (0.8, 2.5, 10.0, 0.5, 0.5),
        )

    def test_missing_overall_metric_is_not_back_filled(self):
        without_cost = VALID_PLAN.replace("| cost_pred           | 0.5   |\n", "")
        self.assertNotEqual(without_cost, VALID_PLAN)
        h = self.harness([write_file(without_cost), append_file("")])
        self.assertEqual(h.exit_code, 1)
        self.assertIn("metrics validation failed", h.stderr)
        self.assertIn("cost", h.stderr.split("metrics validation failed")[1])
        self.assertEqual(h.ledger_lines("plans.jsonl"), [])

    def test_missing_ev_row_is_recomputed_not_failed(self):
        # why: EV is recomputed from the five inputs, so the ev_pred row is optional
        without_ev = VALID_PLAN.replace("| ev_pred             | 6.0   |\n", "")
        self.assertNotEqual(without_ev, VALID_PLAN)
        h = self.harness([write_file(without_ev)])
        self.assertEqual(h.exit_code, 0, h.stderr)
        self.assertEqual(len(h.turn_prompts), 1)
        rows = h.ledger_lines("plans.jsonl")
        self.assertEqual(len(rows), 1)
        self.assertIsInstance(rows[0]["ev"], float)

    def test_partial_plan_triggers_one_targeted_reprompt(self):
        rest = "\n### Strategy Rationale\n\nAppended by the follow-up turn.\n"
        h = self.harness([write_file(PARTIAL_PLAN), append_file(rest)])
        self.assertEqual(h.exit_code, 0, h.stderr)
        self.assertEqual(len(h.turn_prompts), 2)
        reprompt = h.turn_prompts[1].split("Intent metadata:")[-1]
        self.assertIn("Strategy Rationale", reprompt)
        self.assertNotIn("Overall Plan Metrics", reprompt)
        self.assertNotIn("## Step", reprompt)
        self.assertEqual(len(h.ledger_lines("plans.jsonl")), 1)

    def test_stdout_fallback_logs_warning(self):
        h = self.harness([stdout_only(f"Here is the plan:\n```markdown\n{VALID_PLAN}\n```\n")])
        self.assertEqual(h.exit_code, 0, h.stderr)
        self.assertIn("WARNING: agent did not write plans/I-12345/P-", h.stderr)
        self.assertIn("falling back", h.stderr)
        self.assertEqual(len(h.ledger_lines("plans.jsonl")), 1)

    def test_model_code_is_carried_in_branch(self):
        test_cases = [
            ("gemini-3.8-flash-medium", "G3.8FM"),
            ("claude-sonnet-5-5", "CS5.5"),
            ("anthropic/claude-opus-5-5", "CO5.5"),
            ("gemini/3.5-flash (Medium) [Special]*?", "3.5F"),
            ("gemini..3.5", "G"),
            ("a" * 63 + "-extra", "AE"),
        ]
        for model_name, expected_code in test_cases:
            with self.subTest(model_name=model_name):
                h = self.harness([write_file(VALID_PLAN)], model=model_name)
                checkout_cmds = [" ".join(c) for c in h.git_cmds if c[:3] == ["git", "checkout", "-B"]]
                self.assertTrue(checkout_cmds, f"No 'git checkout -B' command found in: {h.git_cmds}")
                self.assertRegex(checkout_cmds[0], rf"I-12345/P-\d+-PIA-{re.escape(expected_code)}/_")

    def test_a_model_name_with_no_derivable_code_fails_clearly(self):
        h = self.harness([write_file(VALID_PLAN)], model="*?($")
        self.assertEqual(h.exit_code, 1)
        self.assertIn("empty model code", h.stderr)

    def test_converges_prettier_on_plan_file(self):
        h = self.harness([write_file(VALID_PLAN)])
        self.assertEqual([mode for mode, _, _ in h.prettier_calls], ["--write", "--check"])
        self.assertEqual(len({plan_rel for _, plan_rel, _ in h.prettier_calls}), 1)
        plan_rel = h.prettier_calls[0][1]
        self.assertTrue(plan_rel.startswith("plans/I-12345/P-") and plan_rel.endswith(".md"))
        self.assertEqual({repo_dir for _, _, repo_dir in h.prettier_calls}, {h.repo_dir})

    def test_misaligned_table_is_committed_prettier_clean(self):
        h = _PlannerHarness(self, [write_file(MISALIGNED_TABLE_PLAN)])
        h.converge_side_effect = align_step_table
        h.prettier_check = passes_repository_prettier_table_check
        h.run()
        self.addCleanup(h.cleanup)
        self.assertEqual(h.exit_code, 0, h.stderr)
        self.assertTrue(h.committed())
        row, plan_content = self.committed_plan(h)
        self.assertTrue(passes_repository_prettier_table_check(plan_content))
        self.assertEqual(h.prettier_calls[-1], ("--check", row["plan_file"], h.repo_dir))

    def test_prettier_failure_stops_stage_2_with_a_named_cause(self):
        failures = {
            "npx missing": ("npx_path", None, "npx is not on PATH"),
            "write fails": ("prettier_write_returncode", 2, "write exited 2"),
            "check never passes": ("prettier_check", lambda _text: False, "check exited 1"),
        }
        for label, (attribute, value, reason) in failures.items():
            with self.subTest(label):
                h = _PlannerHarness(self, [write_file_in_git_repo(VALID_PLAN)])
                setattr(h, attribute, value)
                h.run()
                self.addCleanup(h.cleanup)
                self.assertEqual(h.exit_code, 1)
                self.assertIn("failed the repository Prettier check", h.stderr)
                self.assertIn(reason, h.stderr)
                detail = (pathlib.Path(h.repo_dir) / PLAN_FAILURE_DETAIL_REL).read_text()
                self.assertIn("failed the repository Prettier check", detail)
                self.assertEqual(h.ledger_lines("plans.jsonl"), [])
                self.assertFalse(h.committed())
                self.assertEqual(list((pathlib.Path(h.repo_dir) / "plans").rglob("P-*.md")), [])

    def test_prettier_check_retries_up_to_the_bounded_passes(self):
        h = _PlannerHarness(self, [write_file(VALID_PLAN)])
        h.prettier_check = lambda _text: False
        h.run()
        self.addCleanup(h.cleanup)
        self.assertEqual(h.exit_code, 1)
        self.assertEqual(len(h.prettier_calls), 2 * PRETTIER_PASSES)

    def committed_plan(self, h):
        row = h.ledger_lines("plans.jsonl")[0]
        return row, (pathlib.Path(h.repo_dir) / row["plan_file"]).read_text(encoding="utf-8")

    def test_in_budget_plan_row_records_the_execute_decision(self):
        h = self.harness([write_file(VALID_PLAN)])
        self.assertEqual(h.exit_code, 0, h.stderr)
        row, _ = self.committed_plan(h)
        self.assertEqual(row["decomposition_decision"], DECISION_EXECUTE)
        self.assertNotIn("sub_intents", row)
        self.assertEqual((row["entropy"], row["entropy_budget"]), (2.5, 15.0))

    def test_listed_plan_row_records_the_sub_intent_list_of_the_committed_file(self):
        listed = VALID_PLAN + "\n## Sub-intent list\n\n- Add the validator module\n- Document the write protocol\n"
        h = self.harness([write_file(listed)])
        self.assertEqual(h.exit_code, 0, h.stderr)
        row, plan_content = self.committed_plan(h)
        self.assertEqual(row["decomposition_decision"], DECISION_DECOMPOSED)
        self.assertEqual(row["sub_intents"], parse_sub_intent_list(plan_content))
        self.assertEqual(
            [item["slug"] for item in row["sub_intents"]], ["add-the-validator-module", "document-the-write-protocol"]
        )
        self.assertEqual(DecompositionDecision.from_plan_row(row), should_decompose(row, plan_content, INTENT))

    def test_plan_row_records_the_list_after_prettier_rewrites_the_plan(self):
        # why: Prettier runs before the ledger append, so the recorded list is parsed from the committed file
        listed = VALID_PLAN + "\n## Sub-intent list\n\n- Add the validator module\n"

        def rewrap(plan_rel, repo_dir):
            path = pathlib.Path(repo_dir) / plan_rel
            path.write_text(path.read_text().replace("- Add the validator module", "- Add the validator\n  module"))

        h = _PlannerHarness(self, [write_file(listed)])
        h.converge_side_effect = rewrap
        h.run()
        self.addCleanup(h.cleanup)
        self.assertEqual(h.exit_code, 0, h.stderr)
        row, plan_content = self.committed_plan(h)
        self.assertEqual(row["sub_intents"], parse_sub_intent_list(plan_content))
        self.assertEqual(row["sub_intents"][0]["description"], "Add the validator\nmodule")

    def test_over_budget_plan_without_a_list_is_still_recorded(self):
        h = self.harness([write_file(VALID_PLAN)], intent={**INTENT, "entropy_budget": 1.0})
        self.assertEqual(h.exit_code, 0, h.stderr)
        row, _ = self.committed_plan(h)
        self.assertEqual(row["decomposition_decision"], DECISION_OVER_BUDGET)
        self.assertNotIn("sub_intents", row)
        self.assertTrue(h.committed())

    def test_breach_then_successful_resume_commits_without_budget_record(self):
        stall = BudgetBreach("plan", "stall", 90, 91)
        rest = "\n### Strategy Rationale\n\nWritten by the resume turn.\n"
        h = self.harness([write_file(PARTIAL_PLAN, returncode=-15, breach=stall), append_file(rest)])
        self.assertEqual(h.exit_code, 0, h.stderr)
        self.assertIn("partial", h.turn_prompts[1])
        self.assertEqual(h.ledger_lines("executions.jsonl"), [])
        self.assertEqual(len(h.ledger_lines("plans.jsonl")), 1)

    def test_breach_and_failed_resume_records_one_budget_action_and_salvages(self):
        turn_breach = BudgetBreach("plan", "turn", 300, 300)
        partial = "# Plan for I-12345\n\n## Step 1: Partial\n\nCut off before the metrics table.\n"
        h = self.harness(
            [
                write_file(partial, returncode=-15, breach=turn_breach),
                write_file(None, returncode=-15, breach=turn_breach),
            ]
        )
        self.assertEqual(h.exit_code, 1)
        self.assertEqual(h.ledger_lines("plans.jsonl"), [])
        records = h.ledger_lines("executions.jsonl")
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertTrue(record["action_id"].startswith("ACT-BUDGET-"))
        self.assertEqual(record["entry_type"], "action")
        self.assertEqual(record["outcome"], "failure")
        self.assertEqual(record["stage"], "plan")
        self.assertEqual(record["budget_name"], "turn")
        self.assertEqual(record["budget_seconds"], 300)
        self.assertEqual(record["elapsed_seconds"], 300)
        # why: the partial plan and ledger record are committed together so neither is lost with the sandbox
        add_cmds = [c for c in h.git_cmds if c[:2] == ["git", "add"]]
        self.assertTrue(any("holon-knowledge/ledger/pending/executions" in c for c in add_cmds))
        self.assertTrue(any(any(arg.startswith("plans/I-12345/P-") for arg in c) for c in add_cmds))
        self.assertTrue(h.committed())
        self.assertIn("plan: failed", h.stdout)
        self.assertIn("resume did not recover", record["action"])

    def test_breach_without_stage_time_for_resume_names_no_resume(self):
        stage_breach = BudgetBreach("plan", "stage", 2100, 2100)
        partial = "# Plan for I-12345\n\n## Step 1: Partial\n\nCut off before the metrics table.\n"
        h = self.harness(
            [write_file(partial, returncode=-15, breach=stage_breach)],
            env={"HOLON_STAGE_BUDGET_SECONDS": "0.000001"},
        )
        self.assertEqual(h.exit_code, 1)
        records = h.ledger_lines("executions.jsonl")
        self.assertEqual(len(records), 1)
        self.assertIn("no stage time was left to resume", records[0]["action"])
        self.assertNotIn("resume did not recover", h.stderr)

    def test_api_error_fails_with_the_api_text_and_writes_no_plan(self):
        h = self.harness([stdout_only(API_ERROR_LINE, returncode=1)])
        self.assertEqual(h.exit_code, 1)
        self.assertIn("cache_control.ttl", h.stderr)
        self.assertIn("API call failed", h.stderr)
        self.assertNotIn("missing or non-numeric overall metrics", h.stderr)
        self.assertNotIn("WARNING: agent did not write", h.stderr)
        self.assertEqual(list((pathlib.Path(h.repo_dir) / "plans").rglob("P-*.md")), [])
        detail = (pathlib.Path(h.repo_dir) / PLAN_FAILURE_DETAIL_REL).read_text()
        self.assertIn("system.2.cache_control.ttl", detail)
        self.assertEqual(h.ledger_lines("plans.jsonl"), [])
        self.assertEqual(h.ledger_lines("executions.jsonl"), [])
        self.assertFalse(h.committed())

    def test_api_error_on_stderr_is_redacted_in_the_detail(self):
        secret = "sk-ant-api03-" + "A" * 40

        def turn(cmd, watch_path):
            return TurnResult(returncode=1, stderr=f"API Error: 401 bad key {secret}")

        h = self.harness([turn])
        self.assertEqual(h.exit_code, 1)
        detail = (pathlib.Path(h.repo_dir) / PLAN_FAILURE_DETAIL_REL).read_text()
        self.assertIn("API Error: 401", detail)
        self.assertNotIn(secret, detail + h.stderr)

    def test_partial_plan_then_api_error_leaves_no_untracked_plan_file(self):
        def partial_then_error(cmd, watch_path):
            repo = pathlib.Path(watch_path).parents[2]
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            pathlib.Path(watch_path).write_text("# Plan for I-12345\n\n## Step 1: Partial\n")
            return TurnResult(returncode=1, stdout=API_ERROR_LINE)

        h = self.harness([partial_then_error, stdout_only(API_ERROR_LINE, returncode=1)])
        self.assertEqual(h.exit_code, 1)
        self.assertIn("cache_control.ttl", h.stderr)
        status = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all", "--", "plans/"],
            cwd=h.repo_dir,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(status.stdout, "")
        self.assertFalse(h.committed())

    def test_valid_plan_quoting_an_api_error_is_still_committed(self):
        quoting = VALID_PLAN + f"\n## Incident\n\nThe agent printed:\n\n{API_ERROR_LINE}\n"
        h = self.harness([write_file(quoting, stdout=API_ERROR_LINE)])
        self.assertEqual(h.exit_code, 0, h.stderr)
        self.assertEqual(len(h.ledger_lines("plans.jsonl")), 1)
        self.assertTrue(h.committed())

    def test_stale_failure_detail_is_cleared_before_the_run(self):
        def turn(cmd, watch_path):
            self.assertFalse((pathlib.Path(watch_path).parents[2] / PLAN_FAILURE_DETAIL_REL).exists())
            return write_file(VALID_PLAN)(cmd, watch_path)

        h = _PlannerHarness(self, [turn])
        seed_workspace = h._seed_workspace

        def seed_with_stale_detail():
            seed_workspace()
            stale = pathlib.Path(h.repo_dir) / PLAN_FAILURE_DETAIL_REL
            stale.parent.mkdir(parents=True)
            stale.write_text("API Error: 500 from an earlier attempt")

        h._seed_workspace = seed_with_stale_detail
        h.run()
        self.addCleanup(h.cleanup)
        self.assertEqual(h.exit_code, 0, h.stderr)


@pytest.fixture
def clone_leak_env(monkeypatch):
    sample = make_gh_probe()
    for name in ("GH_TOKEN", "HOLON_AGENT_KEY", "HOLON_MITM_WEB_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", sample)
    url = f"https://x-access-token:{sample}@github.com/myorg/myrepo.git"
    argv = ["git", "clone", "--branch", "I-1792762862-x/_", "--single-branch", "--depth", "1", url, "."]
    failed = MagicMock(
        returncode=128,
        stdout=f"Cloning into '.' from {url}",
        stderr=f"fatal: unable to access '{url}/': The requested URL returned error: 403",
    )
    return sample, argv, failed


def test_run_cmd_clone_echo_and_failure_carry_no_token_fragment(clone_leak_env, capsys):
    sample, argv, failed = clone_leak_env
    with patch("subprocess.run", return_value=failed), pytest.raises(SystemExit):
        planner.run_cmd(argv, check=True)
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert_no_fragment(output, sample)
    assert "Running: git clone --branch I-1792762862-x/_ --single-branch" in output
    assert "github.com/myorg/myrepo.git" in output
    assert "returned error: 403" in output


def _fake_provider_value() -> str:
    # why: assembled at runtime so no provider-shaped literal is committed
    return "sk" + "-ant-" + "oat01-" + uuid.uuid4().hex + uuid.uuid4().hex


def test_agent_cmd_echo_masks_settings_json_before_truncation():
    value = _fake_provider_value()
    settings_blob = json.dumps({"env": {"CLAUDE_CODE_OAUTH_TOKEN": value}})
    argv = ["claude", "--model", "claude-opus-5-5", "--settings", settings_blob, "-p", "x" * 500]
    shown = planner.format_agent_cmd_for_display(argv)
    assert_no_fragment(shown, value)
    assert shown.startswith("claude --model claude-opus-5-5 --settings <redacted> -p ")
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in shown
    assert shown.endswith("x" * 100 + "...")


def test_agent_cmd_echo_masks_bare_provider_value_in_long_arg():
    value = _fake_provider_value()
    # why: the value straddles the 100-character clamp, the case a truncate-then-redact order leaks
    argv = ["pi", "-p", "a" * 90 + value]
    shown = planner.format_agent_cmd_for_display(argv)
    assert_no_fragment(shown, value)
    assert shown.startswith("pi -p " + "a" * 90)


@pytest.mark.parametrize("agent_fails", [False, True], ids=["agent_ok", "agent_fails_echoing_value"])
def test_planner_main_agent_echo_carries_no_settings_value(monkeypatch, agent_fails):
    value = _fake_provider_value()
    settings_blob = json.dumps({"env": {"CLAUDE_CODE_OAUTH_TOKEN": value}})
    # why: a failing agent writes no plan file and no stdout, which routes main() to the stdout/stderr dump
    turn = (
        (lambda cmd, watch_path: TurnResult(returncode=1, stdout="", stderr=f"auth rejected for {value}"))
        if agent_fails
        else write_file(VALID_PLAN)
    )
    h = _PlannerHarness(
        unittest.TestCase(),
        [turn],
        model="claude-opus-5-5",
        build_cmd=lambda model, pf, inf, prompt: ["claude", "--settings", settings_blob, "-p", prompt],
    ).run()
    try:
        combined = h.stdout + h.stderr
        assert "Running command: claude --settings " in combined
        if agent_fails:
            assert "Error: agent command failed or returned empty. code=1" in combined
        assert_no_fragment(combined, value)
    finally:
        h.cleanup()


def test_render_placeholders_plan_path() -> None:
    assert planner.render_placeholders("plans/{plan_id}.md", {"plan_id": "P-1793241058-a-b"}) == (
        "plans/P-1793241058-a-b.md"
    )


@pytest.mark.parametrize(("template", "expected"), [("x {plan_id y", "x P-1 y"), ("x {plan_id", "x P-1")])
def test_render_placeholders_unmatched_brace(template: str, expected: str) -> None:
    assert planner.render_placeholders(template, {"plan_id": "P-1"}) == expected


def test_render_placeholders_order_independent() -> None:
    values = {"plan_id": "P-1", "agent": "claude", "date": "2026-10-29"}
    template = "{plan_id} {plan_id {agent}/{date} plans/{plan_id}.md"
    forward = planner.render_placeholders(template, values)
    reverse = planner.render_placeholders(template, dict(reversed(list(values.items()))))
    assert forward == reverse == "P-1 P-1 claude/2026-10-29 plans/P-1.md"


def test_render_placeholders_inserts_values_literally() -> None:
    literal = "{agent} \\1 \\g<0> \\n {plan_id"
    rendered = planner.render_placeholders("[{description}] {agent}", {"description": literal, "agent": "claude"})
    assert rendered == f"[{literal}] claude"


def test_render_placeholders_leaves_unknown_and_prose_braces() -> None:
    template = "{plan_identifier} {unknown} {standard | elevated} {"
    assert planner.render_placeholders(template, {"plan_id": "P-1"}) == template
    assert planner.render_placeholders(template, {}) == template
