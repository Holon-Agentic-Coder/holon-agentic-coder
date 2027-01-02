from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import textwrap
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import pytest

from scripts.ci_bookkeeping_chain import (
    RULE_PREVIOUS_RUN_MISSING,
    RULE_PREVIOUS_RUN_NOT_SUCCESSFUL,
    RULE_PREVIOUS_RUN_SUCCEEDED,
    RULE_PREVIOUS_RUN_UNVERIFIED,
    find_real_success,
    match_job,
)
from scripts.ci_shard_rollup import ShardSummary, main, verify_rollup, write_summary
from scripts.ci_timing_shards import UBUNTU_SHARDS
from tests.ci_bookkeeping_fakes import FULL_RUN_DONE, FULL_RUN_SKIPPED, UNIT_JOB, FakeGitHub, job
from tests.test_ci_bookkeeping_chain import SHA_A, SHA_B, query
from tests.test_ci_bookkeeping_wiring import REPO_ROOT, SUMMARY_STEPS, steps_of


def write_junit(path: Path, passed: int = 0, failures: int = 0, errors: int = 0, skipped: int = 0) -> None:
    cases: list[str] = []
    for idx in range(passed):
        cases.append(f'<testcase classname="tests.m" name="test_pass_{idx}" time="0.1"/>')
    for idx in range(failures):
        cases.append(f'<testcase classname="tests.m" name="test_fail_{idx}" time="0.1"><failure/></testcase>')
    for idx in range(errors):
        cases.append(f'<testcase classname="tests.m" name="test_err_{idx}" time="0.1"><error/></testcase>')
    for idx in range(skipped):
        cases.append(f'<testcase classname="tests.m" name="test_skip_{idx}" time="0.0"><skipped/></testcase>')
    path.write_text(f'<testsuites><testsuite name="pytest">{"".join(cases)}</testsuite></testsuites>', encoding="utf-8")


def write_valid_three_shard_dir(root: Path, *, skipped: bool = False, shards: int = UBUNTU_SHARDS) -> None:
    for shard in range(1, shards + 1):
        subdir = root / f"shard-summary-{shard}"
        if skipped:
            summary = ShardSummary(
                shard=shard,
                shards=shards,
                skipped=True,
                collected_total=0,
                shard_files=(),
                tests_run=0,
                failures=0,
                errors=0,
                skipped_tests=0,
                collection_error=False,
            )
        else:
            summary = ShardSummary(
                shard=shard,
                shards=shards,
                skipped=False,
                collected_total=2 * shards,
                shard_files=(f"apps/sandbox-executor/tests/test_s{shard}.py",),
                tests_run=2,
                failures=0,
                errors=0,
                skipped_tests=0,
                collection_error=False,
            )
        write_summary(summary, subdir / "summary.json")


def test_write_summary_normal_run(tmp_path: Path) -> None:
    collection = tmp_path / "collection.txt"
    collection.write_text(
        "apps/sandbox-executor/tests/test_a.py::test_1\n"
        "apps/sandbox-executor/tests/test_a.py::test_2\n"
        "apps/sandbox-executor/tests/test_b.py::test_3\n",
        encoding="utf-8",
    )
    files = tmp_path / "shard-files.txt"
    files.write_text("./apps/sandbox-executor/tests/test_a.py\n", encoding="utf-8")
    junit = tmp_path / "report.xml"
    write_junit(junit, passed=1, skipped=1)
    output = tmp_path / "out" / "summary.json"

    stdout = io.StringIO()
    stderr = io.StringIO()
    code = main(
        [
            "write-summary",
            "--shard",
            "1",
            "--shards",
            "3",
            "--collection",
            str(collection),
            "--files",
            str(files),
            "--junit",
            str(junit),
            "--output",
            str(output),
        ],
        stdout=stdout,
        stderr=stderr,
    )
    assert code == 0, stderr.getvalue()
    loaded = ShardSummary.from_json(json.loads(output.read_text(encoding="utf-8")))
    assert loaded == ShardSummary(
        shard=1,
        shards=3,
        skipped=False,
        collected_total=3,
        shard_files=("apps/sandbox-executor/tests/test_a.py",),
        tests_run=2,
        failures=0,
        errors=0,
        skipped_tests=1,
        collection_error=False,
    )


