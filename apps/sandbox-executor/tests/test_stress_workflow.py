from __future__ import annotations

import ast
import re
import shlex
import subprocess
import sys
import textwrap
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

import pytest

import tests.test_stress_support as controls
from scripts.ci_timing_shards import UBUNTU_SHARDS
from tests.hermetic_fixtures import REPO_ROOT, TESTS_DIR, UNIT_MARKER_EXPRESSION
from tests.stress_selection import canary_selection
from tests.stress_support import SURVIVAL_CHILD_JUNIT_VAR, SURVIVAL_SHARD_FILES_VAR
from tests.test_ci_bookkeeping_wiring import WORKFLOWS, Step, job_lines, split_steps
from tests.test_ci_shard_rollup import (
    INCOMPLETE_EVIDENCE,
    SURVIVAL_SUITE,
    committed_script,
    run_roll_up_job,
    write_valid_three_shard_dir,
)
from tests.test_required_check_names import (
    check_names,
    expand_matrix,
    jobs_of,
    matrix_lines,
    parse_matrix,
    rendered_per_leg,
)
from tests.test_sandbox_hermetic_guard import CANARY_SHARD_VAR, canary_targets
from tests.test_unit_test_shard import collection_output, real_unit_test_files, unit_test_commands

STRESS_WORKFLOW = "test-stress.yml"
COMMITTED_WORKFLOW = (WORKFLOWS / STRESS_WORKFLOW).read_text(encoding="utf-8")
SHARD_JOB = "workspace-survival-shard"
CANARY_JOB = "hermetic-canary-guard"
ROLL_UP_JOB = "workspace-survival"
SURVIVAL_STEP = "Run workspace-survival stress suite"
CANARY_STEP = "Run hermetic-canary-guard stress suite"
GUARD_STEP = "Assert the stress suite really ran"
SURVIVAL_TEST_FILE = "apps/sandbox-executor/tests/test_workspace_survival_stress.py"
CONTROLS_FILE = "apps/sandbox-executor/tests/test_stress_support.py"
SURVIVAL_TESTS = (
    "test_suite_run_from_live_executor_workspace_preserves_workspace_and_history",
    controls.test_canary_check_is_clean_for_a_hermetic_child.__name__,
    controls.test_survival_check_is_clean_for_a_hermetic_child.__name__,
    *(
        f"{controls.test_canary_check_fails_when_a_child_test_writes_outside_its_sandbox.__name__}[{hazard}]"
        for hazard in sorted(controls.CANARY_HAZARDS)
    ),
    *(
        f"{controls.test_survival_check_fails_when_the_workspace_or_its_head_is_removed.__name__}[{hazard}]"
        for hazard in sorted(controls.SURVIVAL_HAZARDS)
    ),
)


@dataclass(frozen=True)
class StressJobSpec:
    job_key: str
    display_name: str
    pytest_step: str
    test_files: tuple[str, ...]
    expected_tests: tuple[str, ...]
    timing_job: str
    artifact_name: str


STRESS_JOBS = (
    StressJobSpec(
        job_key=SHARD_JOB,
        display_name="Workspace survival shard (${{ matrix.os }}, shard ${{ matrix.shard }} of ${{ matrix.shards }})",
        pytest_step=SURVIVAL_STEP,
        test_files=(SURVIVAL_TEST_FILE, CONTROLS_FILE),
        expected_tests=SURVIVAL_TESTS,
        timing_job='"workspace-survival-shard-${{ matrix.shard }}"',
        artifact_name="ci-timing-test-stress-workspace-survival-shard-${{ matrix.shard }}-${{ matrix.os }}",
    ),
    StressJobSpec(
        job_key=CANARY_JOB,
        display_name="Hermetic canary guard (${{ matrix.os }}, shard ${{ matrix.shard }} of ${{ matrix.shards }})",
        pytest_step=CANARY_STEP,
        test_files=("apps/sandbox-executor/tests/test_sandbox_hermetic_guard.py",),
        expected_tests=("test_canary_workspace_survives_entrypoint_tests",),
        timing_job='"hermetic-canary-guard-shard-${{ matrix.shard }}"',
        artifact_name="ci-timing-test-stress-hermetic-canary-guard-shard-${{ matrix.shard }}-${{ matrix.os }}",
    ),
)

