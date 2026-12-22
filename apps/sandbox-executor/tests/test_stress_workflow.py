from __future__ import annotations

import re
from dataclasses import dataclass

import pytest

from tests.test_ci_bookkeeping_wiring import WORKFLOWS, Step, job_lines, split_steps


@dataclass(frozen=True)
class StressJobSpec:
    job_key: str
    display_name: str
    pytest_step: str
    test_file: str
    expected_test: str
    artifact_name: str


STRESS_JOBS = (
    StressJobSpec(
        job_key="workspace-survival",
        display_name="Workspace survival",
        pytest_step="Run workspace-survival stress suite",
        test_file="apps/sandbox-executor/tests/test_workspace_survival_stress.py",
        expected_test="test_suite_run_from_live_executor_workspace_preserves_workspace_and_history",
        artifact_name="ci-timing-test-stress-workspace-survival-${{ matrix.os }}",
    ),
    StressJobSpec(
        job_key="hermetic-canary-guard",
        display_name="Hermetic canary guard",
        pytest_step="Run hermetic-canary-guard stress suite",
        test_file="apps/sandbox-executor/tests/test_sandbox_hermetic_guard.py",
        expected_test="test_canary_workspace_survives_entrypoint_tests",
        artifact_name="ci-timing-test-stress-hermetic-canary-guard-${{ matrix.os }}",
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


def _validate_job_header(lines: list[str], spec: StressJobSpec) -> None:
    assert f"    name: {spec.display_name}" in lines
    assert "    runs-on: ${{ matrix.os }}" in lines
    assert "        os: [ubuntu-latest]" in lines
    assert not any(line.startswith("    needs:") for line in lines), (
        f"{spec.job_key} must run in parallel without needs"
    )


def _validate_pytest_and_guard(steps_by_name: dict[str, Step], spec: StressJobSpec, other: StressJobSpec) -> None:
    pytest_step = steps_by_name[spec.pytest_step]
    assert "-m stress" in pytest_step.text
    assert "--junitxml=stress-report.xml" in pytest_step.text
    assert spec.test_file in pytest_step.text
    assert other.test_file not in pytest_step.text

    guard_step = steps_by_name["Assert the stress suite really ran"]
    assert spec.expected_test in guard_step.text
    assert other.expected_test not in guard_step.text
    for token in GUARD_TOKENS:
        assert token in guard_step.text


def _validate_timing_and_upload(steps_by_name: dict[str, Step], spec: StressJobSpec) -> None:
    timing_step = steps_by_name["Timing gate"]
    assert f"--job {spec.job_key}" in timing_step.text
    assert "--ceiling 900" in timing_step.text
    assert "--ceiling-advisory true" in timing_step.text

    upload_step = steps_by_name["Upload timing record"]
    assert f"name: {spec.artifact_name}" in upload_step.text


def validate_stress_workflow(text: str) -> None:
    expected_keys = [spec.job_key for spec in STRESS_JOBS]
    assert _job_keys(text) == expected_keys

    artifacts: set[str] = set()
    for spec in STRESS_JOBS:
        other = next(candidate for candidate in STRESS_JOBS if candidate.job_key != spec.job_key)
        lines = job_lines(text, spec.job_key)
        _validate_job_header(lines, spec)
        steps_by_name = {step.name: step for step in split_steps(text, spec.job_key)}
        _validate_pytest_and_guard(steps_by_name, spec, other)
        _validate_timing_and_upload(steps_by_name, spec)
        artifacts.add(spec.artifact_name)

    assert len(artifacts) == len(STRESS_JOBS)


def test_stress_workflow_runs_two_parallel_isolated_jobs() -> None:
    workflow = (WORKFLOWS / "test-stress.yml").read_text(encoding="utf-8")
    assert _job_keys(workflow) == ["workspace-survival", "hermetic-canary-guard"]
    validate_stress_workflow(workflow)


def test_old_single_job_stress_workflow_fails_validation() -> None:
    with pytest.raises(AssertionError):
        validate_stress_workflow(OLD_SINGLE_JOB_WORKFLOW)


def test_serialized_stress_workflow_with_needs_fails_validation() -> None:
    serialized = (
        (WORKFLOWS / "test-stress.yml")
        .read_text(encoding="utf-8")
        .replace(
            "  hermetic-canary-guard:\n    name: Hermetic canary guard\n",
            "  hermetic-canary-guard:\n    name: Hermetic canary guard\n    needs: workspace-survival\n",
            1,
        )
    )
    with pytest.raises(AssertionError, match="without needs"):
        validate_stress_workflow(serialized)
