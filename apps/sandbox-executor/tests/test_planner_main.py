import json
import os
import pathlib
import re
import subprocess
import sys
from types import SimpleNamespace

import pytest
from sandbox_executor.budgets import DEFAULT_ENTROPY_BUDGET, BudgetBreach
from sandbox_executor.decomposition_rule import (
    DECISION_DECOMPOSED,
    DECISION_EXECUTE,
    DECISION_OVER_BUDGET,
    DecompositionDecision,
    parse_sub_intent_list,
    should_decompose,
)
from sandbox_executor.entrypoint import planner
from sandbox_executor.plan_attempt import PLAN_FAILURE_DETAIL_REL
from sandbox_executor.turns import TurnResult

from tests.test_planner import (
    API_ERROR_LINE,
    INTENT,
    PARTIAL_PLAN,
    VALID_PLAN,
    _PlannerHarness,
    append_file,
    remote_git_cmds,
    stdout_only,
    write_file,
)


@pytest.fixture
def make_harness():
    created = []

    def factory(turns, **kwargs):
        h = _PlannerHarness(None, turns, **kwargs)
        created.append(h)
        return h

    try:
        yield factory
    finally:
        for h in reversed(created):
            if hasattr(h, "tmp"):
                h.cleanup()


@pytest.fixture
def run_harness(make_harness):
    return lambda turns, **kwargs: make_harness(turns, **kwargs).run()


