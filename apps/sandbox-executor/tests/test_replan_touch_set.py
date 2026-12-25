from __future__ import annotations

import json
from functools import partial

import pytest
from sandbox_executor.budgets import MAX_REPLAN_ATTEMPTS
from sandbox_executor.entrypoint import planner
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.stages.plan_scope_exclusion import _excluded_path_refusals
from sandbox_executor.flow.stages.touch_set_guard import (
    _excluded_change_replan_feedback,
    _resolve_effective_touch_set,
    touch_set_replan_feedback,
)
from sandbox_executor.intent_payload_rules import scope_path
from sandbox_executor.module_budget_guard import MODULE_BUDGET_CONFIG
from sandbox_executor.replan_touch_set import scope_files_to_keep, violated_files_in_feedback

from tests.test_planner import INTENT, VALID_PLAN, _PlannerHarness, write_file

PLAN_BRANCH = "I-12345/P-1-TST/_"
ENTROPY_FEEDBACK = (
    f"The previous plan '{PLAN_BRANCH}' has entropy 12.6, above the entropy budget 5.0, and lists no sub-intent list. "
    "Re-plan attempt 1 of 2: write a smaller plan within the budget, or add an explicit sub-intent list."
)
VIOLATION_PHRASE = "changed files outside its touch set"
MERGE_NOTICE = f"\n\n## Target branch merged\n\nThe target branch {VIOLATION_PHRASE}: src/merged.py. Re-plan attempt 9."
NOTE_PREFIX = "Note: recorded in the touch set the violated files the intent scope names:"
NO_FEEDBACK_ENV = {"HOLON_REPLAN_FEEDBACK": "", "HOLON_REPLAN_FEEDBACK_FILE": ""}


violation_feedback = partial(touch_set_replan_feedback, PLAN_BRANCH, attempt=1)


def plan_with_touch_set(tmp_path, *bullets):
    plan = tmp_path / "P-1.md"
    section = "".join(f"- `{bullet}`\n" for bullet in bullets)
    plan.write_text(f"# Plan\n\n## Touch Set\n\n{section}\n## Step 1: x\n", encoding="utf-8")
    return str(plan)


def rows(*paths):
    return {"touch_set": [{"path": path} for path in paths]}


def test_parser_round_trips_one_file():
    assert violated_files_in_feedback(violation_feedback(["src/a.py"])) == ["src/a.py"]


def test_parser_reads_the_files_in_front_of_the_scope_expansion_sentence():
    feedback = violation_feedback(["src/a.py", "docs/guide.md"])
    assert f"Re-plan attempt 1 of {MAX_REPLAN_ATTEMPTS}: the engine added these files to the intent's scope" in feedback
    assert violated_files_in_feedback(feedback) == ["src/a.py", "docs/guide.md"]


def test_parser_round_trips_several_files_in_order():
    files = ["src/b.py", "src/a.py", "docs/guide.md"]
    assert violated_files_in_feedback(violation_feedback(files)) == files


def test_parser_normalises_spaces_dot_prefixes_and_backslashes():
    feedback = violation_feedback([" src/a.py ", "./src/b.py", "src\\c.py"])
    assert violated_files_in_feedback(feedback) == ["src/a.py", "src/b.py", "src/c.py"]


def test_parser_ignores_text_after_the_formatter_output():
    assert violated_files_in_feedback(violation_feedback(["src/a.py", "src/b.py"]) + MERGE_NOTICE) == [
        "src/a.py",
        "src/b.py",
    ]


@pytest.mark.parametrize(
    "feedback",
    [
        "",
        ENTROPY_FEEDBACK,
        f"The execution {VIOLATION_PHRASE}: src/a.py, src/b.py",
        "Please write a smaller plan that lists src/a.py.",
    ],
    ids=["empty", "entropy", "start-phrase-only", "prose"],
)
def test_parser_returns_nothing_for_text_the_formatter_did_not_write(feedback):
    assert violated_files_in_feedback(feedback) == []


MARKED_SCOPE_ENTRIES = [
    "src/a.py",
    "src/a.py (new)",
    "new: src/a.py",
    "NEW:src/a.py",
    "./src/a.py",
    "  src/a.py (New) ",
]


@pytest.mark.parametrize("scope_entry", MARKED_SCOPE_ENTRIES)
def test_scope_filter_keeps_a_file_the_scope_names_in_any_marker_form(scope_entry):
    assert scope_files_to_keep([scope_entry], violation_feedback(["src/a.py"])) == ["src/a.py"]


