from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import pytest

from scripts.ci_shard_rollup import ShardSummary, verify_rollup, write_summary
from scripts.ci_timing_shards import UBUNTU_SHARDS
from tests.test_ci_bookkeeping_wiring import WORKFLOWS, Step, job_lines, split_steps


@dataclass(frozen=True)
class StressJobSpec:
    job_key: str
    display_name: str
    pytest_step: str
    expected_tokens: tuple[str, ...]
    forbidden_tokens: tuple[str, ...]
    guard_tokens: tuple[str, ...]
    timing_job: str
    artifact_name: str


STRESS_JOBS = (
    StressJobSpec(
        job_key="workspace-survival-shard",
        display_name=(
            f"Workspace survival shard (${{{{ matrix.os }}}}, shard ${{{{ matrix.shard }}}} of {UBUNTU_SHARDS})"
        ),
        pytest_step="Run workspace-survival stress suite",
        expected_tokens=(
            'uv run pytest --collect-only -q -m "not integration_test and not stress" apps/sandbox-executor/tests',
            (
                'scripts/unit_test_shard.py --shard "${{ matrix.shard }}" '
                f"--shards {UBUNTU_SHARDS} --timings scripts/unit_test_timings.json"
            ),
            "apps/sandbox-executor/tests/test_stress_support.py",
            "survival_violations",
            "canary-executor-workspace.txt",
            "rev-parse",
            "HEAD",
        ),
        forbidden_tokens=("apps/sandbox-executor/tests/test_sandbox_hermetic_guard.py",),
        guard_tokens=(
            "test_survival_check_fails_when_the_workspace_or_its_head_is_removed[",
            "test_survival_check_is_clean_for_a_hermetic_child",
            "skipped",
            "failures",
            "errors",
            "sys.exit",
        ),
        timing_job='"workspace-survival-shard-${{ matrix.shard }}"',
        artifact_name="ci-timing-test-stress-workspace-survival-shard-${{ matrix.shard }}-${{ matrix.os }}",
    ),
    StressJobSpec(
        job_key="hermetic-canary-guard",
        display_name="Hermetic canary guard",
        pytest_step="Run hermetic-canary-guard stress suite",
        expected_tokens=(
            "-m stress",
            "apps/sandbox-executor/tests/test_sandbox_hermetic_guard.py",
            "--junitxml=stress-report.xml",
        ),
        forbidden_tokens=("apps/sandbox-executor/tests/test_workspace_survival_stress.py",),
        guard_tokens=(
            "test_canary_workspace_survives_entrypoint_tests",
            "skipped",
            "failures",
            "errors",
            "sys.exit",
        ),
        timing_job="hermetic-canary-guard",
        artifact_name="ci-timing-test-stress-hermetic-canary-guard-${{ matrix.os }}",
    ),
)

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
    if spec.job_key == "workspace-survival-shard":
        shard_list = ", ".join(str(i) for i in range(1, UBUNTU_SHARDS + 1))
        assert f"        shard: [{shard_list}]" in lines


def _validate_pytest_and_guard(steps_by_name: dict[str, Step], spec: StressJobSpec) -> None:
    pytest_step = steps_by_name[spec.pytest_step]
    for token in spec.expected_tokens:
        assert token in pytest_step.text
    for token in spec.forbidden_tokens:
        assert token not in pytest_step.text

    guard_step = steps_by_name["Assert the stress suite really ran"]
    for token in spec.guard_tokens:
        assert token in guard_step.text


def _validate_timing_and_upload(steps_by_name: dict[str, Step], spec: StressJobSpec) -> None:
    timing_step = steps_by_name["Timing gate"]
    assert f"--job {spec.timing_job}" in timing_step.text
    assert "--ceiling 900" in timing_step.text
    assert "--ceiling-advisory true" in timing_step.text

    upload_step = steps_by_name["Upload timing record"]
    assert f"name: {spec.artifact_name}" in upload_step.text


def _validate_rollup_job(text: str) -> None:
    lines = job_lines(text, "workspace-survival")
    assert "    name: Workspace survival (ubuntu-latest)" in lines
    assert "    needs: workspace-survival-shard" in lines
    assert "    if: ${{ always() }}" in lines
    steps = {step.name: step for step in split_steps(text, "workspace-survival")}
    verify = steps["Verify shard roll-up"]
    assert "SHARDS_RESULT: ${{ needs.workspace-survival-shard.result }}" in verify.text
    assert "scripts/ci_shard_rollup.py verify" in verify.text
    assert f"--expected-shards {UBUNTU_SHARDS}" in verify.text


def validate_stress_workflow(text: str) -> None:
    expected_keys = ["workspace-survival-shard", "workspace-survival", "hermetic-canary-guard"]
    assert _job_keys(text) == expected_keys

    artifacts: set[str] = set()
    for spec in STRESS_JOBS:
        lines = job_lines(text, spec.job_key)
        _validate_job_header(lines, spec)
        steps_by_name = {step.name: step for step in split_steps(text, spec.job_key)}
        _validate_pytest_and_guard(steps_by_name, spec)
        _validate_timing_and_upload(steps_by_name, spec)
        artifacts.add(spec.artifact_name)

    _validate_rollup_job(text)
    assert len(artifacts) == len(STRESS_JOBS)


def test_stress_workflow_runs_sharded_survival_rollup_and_canary_in_parallel() -> None:
    workflow = (WORKFLOWS / "test-stress.yml").read_text(encoding="utf-8")
    assert _job_keys(workflow) == ["workspace-survival-shard", "workspace-survival", "hermetic-canary-guard"]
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


@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped", "timed_out"])
def test_survival_rollup_condition_fails_for_non_success_shard_results(tmp_path: Path, result: str) -> None:
    workflow = (WORKFLOWS / "test-stress.yml").read_text(encoding="utf-8")
    lines = job_lines(workflow, "workspace-survival")
    assert "    if: ${{ always() }}" in lines
    for shard in range(1, UBUNTU_SHARDS + 1):
        write_summary(
            ShardSummary(
                shard=shard,
                shards=UBUNTU_SHARDS,
                skipped=False,
                collected_total=UBUNTU_SHARDS,
                shard_files=(f"apps/sandbox-executor/tests/test_s{shard}.py",),
                tests_run=1,
                failures=0,
                errors=0,
                skipped_tests=0,
                collection_error=False,
            ),
            tmp_path / f"shard-{shard}.json",
        )
    with pytest.raises(ValueError, match="did not succeed"):
        verify_rollup(result, UBUNTU_SHARDS, tmp_path)
    assert "Roll-up passed" in verify_rollup("success", UBUNTU_SHARDS, tmp_path)
