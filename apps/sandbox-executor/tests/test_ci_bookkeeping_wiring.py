from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import takewhile
from pathlib import Path

import pytest

from scripts.ci_bookkeeping_chain import FULL_RUN_STEP
from scripts.ci_bookkeeping_gate import BOOKKEEPING_ROOTS, RESULT_AFFECTING_LABELS, RUN_RULES, SKIP_RULES
from scripts.ci_bookkeeping_gate_job import GATE_SKIP_STEP
from scripts.ci_main_push_gate import GATED_WORKFLOWS, MAIN_PUSH_RUN_RULES, MAIN_PUSH_SKIP_RULES
from scripts.ci_merge_push_gate import MERGE_PUSH_RUN_RULES, MERGE_PUSH_SKIP_RULES
from scripts.ci_timing_shards import UBUNTU_SHARDS
from tests.test_workflow_triggers import parse_triggers

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
ACTION_PATH = "./.github/actions/bookkeeping-gate"
ACTION_FILE = REPO_ROOT / ".github" / "actions" / "bookkeeping-gate" / "action.yml"
README = WORKFLOWS / "README.md"

GATE_STEP = "Bookkeeping gate"
SHARED_DECISION_STEP = "Bookkeeping gate decision"
SHARED_DECISION = "needs.gate.outputs.ubuntu-skip == 'true'"
GUARD = "steps.bookkeeping.outputs.skip != 'true'"
SKIP_ONLY = "steps.bookkeeping.outputs.skip == 'true'"
PRETTIER_STEP = "Install Prettier"
JSON_STEP = "Check JSON and JSONL files (bookkeeping-only push)"
MARKDOWN_STEP = "Check markdown formatting (bookkeeping-only push)"
NATIVE_JSON_RUN = "        run: python3 scripts/check_json_files.py"
NATIVE_MARKDOWN_RUN = '        run: python3 scripts/pinned_prettier.py --check "**/*.md"'
BEFORE_THE_GATE = ("Record job start time", "Checkout repository")
UNGUARDED = {"CI Timing Gate (Start)", "Upload timing record"}
MACOS_JOB_KEYS = {"make.yml": "build", "test-unit.yml": "unit"}
MACOS_GATED = tuple(MACOS_JOB_KEYS)
MACOS_JOB_RUNNERS = {"make.yml": "[ubuntu-latest, macos-latest]", "test-unit.yml": "[macos-latest]"}
GATE_JOB_KEY = "gate"
GATE_JOB_NAME = "macOS gate"
UBUNTU_GATE_STEP = "Bookkeeping gate (ubuntu shards)"
GATE_OUTPUT = "${{ steps.legs_skipped.outcome == 'success' }}"
MACOS_GATE_STEP = "macOS gate decision"
MACOS_LEG_SKIPPED = "matrix.os == 'macos-latest' && needs.gate.outputs.skip == 'true'"
REDIRECTED_RUNS_ON = f"    runs-on: ${{{{ {MACOS_LEG_SKIPPED} && 'ubuntu-latest' || matrix.os }}}}"
NOT_CANCELLED = "    if: ${{ !cancelled() }}"
MACOS_GATE_GUARD = f"{GUARD} && steps.macos_gate.outputs.skip != 'true'"
SUMMARY_STEPS = ("Write shard roll-up summary", "Upload shard roll-up summary")
UNGUARDED_IN = {
    ("test-hygiene.yml", "hygiene"): {"Set up Node.js", PRETTIER_STEP, JSON_STEP, MARKDOWN_STEP},
    ("test-unit.yml", "unit-shard"): set(SUMMARY_STEPS),
    ("test-stress.yml", "workspace-survival-shard"): set(SUMMARY_STEPS),
    **{macos_job: {MACOS_GATE_STEP} for macos_job in MACOS_JOB_KEYS.items()},
}


def job_guard(workflow: str, job_key: str) -> str:
    return MACOS_GATE_GUARD if MACOS_JOB_KEYS.get(workflow) == job_key else GUARD


@dataclass(frozen=True)
class Wiring:
    job_key: str
    job_name: str
    matrix: bool
    shown_name: str = ""
    os_input: str = "${{ matrix.os }}"
    decided_by_gate_job: bool = False