class TestPlannerMain:
    def test_partial_fixture_lacks_only_the_rationale(self):
        assert PARTIAL_PLAN != VALID_PLAN
        assert "## Step 1" in PARTIAL_PLAN

    def test_valid_plan_file_is_committed_with_its_metrics(self, run_harness):
        h = run_harness([write_file(VALID_PLAN)])
        assert h.exit_code == 0, h.stderr
        entries = h.ledger_lines("plans.jsonl")
        assert len(entries) == 1
        assert entries[0]["p_success"] == 0.8
        assert entries[0]["entropy"] == 2.5
        assert h.committed()
        assert h.branch_args == (h.repo_dir, "I-12345/_", h.branch_args[2])
        assert h.branch_args[2].startswith("I-12345/")
        assert remote_git_cmds(h.git_cmds) == []
        assert re.search(r"plan: ok \(\d+\.\d min / 35 min\)", h.stdout)

    @pytest.mark.parametrize(
        ("intent", "expected"),
        [
            pytest.param(
                {**INTENT, "entropy_budget": 16.0},
                16.0,
                id="plan_row_persists_the_budget_shown_to_the_agent",
            ),
            pytest.param(
                {k: v for k, v in INTENT.items() if k != "entropy_budget"},
                DEFAULT_ENTROPY_BUDGET,
                id="missing_intent_budget_uses_the_shared_default",
            ),
            *(
                pytest.param(
                    {**INTENT, "entropy_budget": budget},
                    DEFAULT_ENTROPY_BUDGET,
                    id=f"invalid_intent_budget_shows_and_persists_the_shared_default-{budget}",
                )
                for budget in (None, -1, "lots")
            ),
            pytest.param(
                {**INTENT, "entropy_budget": 7},
                7.0,
                id="integer_intent_budget_is_shown_as_the_resolved_float",
            ),
        ],
    )
    def test_resolved_intent_budget_is_shown_to_the_agent_and_persisted(self, run_harness, intent, expected):
        h = run_harness([write_file(VALID_PLAN)], intent=intent, template="Budget is {budget_from_intent}.")
        assert h.exit_code == 0, h.stderr
        assert f"Budget is {expected}." in h.turn_prompts[0]
        assert h.ledger_lines("plans.jsonl")[0]["entropy_budget"] == expected

    def test_replan_feedback_reaches_the_prompt_but_never_the_row(self, run_harness):
        feedback = "The previous plan has entropy 12.6, above the entropy budget 5."
        h = run_harness(
            [write_file(VALID_PLAN)],
            intent={**INTENT, "entropy_budget": 5.0},
            env={"HOLON_REPLAN_FEEDBACK": feedback},
        )
        assert h.exit_code == 0, h.stderr
        assert "## Re-plan request" in h.turn_prompts[0]
        assert feedback in h.turn_prompts[0]
        assert "entropy budget of 5.0" in h.turn_prompts[0]
        row = h.ledger_lines("plans.jsonl")[0]
        assert "replan_feedback" not in row
        assert feedback not in json.dumps(row)
        assert feedback not in json.dumps(h.ledger_lines("intents.jsonl"))

    def test_replan_feedback_reaches_the_temporary_intent_file(self, run_harness):
        feedback = "The previous plan has entropy 12.6, above the entropy budget 5."
        h = run_harness([write_file(VALID_PLAN)], env={"HOLON_REPLAN_FEEDBACK": feedback})
        assert h.exit_code == 0, h.stderr
        intent_metadata = h.turn_prompts[0].split("Intent metadata:\n", 1)[1]
        assert json.dumps({"replan_feedback": feedback})[1:-1] in intent_metadata

    def test_replan_paragraph_names_the_feedback_the_budget_and_the_sub_intent_heading(self):
        assert planner.build_replan_paragraph("Entropy 12.6 is above the budget 5.", 5.0) == (
            "\n\n## Re-plan request\n\n"
            "Entropy 12.6 is above the budget 5.\n\n"
            "Write a smaller plan whose overall entropy_pred is at or below the entropy budget of 5.0. Only if the "
            "request above offers a sub-intent list and the work cannot fit, add a level-2 heading "
            "'## Sub-intent list' followed by one bullet per concrete child intent.\n"
        )

    def test_unique_temp_file_closes_its_descriptor(self, monkeypatch):
        opened = []
        original = planner.tempfile.mkstemp

        def spy(**kwargs):
            fd, path = original(**kwargs)
            opened.append(fd)
            return fd, path

        monkeypatch.setattr(planner.tempfile, "mkstemp", spy)
        path = planner._unique_temp_file("plan_prompt-1-", ".md")
        try:
            assert len(opened) == 1
            with pytest.raises(OSError):
                os.fstat(opened[0])
        finally:
            os.remove(path)

    @pytest.mark.parametrize("turns", [[write_file(VALID_PLAN)], []], ids=["ok", "empty"])
    def test_ephemeral_credentials_are_cleaned_up_after_the_turn(self, run_harness, turns):
        # why: with no scripted turn the agent turn raises; the credentials must still be removed
        h = run_harness(turns)
        assert h.runner.cleanup_ephemeral_credentials.calls == [((), {})]

    def test_temp_file_removed_during_the_run_is_not_an_error(self, run_harness):
        def build_cmd(model, prompt_file, intent_file, prompt):
            os.remove(prompt_file)
            return ["pi", "-p", "--model", model, prompt]

        h = run_harness([write_file(VALID_PLAN)], build_cmd=build_cmd)
        assert h.exit_code == 0, h.stderr

    def test_whitespace_only_replan_feedback_is_ignored(self, run_harness):
        h = run_harness([write_file(VALID_PLAN)], env={"HOLON_REPLAN_FEEDBACK": " \n\t "})
        assert h.exit_code == 0, h.stderr
        assert "## Re-plan request" not in h.turn_prompts[0]
        assert "replan_feedback" not in h.turn_prompts[0]

    def test_plans_started_in_the_same_second_use_distinct_temp_files(self, run_harness, monkeypatch):
        paths = []

        def build_cmd(model, prompt_file, intent_file, prompt):
            paths.append((prompt_file, intent_file))
            assert os.path.exists(prompt_file) and os.path.exists(intent_file)
            return ["pi", "-p", "--model", model, prompt]

        monkeypatch.setattr(planner, "time", SimpleNamespace(time=lambda: 1792992691.0))
        first = run_harness([write_file(VALID_PLAN)], build_cmd=build_cmd)
        second = run_harness([write_file(VALID_PLAN)], build_cmd=build_cmd)
        assert (first.exit_code, second.exit_code) == (0, 0), first.stderr + second.stderr
        assert len(paths) == 2
        assert len({p for pair in paths for p in pair}) == 4
        for prompt_file, intent_file in paths:
            assert "plan_prompt-1792992691-" in os.path.basename(prompt_file)
            assert "intent-1792992691-" in os.path.basename(intent_file)
            assert not (os.path.exists(prompt_file) or os.path.exists(intent_file))

    @pytest.mark.parametrize("target", ["get_file_structure", "build_replan_paragraph"])
    def test_temp_files_are_removed_when_writing_the_prompt_raises(self, make_harness, monkeypatch, target):
        # why: both temp files exist before the prompt is written, so a failure while writing it leaks neither
        original = planner._unique_temp_file
        created = []

        def record(prefix, suffix):
            created.append(original(prefix, suffix))
            return created[-1]

        def fail(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(planner, "_unique_temp_file", record)
        monkeypatch.setattr(planner, target, fail)
        h = make_harness([], env={"HOLON_REPLAN_FEEDBACK": "Entropy 12.6 is above the budget."})
        with pytest.raises(RuntimeError, match="boom"):
            h.run()
        assert len(created) == 2
        assert not any(os.path.exists(path) for path in created), created

    def test_prompt_temp_file_is_removed_when_creating_the_intent_temp_file_raises(self, make_harness, monkeypatch):
        # why: mkstemp can fail on the later intent temp file (ENOSPC, inode exhaustion) after the prompt one exists
        original = planner._unique_temp_file
        created = []

        def record(prefix, suffix):
            if created:
                raise OSError(28, "No space left on device")
            created.append(original(prefix, suffix))
            return created[-1]

        monkeypatch.setattr(planner, "_unique_temp_file", record)
        h = make_harness([])
        with pytest.raises(OSError, match="No space left on device"):
            h.run()
        assert len(created) == 1
        assert not os.path.exists(created[0]), created

    def test_prompt_requires_incremental_file_writes(self, run_harness):
        h = run_harness([write_file(VALID_PLAN)])
        prompt = h.turn_prompts[0]
        assert "WRITE PROTOCOL" in prompt
        assert "plans/I-12345/P-" in prompt
        assert "Output the complete markdown plan directly" not in prompt

    def test_truncated_final_message_after_valid_plan_file_still_commits(self, run_harness):
        truncated = '{"type":"message_end","stopReason":"length"}'
        turn = write_file(VALID_PLAN, returncode=1, stdout=truncated)

        def truncating_turn(cmd, watch_path):
            result = turn(cmd, watch_path)
            result.stop_reason = "length"
            return result

        h = run_harness([truncating_turn])
        assert h.exit_code == 0, h.stderr
        assert len(h.ledger_lines("plans.jsonl")) == 1
        assert h.committed()
        assert "treating the exit status as informational" in h.stdout

    def test_no_file_and_empty_stdout_fails_metrics_validation(self, run_harness):
        h = run_harness([stdout_only("")])
        assert h.exit_code == 1
        assert "metrics validation failed" in h.stderr
        assert h.ledger_lines("plans.jsonl") == []
        assert not h.committed()

    def test_agent_failure_without_output_fails_fast(self, run_harness):
        h = run_harness([stdout_only("", returncode=1)])
        assert h.exit_code == 1
        assert not h.committed()

    def test_conversational_stdout_fails_validation(self, run_harness):
        h = run_harness([stdout_only("I will search for files in the repository to locate safety.md and files.")])
        assert h.exit_code == 1
        assert "metrics validation failed" in h.stderr
        assert h.ledger_lines("plans.jsonl") == []

    def test_step_table_before_overall_section_does_not_reach_the_ledger(self, run_harness):
        # why: the gate and the plans.jsonl row both read `## Overall Plan Metrics`
        step_first = VALID_PLAN.replace(
            "## Overall Plan Metrics",
            "## Step 0: Survey\n\n| metric | value |\n| --- | --- |\n| p_success_pred | 0.1 |\n"
            "| entropy_pred | 9.0 |\n| impact_pred | 1.0 |\n| cost_pred | 7.0 |\n| learning_value_pred | 0.2 |\n\n"
            "## Overall Plan Metrics",
            1,
        )
        assert step_first != VALID_PLAN
        h = run_harness([write_file(step_first)])
        assert h.exit_code == 0, h.stderr
        rows = h.ledger_lines("plans.jsonl")
        assert len(rows) == 1
        row = rows[0]
        actual = (row["p_success"], row["entropy"], row["impact"], row["cost"], row["learning_value"])
        assert actual == (0.8, 2.5, 10.0, 0.5, 0.5)

    def test_missing_overall_metric_is_not_back_filled(self, run_harness):
        without_cost = VALID_PLAN.replace("| cost_pred           | 0.5   |\n", "")
        assert without_cost != VALID_PLAN
        h = run_harness([write_file(without_cost), append_file("")])
        assert h.exit_code == 1
        assert "metrics validation failed" in h.stderr
        assert "cost" in h.stderr.split("metrics validation failed")[1]
        assert h.ledger_lines("plans.jsonl") == []

    def test_missing_ev_row_is_recomputed_not_failed(self, run_harness):
        # why: EV is recomputed from the five inputs, so the ev_pred row is optional
        without_ev = VALID_PLAN.replace("| ev_pred             | 6.0   |\n", "")
        assert without_ev != VALID_PLAN
        h = run_harness([write_file(without_ev)])
        assert h.exit_code == 0, h.stderr
        assert len(h.turn_prompts) == 1
        rows = h.ledger_lines("plans.jsonl")
        assert len(rows) == 1
        assert isinstance(rows[0]["ev"], float)

    def test_partial_plan_triggers_one_targeted_reprompt(self, run_harness):
        rest = "\n### Strategy Rationale\n\nAppended by the follow-up turn.\n"
        h = run_harness([write_file(PARTIAL_PLAN), append_file(rest)])
        assert h.exit_code == 0, h.stderr
        assert len(h.turn_prompts) == 2
        reprompt = h.turn_prompts[1].split("Intent metadata:")[-1]
        assert "Strategy Rationale" in reprompt
        assert "Overall Plan Metrics" not in reprompt
        assert "## Step" not in reprompt
        assert len(h.ledger_lines("plans.jsonl")) == 1

    def test_stdout_fallback_logs_warning(self, run_harness):
        h = run_harness([stdout_only(f"Here is the plan:\n```markdown\n{VALID_PLAN}\n```\n")])
        assert h.exit_code == 0, h.stderr
        assert "WARNING: agent did not write plans/I-12345/P-" in h.stderr
        assert "falling back" in h.stderr
        assert len(h.ledger_lines("plans.jsonl")) == 1

    @pytest.mark.parametrize(
        ("model_name", "expected_code"),
        [
            ("gemini-3.8-flash-medium", "G3.8FM"),
            ("claude-sonnet-5-5", "CS5.5"),
            ("anthropic/claude-opus-5-5", "CO5.5"),
            ("gemini/3.5-flash (Medium) [Special]*?", "3.5F"),
            ("gemini..3.5", "G"),
            ("a" * 63 + "-extra", "AE"),
        ],
    )
    def test_model_code_is_carried_in_branch(self, run_harness, model_name, expected_code):
        h = run_harness([write_file(VALID_PLAN)], model=model_name)
        checkout_cmds = [" ".join(c) for c in h.git_cmds if c[:3] == ["git", "checkout", "-B"]]
        assert checkout_cmds, f"No 'git checkout -B' command found in: {h.git_cmds}"
        assert re.search(rf"I-12345/P-\d+-PIA-{re.escape(expected_code)}/_", checkout_cmds[0])

    def test_a_model_name_with_no_derivable_code_fails_clearly(self, run_harness):
        h = run_harness([write_file(VALID_PLAN)], model="*?($")
        assert h.exit_code == 1
        assert "empty model code" in h.stderr

    def test_converges_prettier_on_plan_file(self, run_harness):
        h = run_harness([write_file(VALID_PLAN)])
        assert len(h.mock_prettier.calls) == 1
        plan_rel, repo_dir = h.mock_prettier.call_args[0]
        assert plan_rel.startswith("plans/I-12345/P-") and plan_rel.endswith(".md")
        assert repo_dir == h.repo_dir

    def test_in_budget_plan_row_records_the_execute_decision(self, run_harness):
        h = run_harness([write_file(VALID_PLAN)])
        assert h.exit_code == 0, h.stderr
        row, _ = h.committed_plan()
        assert row["decomposition_decision"] == DECISION_EXECUTE
        assert "sub_intents" not in row
        assert (row["entropy"], row["entropy_budget"]) == (2.5, 15.0)

    def test_listed_plan_row_records_the_sub_intent_list_of_the_committed_file(self, run_harness):
        listed = VALID_PLAN + "\n## Sub-intent list\n\n- Add the validator module\n- Document the write protocol\n"
        h = run_harness([write_file(listed)])
        assert h.exit_code == 0, h.stderr
        row, plan_content = h.committed_plan()
        assert row["decomposition_decision"] == DECISION_DECOMPOSED
        assert row["sub_intents"] == parse_sub_intent_list(plan_content)
        assert [item["slug"] for item in row["sub_intents"]] == [
            "add-the-validator-module",
            "document-the-write-protocol",
        ]
        assert DecompositionDecision.from_plan_row(row) == should_decompose(row, plan_content, INTENT)

    def test_plan_row_records_the_list_after_prettier_rewrites_the_plan(self, make_harness):
        # why: Prettier runs before the ledger append, so the recorded list is parsed from the committed file
        listed = VALID_PLAN + "\n## Sub-intent list\n\n- Add the validator module\n"

        def rewrap(plan_rel, repo_dir):
            path = pathlib.Path(repo_dir) / plan_rel
            path.write_text(path.read_text().replace("- Add the validator module", "- Add the validator\n  module"))
            return None

        h = make_harness([write_file(listed)])
        h.prettier_side_effect = rewrap
        h.run()
        assert h.exit_code == 0, h.stderr
        row, plan_content = h.committed_plan()
        assert row["sub_intents"] == parse_sub_intent_list(plan_content)
        assert row["sub_intents"][0]["description"] == "Add the validator\nmodule"

    def test_over_budget_plan_without_a_list_is_still_recorded(self, run_harness):
        h = run_harness([write_file(VALID_PLAN)], intent={**INTENT, "entropy_budget": 1.0})
        assert h.exit_code == 0, h.stderr
        row, _ = h.committed_plan()
        assert row["decomposition_decision"] == DECISION_OVER_BUDGET
        assert "sub_intents" not in row
        assert h.committed()

    def test_breach_then_successful_resume_commits_without_budget_record(self, run_harness):
        stall = BudgetBreach("plan", "stall", 90, 91)
        rest = "\n### Strategy Rationale\n\nWritten by the resume turn.\n"
        h = run_harness([write_file(PARTIAL_PLAN, returncode=-15, breach=stall), append_file(rest)])
        assert h.exit_code == 0, h.stderr
        assert "partial" in h.turn_prompts[1]
        assert h.ledger_lines("executions.jsonl") == []
        assert len(h.ledger_lines("plans.jsonl")) == 1

    def test_breach_and_failed_resume_records_one_budget_action_and_salvages(self, run_harness):
        turn_breach = BudgetBreach("plan", "turn", 300, 300)
        partial = "# Plan for I-12345\n\n## Step 1: Partial\n\nCut off before the metrics table.\n"
        h = run_harness(
            [
                write_file(partial, returncode=-15, breach=turn_breach),
                write_file(None, returncode=-15, breach=turn_breach),
            ]
        )
        assert h.exit_code == 1
        assert h.ledger_lines("plans.jsonl") == []
        records = h.ledger_lines("executions.jsonl")
        assert len(records) == 1
        record = records[0]
        assert record["action_id"].startswith("ACT-BUDGET-")
        fields = ("entry_type", "outcome", "stage", "budget_name", "budget_seconds", "elapsed_seconds")
        assert tuple(record[k] for k in fields) == ("action", "failure", "plan", "turn", 300, 300)
        # why: the partial plan and ledger record are committed together so neither is lost with the sandbox
        add_cmds = [c for c in h.git_cmds if c[:2] == ["git", "add"]]
        assert any("holon-knowledge/ledger/pending/executions" in c for c in add_cmds)
        assert any(any(arg.startswith("plans/I-12345/P-") for arg in c) for c in add_cmds)
        assert h.committed()
        assert "plan: failed" in h.stdout
        assert "resume did not recover" in record["action"]

    def test_breach_without_stage_time_for_resume_names_no_resume(self, run_harness):
        stage_breach = BudgetBreach("plan", "stage", 2100, 2100)
        partial = "# Plan for I-12345\n\n## Step 1: Partial\n\nCut off before the metrics table.\n"
        h = run_harness(
            [write_file(partial, returncode=-15, breach=stage_breach)],
            env={"HOLON_STAGE_BUDGET_SECONDS": "0.000001"},
        )
        assert h.exit_code == 1
        records = h.ledger_lines("executions.jsonl")
        assert len(records) == 1
        assert "no stage time was left to resume" in records[0]["action"]
        assert "resume did not recover" not in h.stderr

    def test_api_error_fails_with_the_api_text_and_writes_no_plan(self, run_harness):
        h = run_harness([stdout_only(API_ERROR_LINE, returncode=1)])
        assert h.exit_code == 1
        assert "cache_control.ttl" in h.stderr
        assert "API call failed" in h.stderr
        assert "missing or non-numeric overall metrics" not in h.stderr
        assert "WARNING: agent did not write" not in h.stderr
        assert list((pathlib.Path(h.repo_dir) / "plans").rglob("P-*.md")) == []
        detail = (pathlib.Path(h.repo_dir) / PLAN_FAILURE_DETAIL_REL).read_text()
        assert "system.2.cache_control.ttl" in detail
        assert h.ledger_lines("plans.jsonl") == []
        assert h.ledger_lines("executions.jsonl") == []
        assert not h.committed()

    def test_api_error_on_stderr_is_redacted_in_the_detail(self, run_harness):
        secret = "sk-ant-api03-" + "A" * 40

        failed_turn = TurnResult(returncode=1, stderr=f"API Error: 401 bad key {secret}")

        h = run_harness([lambda cmd, watch_path: failed_turn])
        assert h.exit_code == 1
        detail = (pathlib.Path(h.repo_dir) / PLAN_FAILURE_DETAIL_REL).read_text()
        assert "API Error: 401" in detail
        assert secret not in detail + h.stderr

    def test_partial_plan_then_api_error_leaves_no_untracked_plan_file(self, run_harness):
        def partial_then_error(cmd, watch_path):
            repo = pathlib.Path(watch_path).parents[2]
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            pathlib.Path(watch_path).write_text("# Plan for I-12345\n\n## Step 1: Partial\n")
            return TurnResult(returncode=1, stdout=API_ERROR_LINE)

        h = run_harness([partial_then_error, stdout_only(API_ERROR_LINE, returncode=1)])
        assert h.exit_code == 1
        assert "cache_control.ttl" in h.stderr
        status = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all", "--", "plans/"],
            cwd=h.repo_dir,
            capture_output=True,
            text=True,
            check=True,
        )
        assert status.stdout == ""
        assert not h.committed()

    def test_valid_plan_quoting_an_api_error_is_still_committed(self, run_harness):
        quoting = VALID_PLAN + f"\n## Incident\n\nThe agent printed:\n\n{API_ERROR_LINE}\n"
        h = run_harness([write_file(quoting, stdout=API_ERROR_LINE)])
        assert h.exit_code == 0, h.stderr
        assert len(h.ledger_lines("plans.jsonl")) == 1
        assert h.committed()

    def test_stale_failure_detail_is_cleared_before_the_run(self, make_harness):
        def turn(cmd, watch_path):
            assert not (pathlib.Path(watch_path).parents[2] / PLAN_FAILURE_DETAIL_REL).exists()
            return write_file(VALID_PLAN)(cmd, watch_path)

        h = make_harness([turn])
        seed_workspace = h._seed_workspace

        def seed_with_stale_detail():
            seed_workspace()
            stale = pathlib.Path(h.repo_dir) / PLAN_FAILURE_DETAIL_REL
            stale.parent.mkdir(parents=True)
            stale.write_text("API Error: 500 from an earlier attempt")

        h._seed_workspace = seed_with_stale_detail
        h.run()
        assert h.exit_code == 0, h.stderr