def test_write_summary_bookkeeping_skipped(tmp_path: Path) -> None:
    output = tmp_path / "summary.json"
    code = main(["write-summary", "--shard", "2", "--shards", "3", "--skipped", "--output", str(output)])
    assert code == 0
    loaded = ShardSummary.from_json(json.loads(output.read_text(encoding="utf-8")))
    assert loaded.skipped is True
    assert loaded.shard_files == ()
    assert loaded.tests_run == 0
    assert loaded.collection_error is False


def test_write_summary_missing_junit_fails_closed(tmp_path: Path) -> None:
    collection = tmp_path / "collection.txt"
    collection.write_text("apps/sandbox-executor/tests/test_a.py::test_1\n", encoding="utf-8")
    files = tmp_path / "files.txt"
    files.write_text("apps/sandbox-executor/tests/test_a.py\n", encoding="utf-8")
    output = tmp_path / "summary.json"

    code = main(
        [
            "write-summary",
            "--shard",
            "1",
            "--shards",
            "3",
            "--collection",
            str(collection),
            "--files",
            str(files),
            "--junit",
            str(tmp_path / "missing.xml"),
            "--output",
            str(output),
        ]
    )
    assert code == 0
    loaded = ShardSummary.from_json(json.loads(output.read_text(encoding="utf-8")))
    assert loaded.tests_run == 0
    assert loaded.collection_error is True


def test_verify_passes_for_three_disjoint_complete_shards(tmp_path: Path) -> None:
    write_valid_three_shard_dir(tmp_path, shards=3)
    stdout = io.StringIO()
    stderr = io.StringIO()
    code = main(
        ["verify", "--shards-result", "success", "--expected-shards", "3", "--summary-dir", str(tmp_path)],
        stdout=stdout,
        stderr=stderr,
    )
    assert code == 0, stderr.getvalue()
    assert "3 shards, 3 files, 6 tests run" in stdout.getvalue()


def test_verify_passes_when_all_shards_bookkeeping_skipped(tmp_path: Path) -> None:
    write_valid_three_shard_dir(tmp_path, skipped=True, shards=3)
    message = verify_rollup("success", 3, tmp_path)
    assert "bookkeeping-skipped" in message


@pytest.mark.parametrize("shards_result", ["failure", "cancelled", "skipped", "timed_out", ""])
def test_verify_fails_when_shards_result_is_not_success(tmp_path: Path, shards_result: str) -> None:
    write_valid_three_shard_dir(tmp_path, shards=3)
    stderr = io.StringIO()
    code = main(
        ["verify", "--shards-result", shards_result, "--expected-shards", "3", "--summary-dir", str(tmp_path)],
        stdout=io.StringIO(),
        stderr=stderr,
    )
    assert code == 1
    assert "did not succeed" in stderr.getvalue()


def test_verify_fails_on_missing_shard_summary(tmp_path: Path) -> None:
    write_valid_three_shard_dir(tmp_path, shards=3)
    (tmp_path / "shard-summary-2" / "summary.json").unlink()
    with pytest.raises(ValueError, match="missing=\\[2\\]"):
        verify_rollup("success", 3, tmp_path)


