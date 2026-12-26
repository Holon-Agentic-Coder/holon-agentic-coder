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
from tests.test_workflow_triggers import parse_triggers

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
ACTION_PATH = "./.github/actions/bookkeeping-gate"
ACTION_FILE = REPO_ROOT / ".github" / "actions" / "bookkeeping-gate" / "action.yml"
README = WORKFLOWS / "README.md"

GATE_STEP = "Bookkeeping gate"
GUARD = "steps.bookkeeping.outputs.skip != 'true'"
SKIP_ONLY = "steps.bookkeeping.outputs.skip == 'true'"
PRETTIER_STEP = "Install Prettier"
JSON_STEP = "Check JSON and JSONL files (bookkeeping-only push)"
MARKDOWN_STEP = "Check markdown formatting (bookkeeping-only push)"
NATIVE_JSON_RUN = "        run: python3 scripts/check_json_files.py"
NATIVE_MARKDOWN_RUN = '        run: python3 scripts/pinned_prettier.py --check "**/*.md"'
BEFORE_THE_GATE = ("Record job start time", "Checkout repository")
UNGUARDED = {"CI Timing Gate (Start)", "Upload timing record", "Record shard manifest", "Upload shard manifest"}
MACOS_GATED = ("make.yml", "test-unit.yml")
GATE_JOB_KEY = "gate"
GATE_JOB_NAME = "macOS gate"
GATE_OUTPUT = "${{ steps.legs_skipped.outcome == 'success' }}"
MACOS_GATE_STEP = "macOS gate decision"
MACOS_LEG_SKIPPED = "matrix.os == 'macos-latest' && needs.gate.outputs.skip == 'true'"
REDIRECTED_RUNS_ON = f"    runs-on: ${{{{ {MACOS_LEG_SKIPPED} && 'ubuntu-latest' || matrix.os }}}}"
NOT_CANCELLED = "    if: ${{ !cancelled() }}"
MACOS_GATE_GUARD = f"{GUARD} && steps.macos_gate.outputs.skip != 'true'"
UNGUARDED_IN = {
    "test-hygiene.yml": {"Set up Node.js", PRETTIER_STEP, JSON_STEP, MARKDOWN_STEP},
    **{workflow: {MACOS_GATE_STEP} for workflow in MACOS_GATED},
}
GUARDS_IN = dict.fromkeys(MACOS_GATED, (MACOS_GATE_GUARD,))


def guards_for_wiring(wiring: Wiring) -> tuple[str, ...]:
    guards = (MACOS_GATE_GUARD,) if wiring.macos_gated else (GUARD,)
    return guards + tuple(f"always() && {guard}" for guard in guards)


@dataclass(frozen=True)
class Wiring:
    job_key: str
    job_name: str
    matrix: bool
    shown_name: str = ""
    os_input: str = "${{ matrix.os }}"
    macos_gated: bool = False
    required_legs: str = ""