WIRING: dict[str, tuple[Wiring, ...]] = {
    "test-unit.yml": (
        Wiring(
            "unit",
            "unit",
            True,
            shown_name="unit (${{ matrix.os }}${{ matrix.shards > 1 && format(', {0}', matrix.gate-leg) || '' }})",
            os_input="${{ matrix.gate-leg }}",
        ),
        Wiring(
            "unit-shard",
            "unit-shard",
            True,
            shown_name="unit-shard (${{ matrix.os }}, shard ${{ matrix.shard }} of ${{ matrix.shards }})",
            os_input=f"shard 1 of {UBUNTU_SHARDS}",
            decided_by_gate_job=True,
        ),
    ),
    "test-stress.yml": (
        Wiring(
            "workspace-survival-shard",
            "Workspace survival shard",
            True,
            shown_name=(
                "Workspace survival shard (${{ matrix.os }}, shard ${{ matrix.shard }} of ${{ matrix.shards }})"
            ),
            os_input="shard ${{ matrix.shard }} of ${{ matrix.shards }}",
        ),
        Wiring(
            "hermetic-canary-guard",
            "Hermetic canary guard",
            True,
            shown_name="Hermetic canary guard (${{ matrix.os }}, shard ${{ matrix.shard }} of ${{ matrix.shards }})",
            os_input="shard ${{ matrix.shard }} of ${{ matrix.shards }}",
        ),
    ),
    "test-integration.yml": (Wiring("integration", "integration", True),),
    "test-hygiene.yml": (Wiring("hygiene", "hygiene", True),),
    "make.yml": (Wiring("build", "build", True),),
    "docker-build.yml": (Wiring("build", "build", False),),
}


@dataclass(frozen=True)
class RollUp:
    job_key: str
    shown_name: str
    needs: str


ROLL_UPS: dict[str, tuple[RollUp, ...]] = {
    "test-unit.yml": (RollUp("unit-ubuntu", "unit (ubuntu-latest)", "unit-shard"),),
    "test-stress.yml": (
        RollUp("workspace-survival", "Workspace survival (ubuntu-latest)", "workspace-survival-shard"),
    ),
}
EACH_WORKFLOW = pytest.mark.parametrize("workflow", sorted(WIRING))
EACH_JOB = pytest.mark.parametrize(
    ("workflow", "wiring"),
    [(workflow, wiring) for workflow in sorted(WIRING) for wiring in WIRING[workflow]],
)
# why: ledger-only pull requests, which the gate skips, are the ones the ledger invariants check must check.
# why: a bookkeeping-only push is still made of commits whose messages the commit trailer check must read.
# why: the self-doc AST check is fast and runs independently on self-doc pull requests.
UNGATED = {"test-ledger-invariants.yml", "test-commit-trailers.yml", "test-self-doc-behavior.yml"}


@dataclass(frozen=True)
class Step:
    name: str
    condition: str
    text: str


def job_lines(workflow_text: str, job_key: str) -> list[str]:
    lines = workflow_text.partition("\njobs:\n")[2].splitlines()
    starts = [index for index, line in enumerate(lines) if line == f"  {job_key}:"]
    assert len(starts) == 1, f"the workflow has no job {job_key!r}"
    block = [lines[starts[0]]]
    for line in lines[starts[0] + 1 :]:
        if line and not line.startswith("   "):
            break
        block.append(line)
    return block


def split_steps(workflow_text: str, job_key: str = "") -> list[Step]:
    lines = job_lines(workflow_text, job_key) if job_key else workflow_text.splitlines()
    starts = [index for index, line in enumerate(lines) if line.strip() == "steps:"]
    assert len(starts) == 1, "the splitter reads workflows with exactly one job"
    item = " " * (len(lines[starts[0]]) - len(lines[starts[0]].lstrip()) + 2) + "- "
    blocks: list[list[str]] = []
    for line in lines[starts[0] + 1 :]:
        if line.startswith(item):
            blocks.append([line])
        elif blocks:
            blocks[-1].append(line)
    return [_step(block, item) for block in blocks]