GUARD_TOKENS = ("skipped", "failures", "errors", "sys.exit")

OLD_SINGLE_JOB_WORKFLOW = """\
name: Test - Stress

jobs:
  workspace-survival:
    name: Workspace survival
    runs-on: ${{ matrix.os }}
    strategy:
      fail-fast: false
      matrix:
        os: [ubuntu-latest]
    steps:
      - name: Run workspace-survival stress suite
        run: |
          uv sync --locked
          time uv run pytest -n auto --dist worksteal -v -l -rP --tb=short -m stress --junitxml=stress-report.xml
      - name: Assert the stress suite really ran
        run: |
          expected = {
              "test_suite_run_from_live_executor_workspace_preserves_workspace_and_history",
              "test_canary_workspace_survives_entrypoint_tests",
          }
          if totals["skipped"] or totals["failures"] or totals["errors"]:
              sys.exit("failed")
      - name: Timing gate
        run: |
          python3 scripts/ci_timing_gate.py "$TIMING_MODE" \
            --workflow test-stress --job workspace-survival --ceiling 900 --ceiling-advisory true
      - name: Upload timing record
        with:
          name: ci-timing-test-stress-workspace-survival-${{ matrix.os }}
"""


def _job_keys(text: str) -> list[str]:
    jobs_block = text.partition("\njobs:\n")[2]
    return re.findall(r"^  ([\w-]+):$", jobs_block, flags=re.MULTILINE)


def _steps_by_name(text: str, job_key: str) -> dict[str, Step]:
    return {step.name: step for step in split_steps(text, job_key)}


def _validate_job_header(lines: list[str], spec: StressJobSpec) -> None:
    assert f"    name: {spec.display_name}" in lines
    assert "    runs-on: ${{ matrix.os }}" in lines
    assert "        os: [ubuntu-latest]" in lines
    assert not any(line.startswith("    needs:") for line in lines), (
        f"{spec.job_key} must run in parallel without needs"
    )


def _guard_script(text: str, job_key: str) -> str:
    body = _steps_by_name(text, job_key)[GUARD_STEP].text.partition("uv run python - <<'PY'\n")[2]
    script, closed, _ = textwrap.dedent(body).partition("\nPY")
    assert script and closed
    return script


def _guarded_tests(script: str) -> set[str]:
    values = [
        node.value
        for node in ast.walk(ast.parse(script))
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "expected"
    ]
    assert len(values) == 1
    return ast.literal_eval(values[0])


def _validate_pytest_and_guard(text: str, spec: StressJobSpec) -> None:
    pytest_step = _steps_by_name(text, spec.job_key)[spec.pytest_step]
    assert "--junitxml=stress-report.xml" in pytest_step.text
    assert tuple(re.findall(r"apps/sandbox-executor/tests/\S+\.py", pytest_step.text)) == spec.test_files

    script = _guard_script(text, spec.job_key)
    assert _guarded_tests(script) == set(spec.expected_tests)
    for token in GUARD_TOKENS:
        assert token in script


def _validate_timing_and_upload(steps_by_name: dict[str, Step], spec: StressJobSpec) -> None:
    timing_step = steps_by_name["Timing gate"]
    assert f"--job {spec.timing_job} " in timing_step.text
    assert "--ceiling 900" in timing_step.text
    assert "--ceiling-advisory true" in timing_step.text
    assert "--junit stress-report.xml" in timing_step.text

    upload_step = steps_by_name["Upload timing record"]
    assert f"name: {spec.artifact_name}" in upload_step.text


def validate_stress_workflow(text: str) -> None:
    assert _job_keys(text) == [*(spec.job_key for spec in STRESS_JOBS), ROLL_UP_JOB]

    for spec in STRESS_JOBS:
        _validate_job_header(job_lines(text, spec.job_key), spec)
        _validate_pytest_and_guard(text, spec)
        _validate_timing_and_upload(_steps_by_name(text, spec.job_key), spec)

    roll_up = job_lines(text, ROLL_UP_JOB)
    assert "    name: Workspace survival (ubuntu-latest)" in roll_up
    assert [line for line in roll_up if line.startswith("    needs:")] == [f"    needs: {SHARD_JOB}"]