WIRING: dict[str, tuple[Wiring, ...]] = {
    "test-unit.yml": (
        Wiring(
            "unit",
            "unit",
            True,
            shown_name="unit (${{ matrix.os }}${{ matrix.shards > 1 && format(', {0}', matrix.gate-leg) || '' }})",
            os_input="${{ matrix.gate-leg }}",
            macos_gated=True,
        ),
        Wiring(
            "unit-ubuntu",
            "unit-shard",
            True,
            shown_name="unit-shard (${{ matrix.os }}, shard ${{ matrix.shard }} of 3)",
            os_input="shard ${{ matrix.shard }} of 3",
            required_legs="shard 1 of 3,shard 2 of 3,shard 3 of 3",
        ),
    ),
    "test-stress.yml": (
        Wiring(
            "workspace-survival-shard",
            "Workspace survival shard",
            True,
            shown_name="Workspace survival shard (${{ matrix.os }}, shard ${{ matrix.shard }} of 3)",
            os_input="shard ${{ matrix.shard }} of 3",
            required_legs="shard 1 of 3,shard 2 of 3,shard 3 of 3",
        ),
        Wiring("hermetic-canary-guard", "Hermetic canary guard", True),
    ),
    "test-integration.yml": (Wiring("integration", "integration", True),),
    "test-hygiene.yml": (Wiring("hygiene", "hygiene", True),),
    "make.yml": (Wiring("build", "build", True, macos_gated=True),),
    "docker-build.yml": (Wiring("build", "build", False),),
}
ROLLUP_JOBS: dict[str, tuple[str, str, str]] = {
    "test-unit.yml": ("unit-rollup", "unit (ubuntu-latest)", "unit-ubuntu"),
    "test-stress.yml": ("workspace-survival", "Workspace survival (ubuntu-latest)", "workspace-survival-shard"),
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
    if not job_key:
        wirings = WIRING[workflow]
        assert len(wirings) == 1, f"{workflow} has multiple jobs; pass job_key"
        job_key = wirings[0].job_key
    return split_steps((WORKFLOWS / workflow).read_text(encoding="utf-8"), job_key)


def gate_index(steps: list[Step]) -> int:
    indexes = [index for index, step in enumerate(steps) if ACTION_PATH in step.text]
    assert len(indexes) == 1, "exactly one step uses the bookkeeping gate action"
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
    jobs = text.partition("\njobs:\n")[2]
    gated = workflow in MACOS_GATED
    rollup = ROLLUP_JOBS.get(workflow)

    expected_keys = [*(w.job_key for w in wirings), *gate_jobs_of(workflow)]
    if rollup is not None:
        insert_at = expected_keys.index(rollup[2]) + 1
        expected_keys.insert(insert_at, rollup[0])
    assert re.findall(r"^  ([\w-]+):$", jobs, flags=re.MULTILINE) == expected_keys

    expected_names = [name for w in wirings for name in expected_shown_names(w)] + ([GATE_JOB_NAME] if gated else [])
    if rollup is not None:
        insert_at = expected_keys.index(rollup[0])
        expected_names.insert(insert_at, rollup[1])
    shown_names = re.findall(r"^    name: (.+)$", jobs, flags=re.MULTILINE)
    assert shown_names == expected_names

    for wiring in wirings:
        lines = job_lines(text, wiring.job_key)
        assert ("    runs-on: ${{ matrix.os }}" in lines) is (wiring.matrix and not wiring.macos_gated)
        assert (REDIRECTED_RUNS_ON in lines) is wiring.macos_gated


@pytest.mark.parametrize(("workflow", "rollup"), sorted(ROLLUP_JOBS.items()))
def test_rollup_jobs_run_always_and_verify_shards(workflow: str, rollup: tuple[str, str, str]) -> None:
    job_key, display_name, shard_job = rollup
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    lines = job_lines(text, job_key)
    assert f"    name: {display_name}" in lines
    assert f"    needs: {shard_job}" in lines
    assert "    if: ${{ always() }}" in lines
    assert "continue-on-error" not in "\n".join(lines)
    steps = {step.name: step for step in split_steps(text, job_key)}
    assert "python3 scripts/ci_shard_rollup.py verify" in steps["Verify shard roll-up"].text


@EACH_JOB
def test_gate_is_the_first_step_after_the_checkout(workflow: str, wiring: Wiring) -> None:
    steps = steps_of(workflow, wiring.job_key)
    index = gate_index(steps)
    gate = steps[index]

    assert gate.name == GATE_STEP
    assert gate.condition == ""
    assert "        id: bookkeeping\n" in gate.text
    assert f"        uses: {ACTION_PATH}\n" in gate.text
    assert steps[index - 1].name == "Checkout repository"
    assert all(step.name in BEFORE_THE_GATE for step in steps[:index])


@EACH_JOB
def test_gate_is_told_the_job_name_and_the_runner_label(workflow: str, wiring: Wiring) -> None:
    steps = steps_of(workflow, wiring.job_key)
    gate = steps[gate_index(steps)]

    assert re.findall(r"^          job-name: (.+)$", gate.text, flags=re.MULTILINE) == [wiring.job_name]
    assert (f"          os: {wiring.os_input}" in gate.text.splitlines()) is wiring.matrix
    assert ("          os:" in gate.text) is wiring.matrix
    if wiring.required_legs:
        assert f"          required-legs: {wiring.required_legs}" in gate.text.splitlines()


@EACH_JOB
def test_every_step_after_the_gate_is_guarded_or_on_the_allow_list(workflow: str, wiring: Wiring) -> None:
    steps = steps_of(workflow, wiring.job_key)
    allowed = UNGUARDED | UNGUARDED_IN.get(workflow, set())
    later = steps[gate_index(steps) + 1 :]

    unguarded = [step.name for step in later if step.condition not in guards_for_wiring(wiring)]

    assert [name for name in unguarded if name not in allowed] == []
    assert len(later) - len(unguarded) >= 3, "the job has guarded steps besides the marker step"


@EACH_JOB
def test_marker_step_is_the_last_step_and_never_runs_on_a_skip(workflow: str, wiring: Wiring) -> None:
    steps = steps_of(workflow, wiring.job_key)

    assert [step.name for step in steps].count(FULL_RUN_STEP) == 1
    assert steps[-1].name == FULL_RUN_STEP
    assert steps[-1].condition == (MACOS_GATE_GUARD if wiring.macos_gated else GUARD)
    assert "always()" not in steps[-1].text
    assert "continue-on-error" not in (WORKFLOWS / workflow).read_text(encoding="utf-8")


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
SKIP_AWARE_UPLOADS = {
    "test-unit.yml": f"${{{{ {MACOS_GATE_GUARD} && 'error' || 'ignore' }}}}",
    "test-stress.yml": f"${{{{ {GUARD} && 'error' || 'ignore' }}}}",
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
    expected_guard = MACOS_GATE_GUARD if wiring.macos_gated else GUARD

    assert upload.condition == UPLOAD_CONDITIONS[workflow]
    assert _step_value(upload.text, "if-no-files-found") == f"${{{{ {expected_guard} && 'error' || 'ignore' }}}}"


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
    gates = [step for step in steps if ACTION_PATH in step.text]
    marker = steps[-1]

    assert [step.name for step in gates] == [f"{GATE_STEP} ({leg})" for _, leg, _ in GATE_LEGS[workflow]]
    for gate, (job_name, leg, step_id) in zip(gates, GATE_LEGS[workflow], strict=True):
        assert gate.condition == ""
        assert f"        id: {step_id}\n" in gate.text
        assert f"          job-name: {job_name}\n          os: {leg}" in gate.text
        assert f"steps.{step_id}.outputs.skip == 'true'" in marker.condition
    assert "always()" not in marker.text and "!= 'true'" not in marker.condition


@MACOS_GATED_WORKFLOWS
def test_matrix_job_needs_the_gate_and_sends_a_skipped_macos_leg_to_ubuntu(workflow: str) -> None:
    job_key = WIRING[workflow][0].job_key
    lines = job_lines((WORKFLOWS / workflow).read_text(encoding="utf-8"), job_key)
    decision = {step.name: step for step in steps_of(workflow, job_key)}[MACOS_GATE_STEP]
    expected_os = (
        "        os: [macos-latest]" if workflow == "test-unit.yml" else "        os: [ubuntu-latest, macos-latest]"
    )

    assert "    needs: gate" in lines
    assert [line for line in lines if line.startswith("    if:")] == [NOT_CANCELLED]
    assert REDIRECTED_RUNS_ON in lines
    assert expected_os in lines
    assert decision.condition == ""
    assert "        id: macos_gate\n" in decision.text
    assert f"          MACOS_LEG_SKIPPED: ${{{{ {MACOS_LEG_SKIPPED} }}}}\n" in decision.text
    assert decision.text.rstrip().endswith('run: echo "skip=${MACOS_LEG_SKIPPED}" >> "$GITHUB_OUTPUT"')


@MACOS_GATED_WORKFLOWS
def test_the_macos_gate_decision_comes_right_after_the_bookkeeping_gate(workflow: str) -> None:
    names = [step.name for step in steps_of(workflow, WIRING[workflow][0].job_key)]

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