def _condition(block: list[str], item: str) -> str:
    key = " " * len(item) + "if:"
    starts = [index for index, line in enumerate(block) if line == key or line.startswith(f"{key} ")]
    assert len(starts) <= 1, f"a step has several if lines: {block[0]!r}"
    if not starts:
        return ""
    folded = takewhile(lambda line: line.startswith(" " * (len(item) + 2)), block[starts[0] + 1 :])
    return " ".join([block[starts[0]][len(key) :].strip(), *(line.strip() for line in folded)]).strip()


def _step_value(step_text: str, key: str) -> str:
    lines = step_text.splitlines()
    starts = [index for index, line in enumerate(lines) if line.lstrip().startswith(f"{key}:")]
    assert len(starts) == 1, f"the step has {len(starts)} {key!r} lines"
    indent = len(lines[starts[0]]) - len(lines[starts[0]].lstrip())
    folded = takewhile(lambda line: line.startswith(" " * (indent + 2)), lines[starts[0] + 1 :])
    return " ".join([lines[starts[0]].lstrip()[len(key) + 1 :].strip(), *(line.strip() for line in folded)]).strip()


def _step(block: list[str], item: str) -> Step:
    assert block[0].startswith(f"{item}name: "), f"a step does not start with its name: {block[0]!r}"
    return Step(block[0][len(f"{item}name: ") :], _condition(block, item), "\n".join(block))


def steps_of(workflow: str, job_key: str = "") -> list[Step]:
    job_key = job_key or MACOS_JOB_KEYS.get(workflow, "")
    if not job_key:
        wirings = WIRING[workflow]
        assert len(wirings) == 1, f"{workflow} has multiple jobs; pass job_key"
        job_key = wirings[0].job_key
    return split_steps((WORKFLOWS / workflow).read_text(encoding="utf-8"), job_key)


def gate_index(steps: list[Step]) -> int:
    indexes = [index for index, step in enumerate(steps) if "\n        id: bookkeeping\n" in step.text]
    assert len(indexes) == 1, "exactly one step holds the bookkeeping gate decision"
    return indexes[0]


SNIPPET = """\
name: Example
jobs:
  example:
    runs-on: ubuntu-latest
    steps:
      - name: First
        uses: actions/checkout@v7
        with:
          submodules: true

      # A comment between two steps belongs to the step above it.
      - name: Second (with brackets)
        if: always() && steps.bookkeeping.outputs.skip != 'true'
        env:
          TEXT: "if: not a condition"
        run: |
          - name: not a step
          if: not a condition either
      - name: Third
        # A comment between the name and the condition.
        if: steps.bookkeeping.outputs.skip == 'true'
        run: make lint-md
      - name: Fourth
        if:
          steps.bookkeeping.outputs.skip == 'true' ||
          steps.other.outputs.skip == 'true'
        run: echo folded
"""


def test_split_steps_reads_names_and_conditions() -> None:
    steps = split_steps(SNIPPET)

    assert [(step.name, step.condition) for step in steps] == [
        ("First", ""),
        ("Second (with brackets)", f"always() && {GUARD}"),
        ("Third", SKIP_ONLY),
        ("Fourth", f"{SKIP_ONLY} || steps.other.outputs.skip == 'true'"),
    ]
    assert "submodules: true" in steps[0].text
    assert "- name: not a step" in steps[1].text
    assert steps[2].text.endswith("run: make lint-md")


def test_split_steps_refuses_a_workflow_with_two_jobs() -> None:
    with pytest.raises(AssertionError, match="exactly one job"):
        split_steps(SNIPPET + "  other:\n    steps:\n      - name: Fifth\n")


def test_split_steps_reads_the_named_job_of_several() -> None:
    text = SNIPPET + "\n  # why: a comment between two jobs.\n  other:\n    steps:\n      - name: Fifth\n"

    assert [step.name for step in split_steps(text, "example")] == [
        "First",
        "Second (with brackets)",
        "Third",
        "Fourth",
    ]
    assert [step.name for step in split_steps(text, "other")] == ["Fifth"]
    with pytest.raises(AssertionError, match="no job 'missing'"):
        split_steps(text, "missing")


def test_steps_of_reads_the_macos_gated_job_and_refuses_other_workflows_with_several_jobs() -> None:
    assert steps_of("test-unit.yml") == steps_of("test-unit.yml", "unit")
    with pytest.raises(AssertionError, match="multiple jobs"):
        steps_of("test-stress.yml")