def test_stress_workflow_runs_the_shards_and_the_canary_guard_in_parallel_before_the_roll_up() -> None:
    assert _job_keys(COMMITTED_WORKFLOW) == ["workspace-survival-shard", "hermetic-canary-guard", "workspace-survival"]
    validate_stress_workflow(COMMITTED_WORKFLOW)


def test_old_single_job_stress_workflow_fails_validation() -> None:
    with pytest.raises(AssertionError):
        validate_stress_workflow(OLD_SINGLE_JOB_WORKFLOW)


def _replaced(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, f"{old!r} occurs {text.count(old)} times"
    return text.replace(old, new)


def _replaced_in_job(text: str, job_key: str, old: str, new: str) -> str:
    job = "\n".join(job_lines(text, job_key))
    return _replaced(text, job, _replaced(job, old, new))


def test_serialized_stress_workflow_with_needs_fails_validation() -> None:
    header = f"  {CANARY_JOB}:\n"
    serialized = _replaced(COMMITTED_WORKFLOW, header, f"{header}    needs: {SHARD_JOB}\n")
    with pytest.raises(AssertionError, match="without needs"):
        validate_stress_workflow(serialized)


def _survival_commands(text: str) -> list[str]:
    script = _steps_by_name(text, SHARD_JOB)[SURVIVAL_STEP].text.partition("        run: |\n")[2]
    return [line.strip() for line in script.splitlines() if line.strip()]


def _shard_split_arguments(text: str) -> list[list[str]]:
    commands = [line for line in _survival_commands(text) if "scripts/unit_test_shard.py" in line]
    assert len(commands) == 1
    legs = expand_matrix(*parse_matrix(matrix_lines(jobs_of(text)[SHARD_JOB])))
    return [shlex.split(command.partition(" < ")[0])[1:] for command in rendered_per_leg(commands[0], legs)]


def test_the_committed_shard_arguments_put_every_test_file_in_exactly_one_shard() -> None:
    files = real_unit_test_files()
    printed: list[str] = []
    for arguments in _shard_split_arguments(COMMITTED_WORKFLOW):
        completed = subprocess.run(
            [sys.executable, *arguments],
            cwd=REPO_ROOT,
            input=collection_output(files),
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert completed.returncode == 0, completed.stderr
        assert completed.stdout.splitlines()
        printed += completed.stdout.splitlines()

    assert sorted(printed) == files


def test_the_survival_shards_collect_with_the_command_of_the_unit_shards() -> None:
    collect = [line.partition(" > ")[0] for line in _survival_commands(COMMITTED_WORKFLOW) if "--collect-only" in line]

    assert collect == [
        line.partition(" > ")[0] for line in unit_test_commands("unit-shard") if "--collect-only" in line
    ]


def _canary_shards(text: str) -> list[str]:
    values = re.findall(rf"^ +{CANARY_SHARD_VAR}: (.+)$", _steps_by_name(text, CANARY_JOB)[CANARY_STEP].text, re.M)
    assert len(values) == 1
    return rendered_per_leg(values[0], expand_matrix(*parse_matrix(matrix_lines(jobs_of(text)[CANARY_JOB]))))


def test_the_committed_canary_shards_run_every_selected_test_file_in_exactly_one_shard() -> None:
    selection = canary_selection(REPO_ROOT, TESTS_DIR)

    targets = [canary_targets(selection, {CANARY_SHARD_VAR: shard}) for shard in _canary_shards(COMMITTED_WORKFLOW)]

    assert sorted(path for shard in targets for path in shard) == sorted(selection)


def _validate_matrix(text: str, job_key: str, shown_name: str) -> None:
    job = jobs_of(text)[job_key]
    axes, include, exclude = parse_matrix(matrix_lines(job))
    shards = list(range(1, UBUNTU_SHARDS + 1))

    assert axes["shard"] == shards
    assert [leg["shards"] for leg in expand_matrix(axes, include, exclude)] == [UBUNTU_SHARDS] * UBUNTU_SHARDS
    assert check_names(job_key, job) == [
        f"{shown_name} (ubuntu-latest, shard {shard} of {UBUNTU_SHARDS})" for shard in shards
    ]


def validate_shard_count(text: str) -> None:
    shards = list(range(1, UBUNTU_SHARDS + 1))
    arguments = _shard_split_arguments(text)

    _validate_matrix(text, SHARD_JOB, "Workspace survival shard")
    _validate_matrix(text, CANARY_JOB, "Hermetic canary guard")
    assert _canary_shards(text) == [f"{shard} of {UBUNTU_SHARDS}" for shard in shards]
    assert [leg[leg.index("--shard") + 1] for leg in arguments] == [str(shard) for shard in shards]
    assert [leg[leg.index("--shards") + 1] for leg in arguments] == [str(UBUNTU_SHARDS)] * UBUNTU_SHARDS
    assert set(re.findall(r"--expected-shards[ =](\S+)", text)) <= {str(UBUNTU_SHARDS)}


def test_every_shard_count_of_the_workflow_is_the_ubuntu_shard_count() -> None:
    validate_shard_count(COMMITTED_WORKFLOW)
    assert "--expected-shards" not in COMMITTED_WORKFLOW


@pytest.mark.parametrize(
    ("job_key", "old", "new"),
    [
        *(
            pytest.param(job_key, old, new, id=f"{job_key} {name}")
            for job_key in (SHARD_JOB, CANARY_JOB)
            for old, new, name in (
                ("        shard: [1, 2, 3]\n", "        shard: [1, 2]\n", "matrix list"),
                ("            shards: 3\n", "            shards: 4\n", "matrix count"),
                ("of ${{ matrix.shards }})\n", "of 4)\n", "job name"),
            )
        ),
        pytest.param(SHARD_JOB, '--shards "${{ matrix.shards }}"', "--shards 4", id="split argument"),
        pytest.param(
            CANARY_JOB,
            f"{CANARY_SHARD_VAR}: ${{{{ matrix.shard }}}} of ${{{{ matrix.shards }}}}",
            f"{CANARY_SHARD_VAR}: ${{{{ matrix.shard }}}} of 4",
            id="canary shard",
        ),
        pytest.param(
            ROLL_UP_JOB,
            "ci_shard_rollup.py verify ",
            "ci_shard_rollup.py verify --expected-shards 2 ",
            id="roll-up count",
        ),
    ],
)
def test_one_other_shard_count_in_the_workflow_fails_validation(job_key: str, old: str, new: str) -> None:
    with pytest.raises(AssertionError):
        validate_shard_count(_replaced_in_job(COMMITTED_WORKFLOW, job_key, old, new))


def test_the_survival_step_runs_the_survival_test_itself_on_the_files_of_the_shard() -> None:
    step = _steps_by_name(COMMITTED_WORKFLOW, SHARD_JOB)[SURVIVAL_STEP].text

    assert _survival_commands(COMMITTED_WORKFLOW) == [
        "uv sync --locked",
        f'uv run pytest --collect-only -q -m "{UNIT_MARKER_EXPRESSION}" > survival-collection.txt',
        'python3 scripts/unit_test_shard.py --shard "${{ matrix.shard }}" --shards "${{ matrix.shards }}"'
        " --timings scripts/unit_test_timings.json < survival-collection.txt > survival-shard-files.txt",
        f"uv run pytest -v -l -rP --tb=short {SURVIVAL_TEST_FILE} {CONTROLS_FILE} --junitxml=stress-report.xml",
    ]
    assert f"          {SURVIVAL_SHARD_FILES_VAR}: ${{{{ github.workspace }}}}/survival-shard-files.txt\n" in step
    assert f"          {SURVIVAL_CHILD_JUNIT_VAR}: ${{{{ github.workspace }}}}/survival-child-report.xml\n" in step
    for copied_test_code in ("HOLON_STRESS_CHILD", "git clone", "rev-parse"):
        assert copied_test_code not in COMMITTED_WORKFLOW


OUTCOME_COUNTERS = {"skipped": "skipped", "failure": "failures"}


def _run_guard(directory: Path, outcomes: Mapping[str, str]) -> subprocess.CompletedProcess[str]:
    suite = ET.Element("testsuite", tests=str(len(outcomes)), errors="0")
    for outcome, counter in OUTCOME_COUNTERS.items():
        suite.set(counter, str(list(outcomes.values()).count(outcome)))
    for name, outcome in outcomes.items():
        case = ET.SubElement(suite, "testcase", name=name)
        if outcome in OUTCOME_COUNTERS:
            ET.SubElement(case, outcome)
    ET.ElementTree(suite).write(directory / "stress-report.xml")
    return subprocess.run(
        [sys.executable, "-"],
        cwd=directory,
        input=_guard_script(COMMITTED_WORKFLOW, SHARD_JOB),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


ALL_PASSED = {**dict.fromkeys(SURVIVAL_TESTS, "passed"), "test_another_control": "passed"}


def test_the_guard_passes_when_the_survival_test_and_every_control_passed(tmp_path: Path) -> None:
    result = _run_guard(tmp_path, ALL_PASSED)

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("name", SURVIVAL_TESTS)
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        pytest.param(lambda name: {f"{name}_renamed": "passed"}, "was not collected", id="missing"),
        pytest.param(lambda name: {name: "skipped"}, "was skipped", id="skipped"),
        pytest.param(lambda name: {name: "failure"}, "failed or errored", id="failed"),
    ],
)
def test_the_guard_fails_without_a_pass_of_one_expected_test(
    tmp_path: Path, name: str, change: Callable[[str], dict[str, str]], reason: str
) -> None:
    others = {other: outcome for other, outcome in ALL_PASSED.items() if other != name}

    result = _run_guard(tmp_path, {**others, **change(name)})

    assert result.returncode == 1
    assert reason in result.stderr


def test_the_roll_up_job_only_verifies_the_shard_summaries() -> None:
    script = committed_script(STRESS_WORKFLOW, ROLL_UP_JOB, "Verify shard roll-up")
    steps = split_steps(COMMITTED_WORKFLOW, ROLL_UP_JOB)

    assert [(step.name, step.condition) for step in steps] == [
        ("Checkout repository", ""),
        ("Verify shard roll-up", ""),
    ]
    assert f"          SHARDS_RESULT: ${{{{ needs.{SHARD_JOB}.result }}}}\n" in steps[1].text
    assert "--require-executed" not in script


@pytest.mark.parametrize("shards_result", ["failure", "cancelled", "skipped", "timed_out", ""])
@pytest.mark.parametrize("skipped", [True, False])
def test_the_roll_up_fails_for_every_matrix_result_but_success(
    tmp_path: Path, shards_result: str, skipped: bool
) -> None:
    summaries = tmp_path / "summaries"
    write_valid_three_shard_dir(summaries, skipped=skipped)

    job = run_roll_up_job(tmp_path, SURVIVAL_SUITE, summaries, shards_result)

    assert (job.exit_code, job.downloads) == (1, [])
    assert "did not succeed" in job.log


@pytest.mark.parametrize("skipped", [True, False])
def test_the_roll_up_passes_when_every_shard_ran_in_full_or_every_shard_was_skipped(
    tmp_path: Path, skipped: bool
) -> None:
    summaries = tmp_path / "summaries"
    write_valid_three_shard_dir(summaries, skipped=skipped)

    job = run_roll_up_job(tmp_path, SURVIVAL_SUITE, summaries, "success")

    assert job.exit_code == 0, job.log
    assert len(job.downloads) == 1
    assert job.downloads[0].startswith("run download 77 --repo owner/repo --pattern survival-shard-summary-* --dir ")


@INCOMPLETE_EVIDENCE
def test_the_roll_up_fails_without_complete_evidence(
    tmp_path: Path, build: Callable[[Path], None], gh_exit: int, reason: str
) -> None:
    summaries = tmp_path / "summaries"
    build(summaries)

    job = run_roll_up_job(tmp_path, SURVIVAL_SUITE, summaries, "success", gh_exit)

    assert job.exit_code == 1
    assert reason in job.log