REVISED_BRANCH = "I-12345/P-2-CLA-CO5.5/_"
AMENDED_INTENT = {**INTENT, "amendment_in_place": {"amended_fields": ["acceptance_criteria"]}}


def _run_revising(harness, revised_branch):
    planner_main = planner.main

    def main_with_revise_token():
        sys.argv.append(f"--revise-plan={revised_branch}")
        planner_main()

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(planner, "main", main_with_revise_token)
        return harness.run()


class TestPlannerRevisesInPlace:
    def test_the_token_is_split_from_the_positional_arguments(self):
        argv = ["planner.py", "--revise-plan=I-1/P-1-CLA-CO5.5/_", "I-1/_", "agent", f"--revise-plan={REVISED_BRANCH}"]

        assert planner._split_revise_token(argv) == (["planner.py", "I-1/_", "agent"], REVISED_BRANCH)
        assert planner._split_revise_token(["planner.py", "I-1/_"]) == (["planner.py", "I-1/_"], None)

    def test_the_plan_is_written_on_the_named_branch_without_minting_an_id(self, make_harness):
        h = _run_revising(make_harness([write_file(VALID_PLAN)], intent=AMENDED_INTENT), REVISED_BRANCH)

        assert h.exit_code == 0, h.stderr
        assert h.branch_args == (h.repo_dir, REVISED_BRANCH, REVISED_BRANCH)
        assert not [cmd for cmd in h.git_cmds if "update-ref" in cmd]
        (row,) = h.ledger_lines("plans.jsonl")
        assert (row["plan_id"], row["intent_branch"]) == ("P-2-CLA-CO5.5", "I-12345/_")
        assert row["plan_file"] == "plans/I-12345/P-2-CLA-CO5.5.md"
        assert f"The intent was amended after the plan on '{REVISED_BRANCH}' was written." in h.turn_prompts[0]
        assert "Amended intent field(s): acceptance_criteria." in h.turn_prompts[0]
        assert f"Plan branch '{REVISED_BRANCH}' successfully created and committed." in h.stdout

    @pytest.mark.parametrize(
        "revised_branch",
        ["I-99999/P-2-CLA-CO5.5/_", "I-12345/P-two/_", "I-12345/_", "main"],
        ids=["other-intent", "malformed-id", "intent-branch", "base-branch"],
    )
    def test_a_token_outside_the_plan_branches_of_the_intent_is_refused(self, make_harness, revised_branch):
        h = _run_revising(make_harness([write_file(VALID_PLAN)]), revised_branch)

        assert h.exit_code == 1
        assert f"Error: '{revised_branch}' is not a plan branch of the intent 'I-12345/_'" in h.stderr
        assert (h.git_cmds, h.turn_prompts) == ([], [])
        assert not hasattr(h, "branch_args")

    def test_without_the_token_a_plan_id_is_minted_and_no_notice_is_written(self, run_harness):
        h = run_harness([write_file(VALID_PLAN)], intent=AMENDED_INTENT)

        assert h.exit_code == 0, h.stderr
        assert h.branch_args[1] == "I-12345/_" != h.branch_args[2]
        assert [cmd for cmd in h.git_cmds if "update-ref" in cmd]
        assert "The intent was amended" not in h.turn_prompts[0]