def test_every_workflow_that_runs_on_a_pull_request_is_wired() -> None:
    on_pull_request = {path.name for path in WORKFLOWS.glob("*.yml") if "\n  pull_request:" in path.read_text("utf-8")}

    assert on_pull_request - UNGATED == set(WIRING)
    assert on_pull_request >= UNGATED
    assert all("bookkeeping-gate" not in (WORKFLOWS / workflow).read_text(encoding="utf-8") for workflow in UNGATED)


def expected_shown_names(wiring: Wiring) -> list[str]:
    if wiring.shown_name:
        return [wiring.shown_name]
    return [] if wiring.job_name == wiring.job_key else [wiring.job_name]


def gate_jobs_of(workflow: str) -> list[str]:
    return [GATE_JOB_KEY] if workflow in MACOS_GATED else []


@EACH_WORKFLOW
def test_job_keeps_its_key_and_its_name(workflow: str) -> None:
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    wirings = WIRING[workflow]
    roll_ups = ROLL_UPS.get(workflow, ())
    jobs = text.partition("\njobs:\n")[2]

    assert re.findall(r"^  ([\w-]+):$", jobs, flags=re.MULTILINE) == [
        *(w.job_key for w in wirings),
        *(roll_up.job_key for roll_up in roll_ups),
        *gate_jobs_of(workflow),
    ]
    shown_names = re.findall(r"^    name: (.+)$", jobs, flags=re.MULTILINE)
    assert shown_names == [
        *(name for w in wirings for name in expected_shown_names(w)),
        *(roll_up.shown_name for roll_up in roll_ups),
        *([GATE_JOB_NAME] if workflow in MACOS_GATED else []),
    ]
    for wiring in wirings:
        gated = MACOS_JOB_KEYS.get(workflow) == wiring.job_key
        lines = job_lines(text, wiring.job_key)
        assert ("    runs-on: ${{ matrix.os }}" in lines) is (wiring.matrix and not gated)
        assert (REDIRECTED_RUNS_ON in lines) is gated


@EACH_JOB
def test_gate_is_the_first_step_after_the_checkout(workflow: str, wiring: Wiring) -> None:
    steps = steps_of(workflow, wiring.job_key)
    index = gate_index(steps)
    gate = steps[index]

    assert gate.name == (SHARED_DECISION_STEP if wiring.decided_by_gate_job else GATE_STEP)
    assert gate.condition == ""
    asking = [step.name for step in steps if ACTION_PATH in step.text]
    assert asking == ([] if wiring.decided_by_gate_job else [GATE_STEP])
    assert steps[index - 1].name == "Checkout repository"
    assert all(step.name in BEFORE_THE_GATE for step in steps[:index])


@EACH_JOB
def test_gate_is_told_the_job_name_and_the_runner_label(workflow: str, wiring: Wiring) -> None:
    if wiring.decided_by_gate_job:
        gate = {step.name: step for step in steps_of(workflow, GATE_JOB_KEY)}[UBUNTU_GATE_STEP]
    else:
        steps = steps_of(workflow, wiring.job_key)
        gate = steps[gate_index(steps)]

    assert re.findall(r"^          job-name: (.+)$", gate.text, flags=re.MULTILINE) == [wiring.job_name]
    assert (f"          os: {wiring.os_input}" in gate.text.splitlines()) is wiring.matrix
    assert ("          os:" in gate.text) is wiring.matrix


@EACH_JOB
def test_every_step_after_the_gate_is_guarded_or_on_the_allow_list(workflow: str, wiring: Wiring) -> None:
    steps = steps_of(workflow, wiring.job_key)
    allowed = UNGUARDED | UNGUARDED_IN.get((workflow, wiring.job_key), set())
    guard = job_guard(workflow, wiring.job_key)
    later = steps[gate_index(steps) + 1 :]

    unguarded = [step.name for step in later if step.condition not in (guard, f"always() && {guard}")]

    assert [name for name in unguarded if name not in allowed] == []
    assert len(later) - len(unguarded) >= 3, "the job has guarded steps besides the marker step"