@pytest.mark.parametrize("scope_entry", MARKED_SCOPE_ENTRIES)
def test_scope_filter_reads_scope_entries_as_the_intent_payload_rules_do(scope_entry):
    named_file = scope_path(scope_entry)
    assert named_file == "src/a.py"
    assert scope_files_to_keep([scope_entry], violation_feedback([named_file])) == [named_file]


def test_scope_filter_drops_a_file_outside_the_scope():
    assert scope_files_to_keep(["src/a.py"], violation_feedback(["src/other.py"])) == []


def test_scope_filter_keeps_feedback_order_without_duplicates():
    scope = ["src/a.py", "src/b.py (new)", "src/c.py"]
    feedback = violation_feedback(["src/c.py", "src/outside.py", "src/a.py", "src/c.py", "./src/a.py"])
    assert scope_files_to_keep(scope, feedback) == ["src/c.py", "src/a.py"]


@pytest.mark.parametrize("scope_entry", ["src/", "src", "src/*.py", "src/**", "**/a.py", "src/a.p?"])
def test_scope_filter_never_reads_a_directory_or_glob_entry_as_a_file(scope_entry):
    assert scope_files_to_keep([scope_entry], violation_feedback(["src/a.py"])) == []


@pytest.mark.parametrize("scope", [None, "src/a.py", {"src/a.py": True}, [None, 7, ["src/a.py"], {"path": "src/a.py"}]])
def test_scope_filter_returns_nothing_for_a_malformed_scope(scope):
    assert scope_files_to_keep(scope, violation_feedback(["src/a.py"])) == []


def test_scope_filter_returns_nothing_for_entropy_feedback():
    assert scope_files_to_keep(["src/a.py"], ENTROPY_FEEDBACK) == []


def test_field_records_a_violated_scope_file_the_section_omits(tmp_path, capsys):
    plan = plan_with_touch_set(tmp_path, "src/a.py")
    intent = {"scope": ["src/a.py", "src/b.py (new)"]}
    row = planner._touch_set_field(plan, intent, replan_feedback=violation_feedback(["src/b.py"]))
    assert row == rows("src/a.py", "src/b.py")
    err = capsys.readouterr().err
    assert NOTE_PREFIX in err and "src/b.py" in err


def test_field_keeps_the_symbols_of_the_section_entries(tmp_path):
    plan = tmp_path / "P-1.md"
    plan.write_text("## Touch Set\n\n- `src/a.py` symbols: run\n", encoding="utf-8")
    row = planner._touch_set_field(str(plan), {"scope": ["src/b.py"]}, replan_feedback=violation_feedback(["src/b.py"]))
    assert row == {"touch_set": [{"path": "src/a.py", "symbols": ["run"]}, {"path": "src/b.py"}]}


def test_field_is_unchanged_when_the_section_already_lists_the_file(tmp_path, capsys):
    plan = plan_with_touch_set(tmp_path, "src/a.py", "src/b.py")
    intent = {"scope": ["src/a.py", "src/b.py"]}
    row = planner._touch_set_field(plan, intent, replan_feedback=violation_feedback(["src/b.py"]))
    assert row == rows("src/a.py", "src/b.py")
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("covering_entry", ["src/", "src/*.py", "**/b.py"])
def test_field_adds_nothing_when_a_broad_entry_covers_the_file(tmp_path, capsys, covering_entry):
    plan = plan_with_touch_set(tmp_path, covering_entry)
    row = planner._touch_set_field(
        plan, {"scope": ["src/b.py", covering_entry]}, replan_feedback=violation_feedback(["src/b.py"])
    )
    assert row == rows(covering_entry)
    assert NOTE_PREFIX not in capsys.readouterr().err


def test_field_never_adds_a_violated_file_outside_the_scope(tmp_path, capsys):
    plan = plan_with_touch_set(tmp_path, "src/a.py")
    intent = {"scope": ["src/a.py", "src/"]}
    row = planner._touch_set_field(plan, intent, replan_feedback=violation_feedback(["src/outside.py", "docs/x.md"]))
    assert row == rows("src/a.py")
    assert capsys.readouterr().err == ""


def test_field_without_feedback_equals_the_two_argument_call(tmp_path, capsys):
    plan = plan_with_touch_set(tmp_path, "src/a.py")
    intent = {"scope": ["src/a.py", "src/b.py"]}
    first_plan_row = planner._touch_set_field(plan, intent)
    assert first_plan_row == rows("src/a.py")
    assert planner._touch_set_field(plan, intent, replan_feedback="") == first_plan_row
    assert capsys.readouterr().err == ""