def test_verify_fails_on_duplicate_shard_index(tmp_path: Path) -> None:
    write_valid_three_shard_dir(tmp_path, shards=3)
    duplicate = json.loads((tmp_path / "shard-summary-1" / "summary.json").read_text(encoding="utf-8"))
    (tmp_path / "shard-summary-extra").mkdir()
    (tmp_path / "shard-summary-extra" / "summary.json").write_text(json.dumps(duplicate), encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate summary for shard 1"):
        verify_rollup("success", 3, tmp_path)


def test_verify_fails_on_mixed_skipped_and_executed_shards(tmp_path: Path) -> None:
    write_valid_three_shard_dir(tmp_path, shards=3)
    write_summary(
        ShardSummary(2, 3, True, 0, (), 0, 0, 0, 0, False),
        tmp_path / "shard-summary-2" / "summary.json",
    )
    with pytest.raises(ValueError, match="Mixed skipped"):
        verify_rollup("success", 3, tmp_path)


def test_verify_fails_on_empty_shard_files(tmp_path: Path) -> None:
    write_valid_three_shard_dir(tmp_path, shards=3)
    write_summary(
        ShardSummary(2, 3, False, 6, (), 2, 0, 0, 0, False),
        tmp_path / "shard-summary-2" / "summary.json",
    )
    with pytest.raises(ValueError, match="empty file list"):
        verify_rollup("success", 3, tmp_path)


def test_verify_fails_on_collection_error(tmp_path: Path) -> None:
    write_valid_three_shard_dir(tmp_path, shards=3)
    write_summary(
        ShardSummary(3, 3, False, 6, ("apps/sandbox-executor/tests/test_s3.py",), 2, 0, 0, 0, True),
        tmp_path / "shard-summary-3" / "summary.json",
    )
    with pytest.raises(ValueError, match="collection or reporting error"):
        verify_rollup("success", 3, tmp_path)


def test_verify_fails_on_overlapping_files_between_shards(tmp_path: Path) -> None:
    write_valid_three_shard_dir(tmp_path, shards=3)
    write_summary(
        ShardSummary(2, 3, False, 6, ("apps/sandbox-executor/tests/test_s1.py",), 2, 0, 0, 0, False),
        tmp_path / "shard-summary-2" / "summary.json",
    )
    with pytest.raises(ValueError, match="overlaps files"):
        verify_rollup("success", 3, tmp_path)


def test_verify_fails_on_disagreeing_collected_total(tmp_path: Path) -> None:
    write_valid_three_shard_dir(tmp_path, shards=3)
    write_summary(
        ShardSummary(2, 3, False, 7, ("apps/sandbox-executor/tests/test_s2.py",), 2, 0, 0, 0, False),
        tmp_path / "shard-summary-2" / "summary.json",
    )
    with pytest.raises(ValueError, match="disagreed on collected_total"):
        verify_rollup("success", 3, tmp_path)


def test_verify_fails_on_short_test_count(tmp_path: Path) -> None:
    write_valid_three_shard_dir(tmp_path, shards=3)
    write_summary(
        ShardSummary(2, 3, False, 6, ("apps/sandbox-executor/tests/test_s2.py",), 1, 0, 0, 0, False),
        tmp_path / "shard-summary-2" / "summary.json",
    )
    with pytest.raises(ValueError, match="Total tests run \\(5\\) does not match collected_total \\(6\\)"):
        verify_rollup("success", 3, tmp_path)


@pytest.mark.parametrize(("failures", "errors"), [(1, 0), (0, 1)])
def test_verify_fails_on_nonzero_failures_or_errors(tmp_path: Path, failures: int, errors: int) -> None:
    write_valid_three_shard_dir(tmp_path, shards=3)
    write_summary(
        ShardSummary(1, 3, False, 6, ("apps/sandbox-executor/tests/test_s1.py",), 2, failures, errors, 0, False),
        tmp_path / "shard-summary-1" / "summary.json",
    )
    with pytest.raises(ValueError, match="failures="):
        verify_rollup("success", 3, tmp_path)


def _run_cli(*argv: str) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    return main(argv, stdout=stdout, stderr=stderr), stdout.getvalue(), stderr.getvalue()


def _two_skipped(root: Path) -> None:
    write_valid_three_shard_dir(root, skipped=True)
    (root / f"shard-summary-{UBUNTU_SHARDS}" / "summary.json").unlink()


def _duplicate_skipped(root: Path) -> None:
    write_valid_three_shard_dir(root, skipped=True)
    write_summary(ShardSummary(1, UBUNTU_SHARDS, True, 0, (), 0, 0, 0, 0, False), root / "again" / "summary.json")


def _invalid_json(root: Path) -> None:
    write_valid_three_shard_dir(root, skipped=True)
    (root / "shard-summary-2" / "summary.json").write_text("{", encoding="utf-8")


def _mixed(root: Path) -> None:
    write_valid_three_shard_dir(root)
    write_summary(
        ShardSummary(2, UBUNTU_SHARDS, True, 0, (), 0, 0, 0, 0, False), root / "shard-summary-2" / "summary.json"
    )


def _short_count(root: Path) -> None:
    write_valid_three_shard_dir(root)
    write_summary(
        ShardSummary(2, UBUNTU_SHARDS, False, 2 * UBUNTU_SHARDS, ("tests/test_s2.py",), 1, 0, 0, 0, False),
        root / "shard-summary-2" / "summary.json",
    )


def _empty_shard(root: Path) -> None:
    write_valid_three_shard_dir(root)
    write_summary(
        ShardSummary(2, UBUNTU_SHARDS, False, 2 * UBUNTU_SHARDS, (), 2, 0, 0, 0, False),
        root / "shard-summary-2" / "summary.json",
    )


def _collection_error(root: Path) -> None:
    write_valid_three_shard_dir(root)
    write_summary(
        ShardSummary(2, UBUNTU_SHARDS, False, 2 * UBUNTU_SHARDS, ("tests/test_s2.py",), 2, 0, 0, 0, True),
        root / "shard-summary-2" / "summary.json",
    )


def _overlap(root: Path) -> None:
    write_valid_three_shard_dir(root)
    write_summary(
        ShardSummary(
            2, UBUNTU_SHARDS, False, 2 * UBUNTU_SHARDS, ("apps/sandbox-executor/tests/test_s1.py",), 2, 0, 0, 0, False
        ),
        root / "shard-summary-2" / "summary.json",
    )


def test_skip_decision_is_true_for_a_green_matrix_of_skipped_shards(tmp_path: Path) -> None:
    write_valid_three_shard_dir(tmp_path, skipped=True)

    assert _run_cli("skip-decision", "--shards-result", "success", "--summary-dir", str(tmp_path)) == (
        0,
        "skip=true\n",
        "",
    )


@pytest.mark.parametrize("shards_result", ["failure", "cancelled", "skipped", "timed_out", "", "Success"])
def test_skip_decision_is_false_for_every_other_matrix_result(tmp_path: Path, shards_result: str) -> None:
    write_valid_three_shard_dir(tmp_path, skipped=True)

    code, stdout, stderr = _run_cli("skip-decision", "--shards-result", shards_result, "--summary-dir", str(tmp_path))

    assert (code, stdout) == (0, "skip=false\n")
    assert repr(shards_result) in stderr


@pytest.mark.parametrize(
    ("build", "reason"),
    [
        pytest.param(lambda root: None, f"missing={list(range(1, UBUNTU_SHARDS + 1))}", id="no summaries"),
        pytest.param(_two_skipped, f"missing=[{UBUNTU_SHARDS}]", id="two summaries"),
        pytest.param(_duplicate_skipped, "Duplicate summary", id="duplicate"),
        pytest.param(_invalid_json, "Invalid shard summary", id="invalid JSON"),
        pytest.param(_mixed, f"shards {[s for s in range(1, UBUNTU_SHARDS + 1) if s != 2]} executed", id="mixed"),
        pytest.param(
            write_valid_three_shard_dir, f"shards {list(range(1, UBUNTU_SHARDS + 1))} executed", id="executed"
        ),
    ],
)
def test_skip_decision_is_false_without_three_skipped_summaries(
    tmp_path: Path, build: Callable[[Path], None], reason: str
) -> None:
    build(tmp_path)

    code, stdout, stderr = _run_cli("skip-decision", "--shards-result", "success", "--summary-dir", str(tmp_path))

    assert (code, stdout) == (0, "skip=false\n")
    assert reason in stderr


def test_skip_decision_is_false_without_a_summary_directory(tmp_path: Path) -> None:
    code, stdout, stderr = _run_cli(
        "skip-decision", "--shards-result", "success", "--summary-dir", str(tmp_path / "absent")
    )

    assert (code, stdout) == (0, "skip=false\n")
    assert "does not exist" in stderr


def test_verify_require_executed_passes_for_three_complete_shards(tmp_path: Path) -> None:
    write_valid_three_shard_dir(tmp_path)

    code, stdout, stderr = _run_cli(
        "verify", "--require-executed", "--shards-result", "success", "--summary-dir", str(tmp_path)
    )

    assert (code, stderr) == (0, "")
    assert f"{UBUNTU_SHARDS} shards, {UBUNTU_SHARDS} files, {2 * UBUNTU_SHARDS} tests run" in stdout


@pytest.mark.parametrize(
    ("build", "reason"),
    [
        pytest.param(
            partial(write_valid_three_shard_dir, skipped=True), "executed shards are required", id="all skipped"
        ),
        pytest.param(_mixed, "Re-run all jobs", id="mixed"),
        pytest.param(_short_count, "does not match collected_total", id="short count"),
        pytest.param(_empty_shard, "empty file list", id="empty file list"),
        pytest.param(_collection_error, "collection or reporting error", id="collection error"),
        pytest.param(_overlap, "overlaps files", id="overlap"),
    ],
)
def test_verify_require_executed_fails(tmp_path: Path, build: Callable[[Path], None], reason: str) -> None:
    build(tmp_path)

    code, stdout, stderr = _run_cli(
        "verify", "--require-executed", "--shards-result", "success", "--summary-dir", str(tmp_path)
    )

    assert (code, stdout) == (1, "")
    assert reason in stderr


def test_the_default_shard_count_is_the_ubuntu_shard_count(tmp_path: Path) -> None:
    for shard in range(1, UBUNTU_SHARDS + 1):
        write_summary(
            ShardSummary(shard, UBUNTU_SHARDS, True, 0, (), 0, 0, 0, 0, False), tmp_path / f"{shard}" / "summary.json"
        )

    assert _run_cli("skip-decision", "--shards-result", "success", "--summary-dir", str(tmp_path))[1] == "skip=true\n"
    assert _run_cli("verify", "--shards-result", "success", "--summary-dir", str(tmp_path))[0] == 0


FAKE_GH = """#!/bin/sh
echo "$@" >> "$FAKE_GH_CALLS"
while [ $# -gt 1 ]; do
  [ "$1" = "--dir" ] && target="$2"
  shift
done
cp -R "$FAKE_GH_SUMMARIES/." "$target/"
exit "$FAKE_GH_EXIT"
"""
RUN_CONDITION = "${{ always() && steps.rollup.outputs.skip != 'true' }}"


@dataclass(frozen=True)
class ShardedSuite:
    workflow: str
    shard_job: str
    roll_up_job: str
    artefact_prefix: str
    report: str
    executed_step: str = ""


UNIT_SUITE = ShardedSuite("test-unit.yml", "unit-shard", "unit-ubuntu", "unit", "unit-report.xml", "Run unit tests")
SURVIVAL_SUITE = ShardedSuite(
    "test-stress.yml", "workspace-survival-shard", "workspace-survival", "survival", "survival-child-report.xml"
)
EACH_SUITE = pytest.mark.parametrize("suite", [UNIT_SUITE, SURVIVAL_SUITE], ids=["unit", "survival"])


def committed_script(workflow: str, job_key: str, step_name: str) -> str:
    step = {step.name: step for step in steps_of(workflow, job_key)}[step_name]
    script = textwrap.dedent(step.text.partition("        run: |\n")[2])
    assert script.strip()
    assert "${{" not in script, "workflow values reach the script through env"
    return script


def _run_script(script: str, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=cwd,
        env={"PATH": os.environ["PATH"], **env},
        capture_output=True,
        text=True,
        check=False,
    )


@dataclass(frozen=True)
class RollUpJob:
    skipped_unit_tests: bool
    exit_code: int
    downloads: list[str]
    log: str


def run_roll_up_job(
    tmp_path: Path, suite: ShardedSuite, summaries: Path, shards_result: str, gh_exit: int = 0
) -> RollUpJob:
    runner_temp, tools = tmp_path / "runner-temp", tmp_path / "tools"
    runner_temp.mkdir()
    tools.mkdir()
    fake_gh = tools / "gh"
    fake_gh.write_text(FAKE_GH, encoding="utf-8")
    fake_gh.chmod(0o755)
    calls, output = tmp_path / "gh-calls.txt", tmp_path / "output.txt"
    calls.touch()
    env = {
        "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_OUTPUT": str(output),
        "GITHUB_RUN_ID": "77",
        "GITHUB_REPOSITORY": "owner/repo",
        "SHARDS_RESULT": shards_result,
        "FAKE_GH_CALLS": str(calls),
        "FAKE_GH_SUMMARIES": str(summaries),
        "FAKE_GH_EXIT": str(gh_exit),
    }
    first = _run_script(committed_script(suite.workflow, suite.roll_up_job, "Verify shard roll-up"), REPO_ROOT, env)
    downloads = calls.read_text(encoding="utf-8").splitlines()
    if not suite.executed_step:
        return RollUpJob(False, first.returncode, downloads, first.stdout + first.stderr)
    assert first.returncode == 0, first.stderr
    assert output.read_text(encoding="utf-8") in ("skip=true\n", "skip=false\n")
    skipped = output.read_text(encoding="utf-8") == "skip=true\n"
    if skipped:
        return RollUpJob(True, 0, downloads, first.stdout)
    second = _run_script(committed_script(suite.workflow, suite.roll_up_job, suite.executed_step), REPO_ROOT, env)
    return RollUpJob(False, second.returncode, downloads, first.stdout + second.stdout + second.stderr)


def test_the_unit_test_step_of_the_roll_up_runs_unless_every_shard_was_skipped() -> None:
    steps = {step.name: step for step in steps_of("test-unit.yml", "unit-ubuntu")}

    assert list(steps) == ["Checkout repository", "Verify shard roll-up", "Run unit tests"]
    assert "        id: rollup\n" in steps["Verify shard roll-up"].text
    assert steps["Verify shard roll-up"].condition == "always()"
    assert steps["Run unit tests"].condition == RUN_CONDITION


@pytest.mark.parametrize("shards_result", ["failure", "cancelled", "skipped", "timed_out", ""])
@pytest.mark.parametrize("skipped", [True, False])
def test_the_roll_up_job_fails_for_every_matrix_result_but_success(
    tmp_path: Path, shards_result: str, skipped: bool
) -> None:
    summaries = tmp_path / "summaries"
    write_valid_three_shard_dir(summaries, skipped=skipped)

    job = run_roll_up_job(tmp_path, UNIT_SUITE, summaries, shards_result)

    assert (job.skipped_unit_tests, job.exit_code, job.downloads) == (False, 1, [])
    assert "did not succeed" in job.log


def test_the_roll_up_job_skips_its_unit_test_step_when_every_shard_was_skipped(tmp_path: Path) -> None:
    summaries = tmp_path / "summaries"
    write_valid_three_shard_dir(summaries, skipped=True)

    job = run_roll_up_job(tmp_path, UNIT_SUITE, summaries, "success")

    assert (job.skipped_unit_tests, job.exit_code) == (True, 0)
    assert len(job.downloads) == 1
    assert job.downloads[0].startswith("run download 77 --repo owner/repo --pattern unit-shard-summary-* --dir ")


def test_the_roll_up_job_passes_for_three_complete_shards(tmp_path: Path) -> None:
    summaries = tmp_path / "summaries"
    write_valid_three_shard_dir(summaries)

    job = run_roll_up_job(tmp_path, UNIT_SUITE, summaries, "success")

    assert (job.skipped_unit_tests, job.exit_code) == (False, 0)
    assert f"{2 * UBUNTU_SHARDS} tests run (collected {2 * UBUNTU_SHARDS})" in job.log


INCOMPLETE_EVIDENCE = pytest.mark.parametrize(
    ("build", "gh_exit", "reason"),
    [
        pytest.param(_mixed, 0, "Mixed skipped", id="mixed"),
        pytest.param(_two_skipped, 0, f"missing=[{UBUNTU_SHARDS}]", id="missing summary"),
        pytest.param(_short_count, 0, "does not match collected_total", id="short count"),
        pytest.param(_empty_shard, 0, "empty file list", id="empty shard"),
        pytest.param(_collection_error, 0, "collection or reporting error", id="collection error"),
        pytest.param(lambda root: root.mkdir(), 1, "could not be downloaded", id="failed download"),
    ],
)


@INCOMPLETE_EVIDENCE
def test_the_roll_up_job_fails_without_complete_evidence(
    tmp_path: Path, build: Callable[[Path], None], gh_exit: int, reason: str
) -> None:
    summaries = tmp_path / "summaries"
    build(summaries)

    job = run_roll_up_job(tmp_path, UNIT_SUITE, summaries, "success", gh_exit)

    assert (job.skipped_unit_tests, job.exit_code) == (False, 1)
    assert reason in job.log


def _run_summary_step(shard_root: Path, suite: ShardedSuite, bookkeeping_skip: str) -> ShardSummary:
    shutil.copytree(REPO_ROOT / "scripts", shard_root / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    env = {"BOOKKEEPING_SKIP": bookkeeping_skip, "SHARD": "2", "SHARDS": "3"}
    result = _run_script(committed_script(suite.workflow, suite.shard_job, SUMMARY_STEPS[0]), shard_root, env)
    assert result.returncode == 0, result.stderr
    upload = {step.name: step for step in steps_of(suite.workflow, suite.shard_job)}[SUMMARY_STEPS[1]]
    summary_path = f"{suite.artefact_prefix}-shard-summary/summary.json"
    assert f"          path: {summary_path}\n" in upload.text
    return ShardSummary.from_json(json.loads((shard_root / summary_path).read_text("utf-8")))


@EACH_SUITE
def test_the_summary_step_of_a_skipped_shard_writes_a_skipped_summary(tmp_path: Path, suite: ShardedSuite) -> None:
    assert _run_summary_step(tmp_path, suite, "true") == ShardSummary(2, 3, True, 0, (), 0, 0, 0, 0, False)


@EACH_SUITE
def test_the_summary_step_of_an_executed_shard_reads_the_files_of_the_test_step(
    tmp_path: Path, suite: ShardedSuite
) -> None:
    collection, shard_files = (
        tmp_path / f"{suite.artefact_prefix}-{name}.txt" for name in ("collection", "shard-files")
    )
    collection.write_text("a/test_a.py::test_1\nb/test_b.py::test_2\n", encoding="utf-8")
    shard_files.write_text("b/test_b.py\n", encoding="utf-8")
    write_junit(tmp_path / suite.report, passed=1)

    summary = _run_summary_step(tmp_path, suite, "false")

    assert summary == ShardSummary(2, 3, False, 2, ("b/test_b.py",), 1, 0, 0, 0, False)


@pytest.mark.parametrize(("answer", "skipped"), [("true", True), ("false", False)])
def test_the_decision_step_hands_the_answer_of_the_gate_job_to_the_summary_step(
    tmp_path: Path, answer: str, skipped: bool
) -> None:
    step = {step.name: step for step in steps_of("test-unit.yml", "unit-shard")}["Bookkeeping gate decision"]
    script = step.text.partition("        run: ")[2].splitlines()[0]
    output = tmp_path / "output"

    result = _run_script(script, tmp_path, {"SHARDS_SKIPPED": answer, "GITHUB_OUTPUT": str(output)})

    assert result.returncode == 0, result.stderr
    assert output.read_text(encoding="utf-8") == f"skip={answer}\n"
    assert _run_summary_step(tmp_path, UNIT_SUITE, answer).skipped is skipped


@EACH_SUITE
@pytest.mark.parametrize("bookkeeping_skip", ["false", ""])
def test_the_summary_step_reports_an_error_when_the_test_step_left_no_files(
    tmp_path: Path, suite: ShardedSuite, bookkeeping_skip: str
) -> None:
    summary = _run_summary_step(tmp_path, suite, bookkeeping_skip)

    assert (summary.skipped, summary.collection_error) == (False, True)


def _ubuntu_shard_jobs(prefix: str, markers: tuple[str | None, ...]) -> list[dict[str, object]]:
    total = len(markers)
    return [
        job(f"{prefix} (ubuntu-latest, shard {index} of {total})", marker=marker)
        for index, marker in enumerate(markers, start=1)
    ]


def _rollup_job(shard_job: str, **overrides: object) -> dict[str, object]:
    names = {"unit-shard": UNIT_JOB, "Workspace survival shard": "Workspace survival (ubuntu-latest)"}
    return job(names[shard_job], **overrides)


def test_match_job_does_not_collide_rollup_job_with_shard_jobs() -> None:
    unit_jobs = [
        job("unit (ubuntu-latest)", marker=FULL_RUN_DONE),
        *_ubuntu_shard_jobs("unit-shard", (FULL_RUN_DONE, FULL_RUN_DONE, FULL_RUN_DONE)),
    ]
    assert (match_job(unit_jobs, "unit", "ubuntu-latest") or {}).get("name") == "unit (ubuntu-latest)"
    assert (match_job(unit_jobs, "unit-shard", "shard 2 of 3") or {}).get("name") == (
        "unit-shard (ubuntu-latest, shard 2 of 3)"
    )

    survival_jobs = [
        job("Workspace survival (ubuntu-latest)", marker=FULL_RUN_DONE),
        *_ubuntu_shard_jobs("Workspace survival shard", (FULL_RUN_DONE, FULL_RUN_DONE, FULL_RUN_DONE)),
    ]
    assert (match_job(survival_jobs, "Workspace survival", "ubuntu-latest") or {}).get("name") == (
        "Workspace survival (ubuntu-latest)"
    )
    assert (match_job(survival_jobs, "Workspace survival shard", "shard 3 of 3") or {}).get("name") == (
        "Workspace survival shard (ubuntu-latest, shard 3 of 3)"
    )


@pytest.mark.parametrize("shard_job", ["unit-shard", "Workspace survival shard"])
def test_sharded_find_real_success_requires_evidence_from_every_shard(shard_job: str) -> None:
    all_three = FakeGitHub().add_run(
        49,
        SHA_B,
        *_ubuntu_shard_jobs(shard_job, (FULL_RUN_DONE, FULL_RUN_DONE, FULL_RUN_DONE)),
        _rollup_job(shard_job),
    )
    ok = find_real_success(all_three.client, query(SHA_B, job_name=shard_job, os_name="shard 1 of 3"))
    assert (ok.real_sha, ok.rule) == (SHA_B, RULE_PREVIOUS_RUN_SUCCEEDED)

    only_two = FakeGitHub().add_run(
        49,
        SHA_B,
        job(f"{shard_job} (ubuntu-latest, shard 1 of 3)", marker=FULL_RUN_DONE),
        job(f"{shard_job} (ubuntu-latest, shard 2 of 3)", marker=FULL_RUN_DONE),
        _rollup_job(shard_job),
    )
    missing = find_real_success(only_two.client, query(SHA_B, job_name=shard_job, os_name="shard 1 of 3"))
    assert (missing.real_sha, missing.rule) == (None, RULE_PREVIOUS_RUN_MISSING)

    mixed = FakeGitHub().add_run(
        49,
        SHA_B,
        *_ubuntu_shard_jobs(shard_job, (FULL_RUN_DONE, FULL_RUN_DONE, FULL_RUN_SKIPPED)),
        _rollup_job(shard_job),
    )
    unverified = find_real_success(mixed.client, query(SHA_B, job_name=shard_job, os_name="shard 1 of 3"))
    assert (unverified.real_sha, unverified.rule) == (None, RULE_PREVIOUS_RUN_UNVERIFIED)

    skipped_then_real = (
        FakeGitHub()
        .add_run(
            48,
            SHA_A,
            *_ubuntu_shard_jobs(shard_job, (FULL_RUN_DONE, FULL_RUN_DONE, FULL_RUN_DONE)),
            _rollup_job(shard_job),
        )
        .add_run(49, SHA_B, *_ubuntu_shard_jobs(shard_job, (FULL_RUN_SKIPPED, FULL_RUN_SKIPPED, FULL_RUN_SKIPPED)))
    )
    walked = find_real_success(skipped_then_real.client, query(SHA_B, job_name=shard_job, os_name="shard 2 of 3"))
    assert (walked.real_sha, walked.rule) == (SHA_A, RULE_PREVIOUS_RUN_SUCCEEDED)


@pytest.mark.parametrize("shard_job", ["unit-shard", "Workspace survival shard"])
@pytest.mark.parametrize(
    ("rollup", "rule"),
    [
        pytest.param({"conclusion": "failure"}, RULE_PREVIOUS_RUN_NOT_SUCCESSFUL, id="failed"),
        pytest.param({"conclusion": "cancelled"}, RULE_PREVIOUS_RUN_NOT_SUCCESSFUL, id="cancelled"),
        pytest.param({"conclusion": "skipped"}, RULE_PREVIOUS_RUN_NOT_SUCCESSFUL, id="skipped"),
        pytest.param({"status": "queued", "conclusion": None}, RULE_PREVIOUS_RUN_NOT_SUCCESSFUL, id="unfinished"),
        pytest.param(None, RULE_PREVIOUS_RUN_MISSING, id="missing"),
    ],
)
def test_green_shards_prove_nothing_without_a_green_roll_up(
    shard_job: str, rollup: dict[str, object] | None, rule: str
) -> None:
    rollup_jobs = [] if rollup is None else [_rollup_job(shard_job, **rollup)]
    shards = _ubuntu_shard_jobs(shard_job, (FULL_RUN_DONE, FULL_RUN_DONE, FULL_RUN_DONE))
    fake = FakeGitHub().add_run(49, SHA_B, *shards, *rollup_jobs)

    result = find_real_success(fake.client, query(SHA_B, job_name=shard_job, os_name="shard 1 of 3"))

    assert (result.real_sha, result.rule) == (None, rule)