@EACH_JOB
def test_marker_step_is_the_last_step_and_never_runs_on_a_skip(workflow: str, wiring: Wiring) -> None:
    steps = steps_of(workflow, wiring.job_key)

    assert [step.name for step in steps].count(FULL_RUN_STEP) == 1
    assert steps[-1].name == FULL_RUN_STEP
    assert steps[-1].condition == job_guard(workflow, wiring.job_key)
    assert "always()" not in steps[-1].text
    assert "continue-on-error" not in (WORKFLOWS / workflow).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("workflow", "roll_up"), [(workflow, roll_up) for workflow, found in ROLL_UPS.items() for roll_up in found]
)
def test_a_roll_up_job_always_runs_and_neither_asks_the_gate_nor_claims_a_full_run(
    workflow: str, roll_up: RollUp
) -> None:
    lines = job_lines((WORKFLOWS / workflow).read_text(encoding="utf-8"), roll_up.job_key)
    job = "\n".join(lines)

    assert f"    needs: {roll_up.needs}" in lines
    assert [line for line in lines if line.startswith("    if:")] == ["    if: ${{ always() }}"]
    assert "    runs-on: ubuntu-latest\n    permissions:\n      contents: read\n      actions: read\n\n" in job
    assert ACTION_PATH not in job
    assert FULL_RUN_STEP not in job
    assert "strategy:" not in job


@pytest.mark.parametrize(
    ("workflow", "job_key", "artefact"),
    [
        ("test-unit.yml", "unit-shard", "unit-shard-summary"),
        ("test-stress.yml", "workspace-survival-shard", "survival-shard-summary"),
    ],
)
def test_the_shard_summary_is_written_and_uploaded_whatever_happened_before(
    workflow: str, job_key: str, artefact: str
) -> None:
    steps = {step.name: step for step in steps_of(workflow, job_key)}
    upload = steps[SUMMARY_STEPS[1]].text

    assert [steps[name].condition for name in SUMMARY_STEPS] == ["always()", "always()"]
    assert f"          name: {artefact}-${{{{ matrix.shard }}}}\n" in upload
    assert "          overwrite: true\n" in upload
    assert "          if-no-files-found: error" in upload


@EACH_JOB
def test_job_may_read_the_runs_and_jobs_of_the_repository(workflow: str, wiring: Wiring) -> None:
    job = (
        "\n".join(job_lines((WORKFLOWS / workflow).read_text(encoding="utf-8"), wiring.job_key)).partition(
            "\n    steps:\n"
        )[0]
        + "\n"
    )

    assert "\n    permissions:\n      contents: read\n      actions: read\n" in job


def test_hygiene_checks_json_and_markdown_on_a_skip() -> None:
    steps = steps_of("test-hygiene.yml")
    names = [step.name for step in steps]
    by_name = {step.name: step for step in steps}

    assert (
        names.index("Set up Node.js") + 1
        == names.index(PRETTIER_STEP)
        == names.index(JSON_STEP) - 1
        == names.index(MARKDOWN_STEP) - 2
    )
    assert by_name["Set up Node.js"].condition == ""
    assert by_name[PRETTIER_STEP].condition == ""
    assert (
        by_name[PRETTIER_STEP]
        .text.rstrip()
        .endswith("        run: npm install -g --no-audit --no-fund prettier@3.10.2")
    )
    assert by_name[JSON_STEP].condition == by_name[MARKDOWN_STEP].condition == SKIP_ONLY
    assert by_name[JSON_STEP].text.rstrip().endswith(NATIVE_JSON_RUN)
    assert by_name[MARKDOWN_STEP].text.rstrip().endswith(NATIVE_MARKDOWN_RUN)
    assert by_name["Run native lint"].condition == GUARD
    assert "fetch-depth: 0" in by_name["Checkout repository"].text


def test_skip_only_steps_exist_in_the_hygiene_workflow_only() -> None:
    for workflow, wirings in WIRING.items():
        for wiring in wirings:
            skip_only = [step.name for step in steps_of(workflow, wiring.job_key) if SKIP_ONLY in step.text]
            assert skip_only == ([JSON_STEP, MARKDOWN_STEP] if workflow == "test-hygiene.yml" else [])


def test_every_label_a_workflow_reads_is_result_affecting() -> None:
    text = "\n".join(path.read_text(encoding="utf-8") for path in sorted(WORKFLOWS.glob("*.yml")))

    labels = set(re.findall(r"labels\.\*\.name,\s*'([^']+)'", text))

    assert len(labels) >= 2, "the scan found the labels the workflows read"
    assert labels <= RESULT_AFFECTING_LABELS
    assert text.count("labels.*.name") == len(re.findall(r"labels\.\*\.name,\s*'[^']+'", text))


