import glob
import os
import pathlib

import pytest

from sandbox_executor.artefacts import (
    EXECUTION_SPEC,
    PLAN_SPEC,
    build_reprompt,
    execution_write_protocol,
    parse_section_metrics,
    plan_metrics,
    plan_write_protocol,
    validate_artefact,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]

PLAN = """# Plan for I-1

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

{filler}

## Step 1: Do the thing

| metric         | value |
| -------------- | ----- |
| p_success_pred | 0.1   |
"""

NOTES = """# Execution Record: E-1

## Summary

{filler}

## Actual Metrics

| metric                | value |
| --------------------- | ----- |
| success_actual        | 1     |
| entropy_actual        | 1.2   |
| impact_actual         | 8.0   |
| cost_actual           | 2.0   |
| learning_value_actual | 3.0   |

## Steps Executed

- Step 1 done.

## Tests Run

- `uv run pytest` passed.
"""


def _write_artefact(tmp_path: pathlib.Path, content: str) -> str:
    path = tmp_path / "artefact.md"
    path.write_text(content, encoding="utf-8")
    return str(path)


def test_complete_plan_is_usable_and_complete(tmp_path: pathlib.Path) -> None:
    report = validate_artefact(_write_artefact(tmp_path, PLAN.format(filler="Reasoning. " * 80)), PLAN_SPEC)
    assert report.usable
    assert report.complete
    assert report.metrics["p_success"] == 0.8


def test_only_the_first_metrics_table_counts(tmp_path: pathlib.Path) -> None:
    content = PLAN.format(filler="x").replace("| p_success_pred      | 0.8   |\n", "")
    assert "p_success" not in plan_metrics(content)
    report = validate_artefact(_write_artefact(tmp_path, content + "y" * 900), PLAN_SPEC)
    assert report.missing_metrics == ["p_success"]
    assert not report.usable


def test_step_table_before_the_overall_section_never_stands_in_for_it(tmp_path: pathlib.Path) -> None:
    step_first = (
        "# Plan for I-1\n\n## Step 1: Warm up\n\n| metric | value |\n| --- | --- |\n"
        "| p_success_pred | 0.1 |\n| entropy_pred | 9.0 |\n| impact_pred | 1.0 |\n| cost_pred | 7.0 |\n"
        "| learning_value_pred | 0.2 |\n\n"
    )
    content = step_first + PLAN.format(filler="z" * 900).split("\n", 1)[1]
    report = validate_artefact(_write_artefact(tmp_path, content), PLAN_SPEC)
    assert report.complete, report.describe()
    assert report.metrics == {
        "p_success": 0.8,
        "entropy": 2.5,
        "impact": 10.0,
        "cost": 0.5,
        "learning_value": 0.5,
        "ev": 6.0,
    }


def test_overall_table_with_a_non_metric_header_is_still_the_source(tmp_path: pathlib.Path) -> None:
    content = PLAN.format(filler="z" * 900).replace("| metric              | value |", "| name | value |", 1)
    report = validate_artefact(_write_artefact(tmp_path, content), PLAN_SPEC)
    assert report.metrics["p_success"] == 0.8
    assert report.missing_metrics == []


def test_without_the_overall_heading_every_row_counts_and_the_last_wins() -> None:
    content = (
        "| metric | value |\n| --- | --- |\n| impact_pred | 3.0 |\n\n| metric | value |\n| impact_pred | 4.0 |\n"
    )
    assert plan_metrics(content) == {"impact": 4.0}


def test_planner_and_flow_share_the_validator_parser() -> None:
    from sandbox_executor import flow
    from sandbox_executor.entrypoint import planner

    step_first = "## Step 0\n\n| metric | value |\n| impact_pred | 3.0 |\n\n"
    content = step_first + PLAN.format(filler="z")
    assert planner.parse_metrics(content) == plan_metrics(content)
    assert flow.parse_metrics is planner.parse_metrics
    assert plan_metrics(content)["impact"] == 10.0


def test_execution_notes_metrics_come_from_the_actual_metrics_section(tmp_path: pathlib.Path) -> None:
    earlier = "| metric | value |\n| --- | --- |\n| success_actual | 0 |\n| cost_actual | 99 |\n\n"
    content = NOTES.format(filler=earlier + "Did the work. " * 20)
    report = validate_artefact(_write_artefact(tmp_path, content), EXECUTION_SPEC)
    assert report.metrics["success"] == 1.0
    assert report.metrics["cost"] == 2.0
    assert parse_section_metrics(content, None, ("_actual",))["cost"] == 2.0


