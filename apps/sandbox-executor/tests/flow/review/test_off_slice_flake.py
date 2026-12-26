from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow import FlowContext
from sandbox_executor.flow.review.ci_failure_routing import DEFECT, NOISE_TIMING, FailedRun
from sandbox_executor.flow.review.main_baseline_guard import BaselineSeams
from sandbox_executor.flow.review.off_slice_flake import _off_slice_class, _off_slice_classes

HEAD, TARGET = "a" * 40, "c" * 40
FLAKY = "pkg/tests/test_flaky.py"
UNIT = FailedRun("unit", "11", "failure")
OFF_SLICE = "noise_off_slice"
EXECUTION_BRANCH = "I-1-x/P-1-A/E-1-A/_"


def _target_checks(conclusion: str = "success", status: str = "completed", name: str = "unit") -> Any:
    return lambda _sha: [{"name": name, "status": status, "conclusion": conclusion, "run_id": "21"}]


def _seams(**overrides: Any) -> BaselineSeams:
    defaults: dict[str, Any] = {
        "target_head": lambda: TARGET,
        "probe": _target_checks(),
        "failing_paths": lambda _run_id: (FLAKY,),
        "changed_paths": lambda _target, _head: ("pkg/own_change.py",),
    }
    return BaselineSeams(**{**defaults, **overrides})


def _never_read(*_args: Any) -> Any:
    raise AssertionError("the seams were read for a failure the off-slice check does not cover")


NEVER_READ = BaselineSeams(
    target_head=_never_read, probe=_never_read, failing_paths=_never_read, changed_paths=_never_read
)


def test_a_lone_defect_in_a_file_the_slice_does_not_change_on_a_green_target_is_an_off_slice_flake(
    tmp_path: Path,
) -> None:
    ctx = FlowContext(repo_dir=str(tmp_path), execution_branch=EXECUTION_BRANCH, agent="a", model="m")
    assert _off_slice_class(ctx, HEAD, [UNIT], DEFECT, _seams()) == OFF_SLICE
    assert any("off-slice flake" in line and FLAKY in line and "unit" in line for line in ctx.logs)


def test_a_single_defect_entry_is_reclassed_as_an_off_slice_flake(tmp_path: Path) -> None:
    assert _off_slice_classes(
        FlowContext(repo_dir=str(tmp_path), execution_branch=EXECUTION_BRANCH, agent="a", model="m"),
        HEAD,
        [(UNIT, DEFECT)],
        _seams(),
    ) == [(UNIT, OFF_SLICE)]


@pytest.mark.parametrize(
    "overrides",
    [
        {"changed_paths": lambda _target, _head: ("pkg/own_change.py", FLAKY)},
        {"probe": _target_checks(conclusion="failure")},
        {"probe": _target_checks(status="in_progress", conclusion="")},
        {"probe": _target_checks(name="hygiene")},
        {"probe": lambda _sha: None},
        {"failing_paths": lambda _run_id: (FLAKY, "pkg/tests/test_other.py")},
        {"failing_paths": lambda _run_id: None},
        {"failing_paths": lambda _run_id: ()},
        {"target_head": lambda: None},
        {"changed_paths": lambda _target, _head: None},
        {"changed_paths": lambda _target, _head: ()},
    ],
    ids=[
        "failing-file-in-the-slice",
        "target-check-red",
        "target-check-pending",
        "no-same-name-target-check",
        "target-probe-unreadable",
        "two-failing-files",
        "log-unreadable",
        "log-names-no-file",
        "no-target-head",
        "changed-paths-unreadable",
        "no-changed-paths",
    ],
)
def test_an_unreadable_or_disqualifying_input_keeps_the_defect(tmp_path: Path, overrides: dict[str, Any]) -> None:
    ctx = FlowContext(repo_dir=str(tmp_path), execution_branch=EXECUTION_BRANCH, agent="a", model="m")
    assert _off_slice_class(ctx, HEAD, [UNIT], DEFECT, _seams(**overrides)) == DEFECT
    assert not any("off-slice flake" in line for line in ctx.logs)


def test_two_failing_jobs_keep_every_class(tmp_path: Path) -> None:
    second = FailedRun("unit (macos-latest)", "12", "failure")
    classes = [(UNIT, DEFECT), (second, DEFECT)]
    assert (
        _off_slice_classes(
            FlowContext(repo_dir=str(tmp_path), execution_branch=EXECUTION_BRANCH, agent="a", model="m"),
            HEAD,
            classes,
            NEVER_READ,
        )
        == classes
    )
    assert (
        _off_slice_class(
            FlowContext(repo_dir=str(tmp_path), execution_branch=EXECUTION_BRANCH, agent="a", model="m"),
            HEAD,
            [UNIT, second],
            DEFECT,
            NEVER_READ,
        )
        == DEFECT
    )


@pytest.mark.parametrize(
    "run",
    [FailedRun("lint", "11", "failure"), FailedRun("unit", None, "failure")],
    ids=["unguarded-check", "no-run-id"],
)
def test_a_run_the_check_does_not_cover_never_reads_the_seams(tmp_path: Path, run: FailedRun) -> None:
    assert (
        _off_slice_class(
            FlowContext(repo_dir=str(tmp_path), execution_branch=EXECUTION_BRANCH, agent="a", model="m"),
            HEAD,
            [run],
            DEFECT,
            NEVER_READ,
        )
        == DEFECT
    )


def test_a_missing_head_never_reads_the_seams(tmp_path: Path) -> None:
    assert (
        _off_slice_class(
            FlowContext(repo_dir=str(tmp_path), execution_branch=EXECUTION_BRANCH, agent="a", model="m"),
            "",
            [UNIT],
            DEFECT,
            NEVER_READ,
        )
        == DEFECT
    )


def test_a_noise_class_passes_through_without_reading_the_seams(tmp_path: Path) -> None:
    ctx = FlowContext(repo_dir=str(tmp_path), execution_branch=EXECUTION_BRANCH, agent="a", model="m")
    assert _off_slice_class(ctx, HEAD, [UNIT], NOISE_TIMING, NEVER_READ) == NOISE_TIMING
    assert _off_slice_classes(ctx, HEAD, [(UNIT, NOISE_TIMING)], NEVER_READ) == [(UNIT, NOISE_TIMING)]