def test_action_calls_the_gate_module_and_falls_back_to_a_full_run() -> None:
    text = ACTION_FILE.read_text(encoding="utf-8")
    script = text.partition("      run: |\n")[2]

    assert 'name: "Bookkeeping Gate"' in text
    assert 'using: "composite"' in text
    assert "outputs:\n  skip:\n" in text
    assert "value: ${{ steps.decide.outputs.skip }}" in text
    assert "      id: decide\n" in text
    assert "      shell: bash\n" in text
    assert "      working-directory: ${{ github.workspace }}\n" in text
    assert "        GITHUB_TOKEN: ${{ github.token }}\n" in text
    assert 'python3 -m scripts.ci_bookkeeping_gate --job-name "${GATE_JOB_NAME}" --os "${GATE_JOB_OS}"' in script
    assert "::warning::" in script
    assert 'echo "skip=false" >> "${GITHUB_OUTPUT}"' in script
    assert "skip=true" not in text
    assert "${{" not in script, "inputs reach the script through env, never as pasted text"


def test_readme_documents_the_gate_the_roots_and_every_rule_it_prints() -> None:
    text = README.read_text(encoding="utf-8")
    section = text.partition("\n## Bookkeeping-Only Push Gate\n")[2].partition("\n## ")[0]

    assert section, "the README has the section about the gate"
    assert text.index("## Bookkeeping-Only Push Gate") < text.index("## CI Timing Regression Gate")
    for root in BOOKKEEPING_ROOTS:
        assert f"`{root}/`" in section
    assert "`.github/actions/bookkeeping-gate`" in section
    assert f"`{FULL_RUN_STEP}`" in section
    assert "### Forcing a full run" in section
    assert set(re.findall(r"^- `([a-z-]+)`: ", section, flags=re.MULTILINE)) == set(RUN_RULES + SKIP_RULES)
    assert "- `.github/actions/bookkeeping-gate/action.yml`: " in text.partition("\n## Composite Actions\n")[2]


MAIN_PUSH_WORKFLOWS = pytest.mark.parametrize("workflow", GATED_WORKFLOWS)
MAIN_PUSH_JOBS = pytest.mark.parametrize(
    ("workflow", "wiring"),
    [(workflow, wiring) for workflow in GATED_WORKFLOWS for wiring in WIRING[workflow]],
)
UPLOAD_STEP = "Upload timing record"
UPLOAD_CONDITION = "github.event_name == 'push' && github.ref == 'refs/heads/main'"
UPLOAD_CONDITIONS = {
    "test-unit.yml": f"{UPLOAD_CONDITION} || github.event_name == 'schedule'",
    "test-stress.yml": UPLOAD_CONDITION,
}


def test_main_push_workflows_are_wired_to_the_gate() -> None:
    assert set(GATED_WORKFLOWS) <= set(WIRING)


@MAIN_PUSH_WORKFLOWS
def test_main_push_workflow_runs_in_full_once_a_day(workflow: str) -> None:
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    on_block = text.partition("\non:\n")[2].partition("\n\n")[0]

    assert set(parse_triggers(text)) == {"push", "pull_request", "merge_group", "workflow_dispatch", "schedule"}
    crons = re.findall(r'^    - cron: "([^"]+)"$', on_block, flags=re.MULTILINE)
    assert len(crons) == 1
    fields = crons[0].split()
    assert len(fields) == 5
    assert fields[0].isdigit() and fields[1].isdigit()
    assert fields[2:] == ["*", "*", "*"]


@MAIN_PUSH_JOBS
def test_main_push_job_may_read_pull_requests_and_write_nothing(workflow: str, wiring: Wiring) -> None:
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    job = "\n".join(job_lines(text, wiring.job_key)).partition("\n    steps:\n")[0]
    block = job.partition("\n    permissions:\n")[2].partition("\n    strategy:\n")[0]

    assert block.splitlines() == ["      contents: read", "      actions: read", "      pull-requests: read"]
    assert re.findall(r"^\s+[\w-]+: write\b", text, flags=re.MULTILINE) == []
    assert "write-all" not in text