def test_section_check_and_metrics_parser_find_the_same_heading(tmp_path: pathlib.Path) -> None:
    step_first = "## Step 0\n\n| metric | value |\n| p_success_pred | 0.1 |\n\n"
    content = step_first + PLAN.format(filler="z" * 900).replace(
        "## Overall Plan Metrics", "  ## Overall Plan Metrics"
    )
    report = validate_artefact(_write_artefact(tmp_path, content), PLAN_SPEC)
    assert report.missing_sections == []
    assert report.metrics["p_success"] == 0.8


def test_non_numeric_metric_is_missing(tmp_path: pathlib.Path) -> None:
    content = PLAN.format(filler="z" * 900).replace("| cost_pred           | 0.5   |", "| cost_pred | TBD |")
    report = validate_artefact(_write_artefact(tmp_path, content), PLAN_SPEC)
    assert report.missing_metrics == ["cost"]


def test_ev_row_is_optional(tmp_path: pathlib.Path) -> None:
    content = PLAN.format(filler="z" * 900).replace("| ev_pred             | 6.0   |", "| ev_pred | TBD |")
    report = validate_artefact(_write_artefact(tmp_path, content), PLAN_SPEC)
    assert report.missing_metrics == []
    assert report.metrics_ok


def test_size_floor(tmp_path: pathlib.Path) -> None:
    report = validate_artefact(_write_artefact(tmp_path, PLAN.format(filler="short")), PLAN_SPEC)
    assert report.metrics_ok
    assert not report.size_ok
    assert not report.usable


def test_missing_sections_are_listed_by_label(tmp_path: pathlib.Path) -> None:
    content = PLAN.format(filler="w" * 900).replace("### Strategy Rationale", "### Something else")
    report = validate_artefact(_write_artefact(tmp_path, content), PLAN_SPEC)
    assert report.usable
    assert not report.complete
    assert len(report.missing_sections) == 1
    assert "Strategy Rationale" in report.missing_sections[0]


def test_headings_match_case_insensitively(tmp_path: pathlib.Path) -> None:
    content = PLAN.format(filler="v" * 900).replace("## Overall Plan Metrics", "## overall plan metrics")
    assert validate_artefact(_write_artefact(tmp_path, content), PLAN_SPEC).complete


def test_missing_file() -> None:
    report = validate_artefact("/nonexistent/plan.md", PLAN_SPEC)
    assert not report.exists
    assert not report.usable
    assert len(report.missing_sections) == len(PLAN_SPEC.sections)


def test_execution_notes_accept_actual_suffix(tmp_path: pathlib.Path) -> None:
    report = validate_artefact(_write_artefact(tmp_path, NOTES.format(filler="Did the work. " * 20)), EXECUTION_SPEC)
    assert report.complete, report.describe()
    assert report.metrics["success"] == 1.0


def test_reprompt_lists_only_missing_sections() -> None:
    text = build_reprompt(["`### Strategy Rationale`"], "plans/P-1.md")
    assert "plans/P-1.md" in text
    assert "- `### Strategy Rationale`" in text
    assert "Overall Plan Metrics" not in text
    assert text.count("\n- ") == 1


def test_reprompt_for_partial_executor_notes_forbids_code_changes() -> None:
    text = build_reprompt(["`## Tests Run`"], "executions/E-1.md", partial=True, modify_code=False)
    assert "partial" in text
    assert "Do not modify any code" in text


def test_write_protocols_name_the_target_file() -> None:
    assert "plans/P-1.md" in plan_write_protocol("plans/P-1.md")
    assert "executions/E-1.md" in execution_write_protocol("executions/E-1.md")


def test_existing_repository_plans_pass_validation() -> None:
    paths = [
        p
        for p in glob.glob(str(REPO_ROOT / "plans" / "**" / "P-*.md"), recursive=True)
        if not p.endswith("_calibration.md") and os.path.getsize(p) >= PLAN_SPEC.size_floor
    ]
    if not paths:
        pytest.skip("no repository plans available")
    accepted = [p for p in paths if validate_artefact(p, PLAN_SPEC).complete]
    assert len(accepted) / len(paths) >= 0.9
