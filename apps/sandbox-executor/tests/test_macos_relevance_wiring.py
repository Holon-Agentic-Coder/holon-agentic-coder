from __future__ import annotations

import re

import pytest

from scripts.ci_bookkeeping_chain import FULL_RUN_STEP
from scripts.macos_relevance import FORCE_LABEL, RUN_RULES, SKIP_RULES
from scripts.macos_relevance_rules import CONTENT_PATTERNS
from tests.test_ci_bookkeeping_wiring import (
    GATE_JOB_KEY,
    GATE_JOB_NAME,
    GATE_OUTPUT,
    GATE_SKIP_STEP,
    GATE_STEP,
    MACOS_GATE_GUARD,
    NOT_CANCELLED,
    README,
    REDIRECTED_RUNS_ON,
    REPO_ROOT,
    job_lines,
    steps_of,
)
from tests.test_workflow_triggers import parse_triggers

WORKFLOW = "test-unit.yml"
MAKE_WORKFLOW = "make.yml"
RELEVANCE_GATED_WORKFLOWS = frozenset({WORKFLOW, MAKE_WORKFLOW})
ACTION_PATH = "./.github/actions/macos-relevance-gate"
ACTION_FILE = REPO_ROOT / ".github" / "actions" / "macos-relevance-gate" / "action.yml"
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
RELEVANCE_GATE_STEP = "macOS relevance gate"
GATE_CONDITION = "steps.bookkeeping_shard_1.outputs.skip != 'true' || steps.bookkeeping_shard_2.outputs.skip != 'true'"
MAKE_GATE_CONDITION = "steps.bookkeeping_macos.outputs.skip != 'true'"
MAKE_SKIP_CONDITION = "steps.bookkeeping_macos.outputs.skip == 'true' || steps.macos_relevance.outputs.skip == 'true'"
UNIT_NAME_TEMPLATE = (
    "    name: unit (${{ matrix.os }}${{ matrix.shards > 1 && format(', {0}', matrix.gate-leg) || '' }})"
)
MATRIX_JOBS = {WORKFLOW: "unit", MAKE_WORKFLOW: "build"}
RELEVANCE_GATED = pytest.mark.parametrize("workflow", sorted(RELEVANCE_GATED_WORKFLOWS))
EXPENSIVE_STEPS = ("Install uv", "Run unit tests", "CI Timing Gate (compare with main)", FULL_RUN_STEP)


def test_unit_job_keeps_the_macos_runner_only_and_runs_unless_cancelled() -> None:
    lines = job_lines((WORKFLOWS_DIR / WORKFLOW).read_text(encoding="utf-8"), MATRIX_JOBS[WORKFLOW])
    job = "\n".join(lines).partition("\n    steps:\n")[0]

    assert re.findall(r"^    if: .+$", job, flags=re.MULTILINE) == [NOT_CANCELLED]
    assert "        os: [macos-latest]\n" in job
    assert re.findall(r"^        shard: (.+)$", job, flags=re.MULTILINE) == ["[1, 2]"]
    assert "exclude:" not in job
    assert "- os: ubuntu-latest" not in job


def test_relevance_gate_runs_once_on_ubuntu_in_the_gate_job_after_both_bookkeeping_steps() -> None:
    steps = steps_of(WORKFLOW, GATE_JOB_KEY)
    names = [step.name for step in steps]
    gate = steps[names.index(RELEVANCE_GATE_STEP)]

    assert "    runs-on: ubuntu-latest" in job_lines(
        (WORKFLOWS_DIR / WORKFLOW).read_text(encoding="utf-8"), GATE_JOB_KEY
    )
    assert names.index(RELEVANCE_GATE_STEP) == names.index(f"{GATE_STEP} (shard 2 of 2)") + 1
    assert names.index(RELEVANCE_GATE_STEP) == names.index(f"{GATE_STEP} (shard 1 of 2)") + 2
    assert gate.condition == GATE_CONDITION
    assert "matrix." not in gate.text
    assert "        id: macos_relevance\n" in gate.text
    assert f"        uses: {ACTION_PATH}\n" in gate.text
    assert (WORKFLOWS_DIR / WORKFLOW).read_text(encoding="utf-8").count(ACTION_PATH) == 1
    assert [step.name for step in steps_of(WORKFLOW, MATRIX_JOBS[WORKFLOW]) if ACTION_PATH in step.text] == []


def test_a_relevance_skip_feeds_the_gate_job_output() -> None:
    marker = steps_of(WORKFLOW, GATE_JOB_KEY)[-1]

    assert marker.condition.endswith(" || steps.macos_relevance.outputs.skip == 'true'")