@MAIN_PUSH_JOBS
def test_a_skipped_main_push_cannot_fail_the_timing_upload(workflow: str, wiring: Wiring) -> None:
    upload = {step.name: step for step in steps_of(workflow, wiring.job_key)}[UPLOAD_STEP]

    assert upload.condition == UPLOAD_CONDITIONS[workflow]
    guard = job_guard(workflow, wiring.job_key)
    assert _step_value(upload.text, "if-no-files-found") == f"${{{{ {guard} && 'error' || 'ignore' }}}}"


def test_readme_documents_pushes_to_main_and_every_main_push_rule() -> None:
    text = README.read_text(encoding="utf-8")
    gate = text.partition("\n## Bookkeeping-Only Push Gate\n")[2].partition("\n## ")[0]
    section = gate.partition("\n### Pushes to main\n")[2].partition("\n### ")[0]

    assert section, "the gate section has the subsection about pushes to main"
    for rule in MAIN_PUSH_RUN_RULES + MAIN_PUSH_SKIP_RULES:
        assert f"| `{rule}` " in section
    for workflow in GATED_WORKFLOWS:
        assert f"`{workflow}`" in section
    assert "`schedule`" in section
    assert "`pull-requests: read`" in section
    assert "`api-error`" in section
    assert "runs in full" in section


def test_readme_documents_merge_pushes_and_every_merge_push_rule() -> None:
    text = README.read_text(encoding="utf-8")
    gate = text.partition("\n## Bookkeeping-Only Push Gate\n")[2].partition("\n## ")[0]
    section = gate.partition("\n### Merge pushes\n")[2].partition("\n### ")[0]
    limits = gate.partition("\n### Limits\n")[2].partition("\n### ")[0]

    assert section, "the gate section has the subsection about merge pushes"
    assert "`scripts/ci_merge_push_gate.py`" in section
    assert set(re.findall(r"^\| `(merge-push-[a-z-]+)` ", section, flags=re.MULTILINE)) == set(
        MERGE_PUSH_RUN_RULES + MERGE_PUSH_SKIP_RULES
    )
    assert "`main-push-head-skip-unproven`" in section
    assert "transitive import" in limits


MACOS_GATED_WORKFLOWS = pytest.mark.parametrize("workflow", MACOS_GATED)
GATE_LEGS = {
    "test-unit.yml": [("unit", "shard 1 of 2", "bookkeeping_shard_1"), ("unit", "shard 2 of 2", "bookkeeping_shard_2")],
    "make.yml": [("build", "macos-latest", "bookkeeping_macos")],
}


@MACOS_GATED_WORKFLOWS
def test_macos_gate_job_runs_on_ubuntu_and_ends_with_the_marker_step(workflow: str) -> None:
    lines = job_lines((WORKFLOWS / workflow).read_text(encoding="utf-8"), GATE_JOB_KEY)
    steps = steps_of(workflow, GATE_JOB_KEY)

    assert lines[1:4] == [f"    name: {GATE_JOB_NAME}", "    runs-on: ubuntu-latest", "    permissions:"]
    assert lines[4:6] == ["      contents: read", "      actions: read"]
    assert [line for line in lines if line.startswith("      skip: ")] == [f"      skip: {GATE_OUTPUT}"]
    assert not [line for line in lines if line.startswith(("    if:", "    needs:", "    strategy:"))]
    assert steps[0].name == "Checkout repository"
    assert steps[-1].name == GATE_SKIP_STEP
    assert "        id: legs_skipped\n" in steps[-1].text
    assert [step.name for step in steps].count(GATE_SKIP_STEP) == 1


@MACOS_GATED_WORKFLOWS
def test_macos_gate_job_asks_the_bookkeeping_gate_once_per_macos_leg(workflow: str) -> None:
    steps = steps_of(workflow, GATE_JOB_KEY)
    gates = [step for step in steps if ACTION_PATH in step.text and step.name != UBUNTU_GATE_STEP]
    marker = steps[-1]

    assert [step.name for step in gates] == [f"{GATE_STEP} ({leg})" for _, leg, _ in GATE_LEGS[workflow]]
    for gate, (job_name, leg, step_id) in zip(gates, GATE_LEGS[workflow], strict=True):
        assert gate.condition == ""
        assert f"        id: {step_id}\n" in gate.text
        assert f"          job-name: {job_name}\n          os: {leg}" in gate.text
        assert f"steps.{step_id}.outputs.skip == 'true'" in marker.condition
    assert "always()" not in marker.text and "!= 'true'" not in marker.condition