def test_field_is_unchanged_by_entropy_feedback(tmp_path, capsys):
    plan = plan_with_touch_set(tmp_path, "src/a.py")
    intent = {"scope": ["src/a.py", "src/b.py"]}
    assert planner._touch_set_field(plan, intent, replan_feedback=ENTROPY_FEEDBACK) == rows("src/a.py")
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("intent", [None, {}, {"scope": None}, {"scope": "src/b.py"}])
def test_field_is_unchanged_without_a_usable_intent_scope(tmp_path, capsys, intent):
    plan = plan_with_touch_set(tmp_path, "src/a.py")
    assert planner._touch_set_field(plan, intent, replan_feedback=violation_feedback(["src/b.py"])) == rows("src/a.py")
    assert capsys.readouterr().err == ""


def test_field_without_the_section_still_records_null(tmp_path, capsys):
    plan = tmp_path / "P-1.md"
    plan.write_text("# Plan\n\n## Step 1: x\n", encoding="utf-8")
    row = planner._touch_set_field(str(plan), {"scope": ["src/b.py"]}, replan_feedback=violation_feedback(["src/b.py"]))
    assert row == {"touch_set": None}
    err = capsys.readouterr().err
    assert "no '## Touch Set' section" in err and NOTE_PREFIX not in err


def test_field_with_an_unreadable_plan_still_records_null(tmp_path, capsys):
    missing_plan = str(tmp_path / "missing.md")
    row = planner._touch_set_field(
        missing_plan, {"scope": ["src/b.py"]}, replan_feedback=violation_feedback(["src/b.py"])
    )
    assert row == {"touch_set": None}
    assert NOTE_PREFIX not in capsys.readouterr().err


def test_field_records_several_omitted_files_in_feedback_order_with_one_note(tmp_path, capsys):
    plan = plan_with_touch_set(tmp_path, "src/a.py")
    intent = {"scope": ["src/a.py", "src/b.py", "new: src/c.py", "src/d.py"]}
    feedback = violation_feedback(["src/d.py", "src/outside.py", "src/b.py", "src/a.py"])
    assert planner._touch_set_field(plan, intent, replan_feedback=feedback) == rows("src/a.py", "src/d.py", "src/b.py")
    note_lines = [line for line in capsys.readouterr().err.splitlines() if line.startswith(NOTE_PREFIX)]
    assert note_lines == [f"{NOTE_PREFIX} src/d.py, src/b.py"]


def test_field_records_a_file_into_an_empty_touch_set(tmp_path):
    plan = tmp_path / "P-1.md"
    plan.write_text("## Touch Set\n\n- none\n", encoding="utf-8")
    row = planner._touch_set_field(str(plan), {"scope": ["src/b.py"]}, replan_feedback=violation_feedback(["src/b.py"]))
    assert row == rows("src/b.py")


def test_field_never_adds_the_budget_configuration_without_authorisation(tmp_path, capsys):
    plan = plan_with_touch_set(tmp_path, "src/a.py")
    intent = {"scope": ["src/a.py", "src/b.py", MODULE_BUDGET_CONFIG]}
    feedback = violation_feedback([MODULE_BUDGET_CONFIG, "src/b.py"])
    assert planner._touch_set_field(plan, intent, replan_feedback=feedback) == rows("src/a.py", "src/b.py")
    assert MODULE_BUDGET_CONFIG not in capsys.readouterr().err


def test_field_prints_no_note_when_only_the_budget_configuration_is_refused(tmp_path, capsys):
    plan = plan_with_touch_set(tmp_path, "src/a.py")
    feedback = violation_feedback([MODULE_BUDGET_CONFIG])
    row = planner._touch_set_field(plan, {"scope": [MODULE_BUDGET_CONFIG]}, replan_feedback=feedback)
    assert row == rows("src/a.py")
    assert capsys.readouterr().err == ""


def test_field_adds_the_budget_configuration_when_the_intent_quotes_the_maintainer(tmp_path, capsys):
    plan = plan_with_touch_set(tmp_path, "src/a.py")
    intent = {"scope": [MODULE_BUDGET_CONFIG], "module_budget_change": "Maintainer: raise pipeline.py to 440 lines."}
    feedback = violation_feedback([MODULE_BUDGET_CONFIG])
    assert planner._touch_set_field(plan, intent, replan_feedback=feedback) == rows("src/a.py", MODULE_BUDGET_CONFIG)
    assert f"{NOTE_PREFIX} {MODULE_BUDGET_CONFIG}" in capsys.readouterr().err


def excluded_change_feedback(path: str) -> str:
    refusals = _excluded_path_refusals({"reserved": [path]}, [path])
    return _excluded_change_replan_feedback(PLAN_BRANCH, refusals, 1)