def test_expensive_steps_carry_the_combined_guard() -> None:
    by_name = {step.name: step for step in steps_of(WORKFLOW, MATRIX_JOBS[WORKFLOW])}

    assert [by_name[name].condition for name in EXPENSIVE_STEPS] == [MACOS_GATE_GUARD] * len(EXPENSIVE_STEPS)


def test_make_relevance_gate_runs_once_on_ubuntu_between_bookkeeping_and_marker() -> None:
    steps = steps_of(MAKE_WORKFLOW, GATE_JOB_KEY)
    names = [step.name for step in steps]
    gate = steps[names.index(RELEVANCE_GATE_STEP)]

    assert "    runs-on: ubuntu-latest" in job_lines(
        (WORKFLOWS_DIR / MAKE_WORKFLOW).read_text(encoding="utf-8"), GATE_JOB_KEY
    )
    assert names.index(RELEVANCE_GATE_STEP) == names.index(f"{GATE_STEP} (macos-latest)") + 1
    assert names.index(RELEVANCE_GATE_STEP) == names.index(GATE_SKIP_STEP) - 1
    assert names[-1] == GATE_SKIP_STEP
    assert gate.condition == MAKE_GATE_CONDITION
    assert "matrix." not in gate.text
    assert "        id: macos_relevance\n" in gate.text
    assert f"        uses: {ACTION_PATH}\n" in gate.text
    assert (WORKFLOWS_DIR / MAKE_WORKFLOW).read_text(encoding="utf-8").count(ACTION_PATH) == 1
    assert [step.name for step in steps_of(MAKE_WORKFLOW) if ACTION_PATH in step.text] == []


def test_make_relevance_skip_feeds_gate_output_with_read_permissions() -> None:
    text = (WORKFLOWS_DIR / MAKE_WORKFLOW).read_text(encoding="utf-8")
    lines = job_lines(text, GATE_JOB_KEY)
    marker = steps_of(MAKE_WORKFLOW, GATE_JOB_KEY)[-1]

    assert lines[3:7] == [
        "    permissions:",
        "      contents: read",
        "      actions: read",
        "      pull-requests: read",
    ]
    assert not lines[7].startswith("      ")
    assert text.count("pull-requests: read") == 1
    assert "      pull-requests: read" in lines
    assert [line for line in lines if line.startswith("      skip: ")] == [f"      skip: {GATE_OUTPUT}"]
    assert marker.name == GATE_SKIP_STEP
    assert "        id: legs_skipped\n" in marker.text
    assert marker.condition == MAKE_SKIP_CONDITION
    assert "always()" not in marker.text and "!= 'true'" not in marker.condition


def test_no_guard_compares_with_false() -> None:
    # why: an output is empty when its step did not run, so only "!= 'true'" lets a missing decision run the step.
    assert "== 'false'" not in (WORKFLOWS_DIR / WORKFLOW).read_text(encoding="utf-8")
    assert "== 'false'" not in (WORKFLOWS_DIR / MAKE_WORKFLOW).read_text(encoding="utf-8")


def test_timing_record_is_uploaded_on_full_main_pushes_and_the_daily_run() -> None:
    by_name = {step.name: step for step in steps_of(WORKFLOW, MATRIX_JOBS[WORKFLOW])}

    upload = by_name["Upload timing record"]

    assert upload.condition == (
        "github.event_name == 'push' && github.ref == 'refs/heads/main' || github.event_name == 'schedule'"
    )
    assert "steps.macos_gate.outputs.skip != 'true' && 'error' ||" in upload.text


@RELEVANCE_GATED
def test_the_macos_legs_run_in_the_merge_queue_on_a_manual_run_and_once_a_day(workflow: str) -> None:
    text = (WORKFLOWS_DIR / workflow).read_text(encoding="utf-8")
    on_block = text.partition("\non:\n")[2].partition("\n\n")[0]

    assert {"merge_group", "workflow_dispatch", "schedule"} <= set(parse_triggers(text))
    crons = re.findall(r'^    - cron: "([^"]+)"$', on_block, flags=re.MULTILINE)
    assert len(crons) == 1
    assert re.fullmatch(r"\d+ \d+ \* \* \*", crons[0])


@RELEVANCE_GATED
def test_the_macos_check_names_and_the_redirect_are_unchanged(workflow: str) -> None:
    text = (WORKFLOWS_DIR / workflow).read_text(encoding="utf-8")
    matrix_job = job_lines(text, MATRIX_JOBS[workflow])

    assert job_lines(text, GATE_JOB_KEY)[1] == f"    name: {GATE_JOB_NAME}"
    assert REDIRECTED_RUNS_ON in matrix_job
    assert [line for line in matrix_job if line.startswith("    runs-on:")] == [REDIRECTED_RUNS_ON]