CRITERIA = [
    "The validator rejects a truncated plan.",
    "The write protocol is documented.",
    "A test covers the truncated plan.",
]
INTENT_WITH_CRITERIA = {**INTENT, "acceptance_criteria": CRITERIA}
OWNED_LIST = (
    "\n## Sub-intent list\n\n"
    "- Add the validator module\n  - Delivers: 1, 3, 7\n"
    "- Document the write protocol\n  - **Delivers:** 2\n"
    "- Tidy the help text\n"
)


class TestPlannerRecordsCriterionOwners:
    def test_the_prompt_numbers_the_criteria_beside_the_request_whatever_the_template_says(self, run_harness):
        h = run_harness([write_file(VALID_PLAN)], intent=INTENT_WITH_CRITERIA)

        assert h.exit_code == 0, h.stderr
        assert "sub-intent" not in h.template.lower()
        generated = h.turn_prompts[0].split("Intent metadata:")[0]
        numbered = "".join(f"{number}. {text}\n" for number, text in enumerate(CRITERIA, start=1))
        assert f"{numbered}\nOnly if this plan splits the work with a sub-intent list: " in generated
        assert "one indented nested bullet `Delivers:` with the comma-separated numbers" in generated

    def test_an_intent_without_criteria_gets_neither_the_numbered_list_nor_the_request(self, run_harness):
        h = run_harness([write_file(VALID_PLAN)])

        assert h.exit_code == 0, h.stderr
        assert "Delivers" not in h.turn_prompts[0]
        assert "Acceptance criteria of the intent" not in h.turn_prompts[0]

    def test_the_committed_row_stores_the_full_texts_each_part_delivers_and_warns_without_halting(self, run_harness):
        h = run_harness([write_file(VALID_PLAN + OWNED_LIST)], intent=INTENT_WITH_CRITERIA)

        assert h.exit_code == 0, h.stderr
        row, plan_content = h.committed_plan()
        written = parse_sub_intent_list(plan_content)
        validator, protocol, help_text = row["sub_intents"]
        assert row["decomposition_decision"] == DECISION_DECOMPOSED
        assert (validator["delivers"], protocol["delivers"]) == ([CRITERIA[0], CRITERIA[2]], [CRITERIA[1]])
        assert validator["description"] == f"Add the validator module\n- Delivers: {CRITERIA[0]}; {CRITERIA[2]}"
        assert protocol["description"] == f"Document the write protocol\n- Delivers: {CRITERIA[1]}"
        assert help_text == written[2] and "delivers" not in help_text
        assert [(item["slug"], item["goal"]) for item in row["sub_intents"]] == [
            (item["slug"], item["goal"]) for item in written
        ]
        assert "Warning: sub-intent 'add-the-validator-module': the Delivers entry '7' is not one number" in h.stderr
        assert "Warning: sub-intent 'tidy-the-help-text': no nested Delivers bullet names a criterion" in h.stderr
        assert "Delivers: 1, 3, 7" in plan_content and h.committed()

    def test_a_split_of_an_intent_without_criteria_is_recorded_as_written_and_names_no_owner(self, run_harness):
        h = run_harness([write_file(VALID_PLAN + OWNED_LIST)])

        assert h.exit_code == 0, h.stderr
        row, plan_content = h.committed_plan()
        assert row["sub_intents"] == parse_sub_intent_list(plan_content)
        assert "Delivers entry" not in h.stderr and "no nested Delivers bullet" not in h.stderr