def test_one_answer_of_the_gate_job_decides_every_ubuntu_shard() -> None:
    text = (WORKFLOWS / "test-unit.yml").read_text(encoding="utf-8")
    gate_steps = steps_of("test-unit.yml", GATE_JOB_KEY)
    asked = {step.name: step for step in gate_steps}[UBUNTU_GATE_STEP]
    shard_lines = job_lines(text, "unit-shard")
    shard_steps = steps_of("test-unit.yml", "unit-shard")
    decision = shard_steps[gate_index(shard_steps)]

    assert len(re.findall(r"^          job-name: unit-shard$", text, flags=re.MULTILINE)) == 1
    assert asked.condition == ""
    assert "        id: bookkeeping_ubuntu\n" in asked.text
    assert "      ubuntu-skip: ${{ steps.bookkeeping_ubuntu.outputs.skip }}" in job_lines(text, GATE_JOB_KEY)
    assert "bookkeeping_ubuntu" not in gate_steps[-1].condition
    assert "    needs: gate" in shard_lines
    assert [line for line in shard_lines if line.startswith("    if:")] == [NOT_CANCELLED]
    assert f"          SHARDS_SKIPPED: ${{{{ {SHARED_DECISION} }}}}\n" in decision.text
    assert decision.text.rstrip().endswith('run: echo "skip=${SHARDS_SKIPPED}" >> "$GITHUB_OUTPUT"')


@MACOS_GATED_WORKFLOWS
def test_matrix_job_needs_the_gate_and_sends_a_skipped_macos_leg_to_ubuntu(workflow: str) -> None:
    lines = job_lines((WORKFLOWS / workflow).read_text(encoding="utf-8"), MACOS_JOB_KEYS[workflow])
    decision = {step.name: step for step in steps_of(workflow, MACOS_JOB_KEYS[workflow])}[MACOS_GATE_STEP]

    assert "    needs: gate" in lines
    assert [line for line in lines if line.startswith("    if:")] == [NOT_CANCELLED]
    assert REDIRECTED_RUNS_ON in lines
    assert f"        os: {MACOS_JOB_RUNNERS[workflow]}" in lines
    assert decision.condition == ""
    assert "        id: macos_gate\n" in decision.text
    assert f"          MACOS_LEG_SKIPPED: ${{{{ {MACOS_LEG_SKIPPED} }}}}\n" in decision.text
    assert decision.text.rstrip().endswith('run: echo "skip=${MACOS_LEG_SKIPPED}" >> "$GITHUB_OUTPUT"')


@MACOS_GATED_WORKFLOWS
def test_the_macos_gate_decision_comes_right_after_the_bookkeeping_gate(workflow: str) -> None:
    names = [step.name for step in steps_of(workflow, MACOS_JOB_KEYS[workflow])]

    assert names.index(MACOS_GATE_STEP) == names.index(GATE_STEP) + 1


def test_no_other_workflow_runs_on_macos() -> None:
    others = [path for path in sorted(WORKFLOWS.glob("*.yml")) if path.name not in MACOS_GATED]
    code_lines = [
        f"{path.name}: {line.strip()}"
        for path in others
        for line in path.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    ]

    assert others
    assert [line for line in code_lines if "macos" in line.lower()] == []


def test_readme_documents_the_macos_gate_job() -> None:
    section = README.read_text(encoding="utf-8").partition("\n## Bookkeeping-Only Push Gate\n")[2].partition("\n## ")[0]
    gate_job = section.partition("\n### The macOS gate job\n")[2].partition("\n### ")[0]

    assert gate_job, "the gate section has the subsection about the macOS gate job"
    for text in (GATE_JOB_NAME, GATE_SKIP_STEP, MACOS_GATE_STEP, "ubuntu-latest", "needs: gate", "!cancelled()"):
        assert f"`{text}`" in gate_job
    for workflow in MACOS_GATED:
        assert f"`{workflow}`" in gate_job
    assert "### Verifying after merge" in section