def test_the_unit_check_names_carry_the_shard_of_each_macos_leg() -> None:
    unit = job_lines((WORKFLOWS_DIR / WORKFLOW).read_text(encoding="utf-8"), "unit")

    assert [line for line in unit if line.startswith("    name:")] == [UNIT_NAME_TEMPLATE]
    assert re.findall(r"^\s+gate-leg: (.+)$", "\n".join(unit), flags=re.MULTILINE) == [
        "shard 1 of 2",
        "shard 2 of 2",
    ]


def test_the_build_check_names_are_the_default_matrix_names() -> None:
    build = job_lines((WORKFLOWS_DIR / MAKE_WORKFLOW).read_text(encoding="utf-8"), "build")

    assert [line for line in build if line.startswith("    name:")] == []
    assert "        os: [ubuntu-latest, macos-latest]" in build


def test_action_calls_the_gate_module_and_falls_back_to_a_run() -> None:
    text = ACTION_FILE.read_text(encoding="utf-8")
    script = text.partition("      run: |\n")[2].partition("    - name:")[0]

    assert 'name: "macOS Relevance Gate"' in text
    assert 'using: "composite"' in text
    assert "inputs:" not in text
    assert "outputs:\n  skip:\n" in text
    assert "value: ${{ steps.decide.outputs.skip == 'true' || steps.queue_head.outputs.skip == 'true' }}" in text
    assert "      id: decide\n" in text
    assert "      working-directory: ${{ github.workspace }}\n" in text
    assert "GITHUB_TOKEN" not in text.partition("    - name: merge queue head")[0], (
        "the relevance step reads the event only"
    )
    assert "if ! python3 -m scripts.macos_relevance; then" in script
    assert "::warning::" in script
    assert 'echo "skip=false" >> "${GITHUB_OUTPUT}"' in script
    assert "skip=true" not in text
    assert "${{" not in script


def test_action_decides_without_git_or_an_event_branch() -> None:
    script = ACTION_FILE.read_text(encoding="utf-8").partition("      run: |\n")[2].partition("    - name:")[0]

    assert "git " not in script
    assert "GITHUB_EVENT_NAME" not in script
    assert "GITHUB_SHA" not in script


def test_other_workflows_do_not_use_the_relevance_gate() -> None:
    others = [path.name for path in WORKFLOWS_DIR.glob("*.yml") if path.name not in RELEVANCE_GATED_WORKFLOWS]

    assert "test-stress.yml" in others
    assert [name for name in others if "macos_relevance" in (WORKFLOWS_DIR / name).read_text(encoding="utf-8")] == []
    assert [
        name for name in others if "macos-relevance-gate" in (WORKFLOWS_DIR / name).read_text(encoding="utf-8")
    ] == []


def test_readme_documents_the_gate_and_every_rule_it_prints() -> None:
    text = README.read_text(encoding="utf-8")
    section = text.partition("\n## macOS Relevance Gate\n")[2].partition("\n## ")[0]

    assert section, "the README has the section about the gate"
    assert text.index("## Bookkeeping-Only Push Gate") < text.index("## macOS Relevance Gate")
    assert text.index("## macOS Relevance Gate") < text.index("## CI Timing Regression Gate")
    assert "`scripts/macos_relevance.py`" in section
    assert f"`{FORCE_LABEL}`" in section
    assert f"`{FULL_RUN_STEP}`" in section
    assert "### Forcing the macOS leg" in section
    assert "`macOS gate`" in section
    assert re.findall(r"^- `([a-z-]+)`: ", section, flags=re.MULTILINE) == [*RUN_RULES, *SKIP_RULES]
    assert "re-run the job" not in section
    assert "`workflow_dispatch`" in section
    assert "- `.github/actions/macos-relevance-gate/action.yml`: " in text.partition("\n## Composite Actions\n")[2]


def test_readme_lists_every_content_pattern_and_the_accepted_risk() -> None:
    section = README.read_text(encoding="utf-8").partition("\n## macOS Relevance Gate\n")[2].partition("\n## ")[0]

    assert [pattern.pattern for _, pattern in CONTENT_PATTERNS if f"`{pattern.pattern}`" not in section] == []
    assert "### Limits and accepted risk" in section
    assert "judged neutral" in section
    assert "first seen in the merge queue" in section
    assert "catches it" in section