def test_parser_reads_no_file_from_the_excluded_change_feedback():
    feedback = excluded_change_feedback("lib/extra.py")
    assert "lib/extra.py matched the intent's reserved list; excluded by the intent" in feedback
    assert violated_files_in_feedback(feedback) == []


def test_field_never_adds_the_excluded_file_after_excluded_change_feedback(tmp_path, capsys):
    plan = plan_with_touch_set(tmp_path, "src/a.py")
    intent = {"scope": ["src/b.py"], "reserved": ["lib/extra.py"]}
    feedback = excluded_change_feedback("lib/extra.py")
    assert planner._touch_set_field(plan, intent, replan_feedback=feedback) == rows("src/a.py")
    assert capsys.readouterr().err == ""


PLAN_LISTING_ONE_FILE = VALID_PLAN + "\n## Touch Set\n\n- `src/a.py`\n"
INTENT_NAMING_TWO_FILES = {**INTENT, "scope": ["src/a.py", "src/b.py (new)"]}


@pytest.fixture
def recorded_plan_row(monkeypatch):
    monkeypatch.setenv("HOLON_AGENT_KEY", "dummy")
    harnesses = []

    def run_planner(env):
        harness = _PlannerHarness(None, [write_file(PLAN_LISTING_ONE_FILE)], intent=INTENT_NAMING_TWO_FILES, env=env)
        harnesses.append(harness)
        harness.run()
        assert harness.exit_code == 0, harness.stderr
        return harness.ledger_lines("plans.jsonl")[-1], harness.stderr

    try:
        yield run_planner
    finally:
        for harness in harnesses:
            if hasattr(harness, "tmp"):
                harness.cleanup()


def test_planner_records_the_violated_scope_file_in_the_plans_row(recorded_plan_row):
    feedback = violation_feedback(["src/b.py"]) + MERGE_NOTICE
    row, stderr = recorded_plan_row({"HOLON_REPLAN_FEEDBACK": feedback, "HOLON_REPLAN_FEEDBACK_FILE": ""})
    assert row["touch_set"] == [{"path": "src/a.py"}, {"path": "src/b.py"}]
    assert f"{NOTE_PREFIX} src/b.py" in stderr
    assert VIOLATION_PHRASE not in json.dumps(row)


def test_planner_reads_the_violation_feedback_from_the_feedback_file(recorded_plan_row, tmp_path):
    feedback_file = tmp_path / "replan_feedback.txt"
    feedback_file.write_text(violation_feedback(["src/b.py"]), encoding="utf-8")
    row, stderr = recorded_plan_row({"HOLON_REPLAN_FEEDBACK": "", "HOLON_REPLAN_FEEDBACK_FILE": str(feedback_file)})
    assert row["touch_set"] == [{"path": "src/a.py"}, {"path": "src/b.py"}]
    assert NOTE_PREFIX in stderr


def test_planner_never_records_a_violated_file_outside_the_scope(recorded_plan_row):
    feedback = violation_feedback(["src/outside.py"])
    row, stderr = recorded_plan_row({"HOLON_REPLAN_FEEDBACK": feedback, "HOLON_REPLAN_FEEDBACK_FILE": ""})
    assert row["touch_set"] == [{"path": "src/a.py"}]
    assert NOTE_PREFIX not in stderr


def test_first_plan_records_only_the_section(recorded_plan_row):
    row, stderr = recorded_plan_row(NO_FEEDBACK_ENV)
    assert row["touch_set"] == [{"path": "src/a.py"}]
    assert NOTE_PREFIX not in stderr


def test_entropy_replan_records_only_the_section(recorded_plan_row):
    row, stderr = recorded_plan_row({"HOLON_REPLAN_FEEDBACK": ENTROPY_FEEDBACK, "HOLON_REPLAN_FEEDBACK_FILE": ""})
    assert row["touch_set"] == [{"path": "src/a.py"}]
    assert NOTE_PREFIX not in stderr


def test_the_guard_upper_bound_prefers_the_root_scope_of_a_child_intent():
    context = FlowContext(
        token_reduce=False,
        intent_data={"slug": "child", "scope": ["src/child.py"], "root_scope": ["src/root.py", "src/child.py"]},
    )

    resolved = _resolve_effective_touch_set(context)

    assert resolved is not None
    assert [entry.path for entry in resolved.entries] == ["src/root.py", "src/child.py"]


def test_the_guard_upper_bound_falls_back_to_the_child_scope_without_a_root_scope():
    context = FlowContext(token_reduce=False, intent_data={"slug": "child", "scope": ["src/child.py"]})

    resolved = _resolve_effective_touch_set(context)

    assert resolved is not None
    assert [entry.path for entry in resolved.entries] == ["src/child.py"]
