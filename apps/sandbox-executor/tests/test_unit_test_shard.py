from __future__ import annotations

import hashlib
import io
import re
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci_timing_shards import UBUNTU_SHARDS
from scripts.unit_test_shard import (
    collected_test_count,
    collected_test_files,
    files_in_shard,
    load_timings,
    main,
    shard_of,
    weighted_files_in_shard,
)
from tests.hermetic_fixtures import REPO_ROOT, UNIT_MARKER_EXPRESSION
from tests.test_ci_bookkeeping_wiring import job_lines, steps_of
from tests.test_required_check_names import check_names

SHARD_SCRIPT = Path(REPO_ROOT) / "scripts" / "unit_test_shard.py"
TIMINGS_FILE = Path(REPO_ROOT) / "scripts" / "unit_test_timings.json"
WORKFLOW = Path(REPO_ROOT) / ".github" / "workflows" / "test-unit.yml"
TESTS_ROOT = Path(REPO_ROOT) / "apps" / "sandbox-executor" / "tests"
SKIPPED_DIRECTORIES = {"e2e", "__pycache__"}
SHARDS = 2
EXISTING_TEST_FILE = "apps/sandbox-executor/tests/test_unit_test_shard.py"
APP_PREFIX = "apps/sandbox-executor/"
PINNED_MACOS_SHARDS = {
    "apps/sandbox-executor/tests/test_unit_test_shard.py": 1,
    "apps/sandbox-executor/tests/test_ledger_lock.py": 1,
    "apps/sandbox-executor/tests/cli/test_doctor.py": 1,
    "apps/sandbox-executor/tests/test_git.py": 2,
    "apps/sandbox-executor/tests/test_naming.py": 2,
}


def real_unit_test_files() -> list[str]:
    # why: a nested pytest collection would add ~20 s to every suite run while yielding the same file set.
    return sorted(
        path.relative_to(REPO_ROOT).as_posix()
        for path in TESTS_ROOT.rglob("test_*.py")
        if not SKIPPED_DIRECTORIES.intersection(path.relative_to(TESTS_ROOT).parts[:-1])
    )


def collection_output(files: list[str]) -> str:
    test_lines = [f"{path}::test_placeholder" for path in files]
    return "\n".join([*test_lines, "", f"{len(files)} tests collected in 1.00s", ""])


def shard_printed_by_the_script(collection: str, shard: int) -> list[str]:
    completed = subprocess.run(
        [sys.executable, str(SHARD_SCRIPT), "--shard", str(shard), "--shards", str(SHARDS)],
        cwd=REPO_ROOT,
        input=collection,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.splitlines()


def test_real_file_list_holds_this_test_file() -> None:
    assert EXISTING_TEST_FILE in real_unit_test_files()


def test_script_splits_the_real_file_list_into_two_balanced_disjoint_shards() -> None:
    files = real_unit_test_files()
    collection = collection_output(files)
    first, second = (shard_printed_by_the_script(collection, shard) for shard in (1, 2))

    assert len(first) == len(set(first))
    assert len(second) == len(set(second))
    assert not set(first) & set(second)
    assert set(first) | set(second) == set(files)
    for shard_files in (first, second):
        assert 0.4 <= len(shard_files) / len(files) <= 0.6


def test_shard_of_a_file_does_not_change_when_unrelated_files_are_added() -> None:
    files = real_unit_test_files()
    synthetic = [f"apps/sandbox-executor/tests/test_synthetic_{index}.py" for index in range(200)]
    shard_before = {path: shard_of(path, SHARDS) for path in files}

    for shard in (1, 2):
        original_members = set(files_in_shard(files, shard, SHARDS))
        grown_members = set(files_in_shard([*files, *synthetic], shard, SHARDS))
        assert grown_members & set(files) == original_members
    assert {path: shard_of(path, SHARDS) for path in files} == shard_before


@pytest.mark.parametrize("shards", [1, 2, 3])
def test_shard_of_is_numbered_from_one(shards: int) -> None:
    assert {shard_of(path, shards) for path in real_unit_test_files()} <= set(range(1, shards + 1))


def test_shard_of_ignores_a_leading_dot_slash() -> None:
    assert shard_of("./a/test_x.py", SHARDS) == shard_of("a/test_x.py", SHARDS)


def test_shard_of_refuses_zero_shards() -> None:
    with pytest.raises(ValueError):
        shard_of("a/test_x.py", 0)


def test_collection_parser_keeps_unique_files_only() -> None:
    lines = [
        "a/test_x.py::test_one",
        "a/test_x.py::test_two[a::b]",
        "b/test_y.py::TestCase::test_three",
        "",
        "PytestWarning: something::odd",
        "9531/9552 tests collected (21 deselected) in 19.01s",
    ]

    assert collected_test_files(lines) == ["a/test_x.py", "b/test_y.py"]


def test_main_refuses_an_empty_collection() -> None:
    stdout = io.StringIO()

    assert main(["--shard", "1", "--shards", "2"], io.StringIO("no tests ran in 0.01s\n"), stdout) == 2
    assert stdout.getvalue() == ""


def test_main_refuses_a_shard_out_of_range() -> None:
    collection = io.StringIO(collection_output(real_unit_test_files()))

    assert main(["--shard", "3", "--shards", "2"], collection, io.StringIO()) == 2


def unit_test_commands(job_key: str) -> list[str]:
    step = {step.name: step for step in steps_of(WORKFLOW.name, job_key)}["Run unit tests"]
    return [line.strip() for line in step.text.partition("        run: |\n")[2].splitlines() if line.strip()]


def expected_unit_test_commands(timings: str) -> list[str]:
    return [
        "uv sync --locked",
        f'uv run pytest --collect-only -q -m "{UNIT_MARKER_EXPRESSION}" > unit-collection.txt',
        'python3 scripts/unit_test_shard.py --shard "${{ matrix.shard }}" --shards "${{ matrix.shards }}"'
        f"{timings} < unit-collection.txt > unit-shard-files.txt",
        f'uv run pytest -n auto --dist worksteal -v -l --tb=short -m "{UNIT_MARKER_EXPRESSION}"'
        " --junitxml=unit-report.xml @unit-shard-files.txt",
    ]


def test_workflow_runs_two_macos_shards_split_by_hash() -> None:
    job = "\n".join(job_lines(WORKFLOW.read_text(encoding="utf-8"), "unit"))

    assert "        os: [macos-latest]\n        shard: [1, 2]\n" in job
    assert "          - os: macos-latest\n            timing-min-delta: 150\n            shards: 2\n" in job
    for shard in (1, 2):
        assert (
            f"          - os: macos-latest\n            shard: {shard}\n"
            f"            timing-job: unit-shard-{shard}\n            gate-leg: shard {shard} of 2\n"
        ) in job
    assert unit_test_commands("unit") == expected_unit_test_commands("")


def test_workflow_splits_the_ubuntu_suite_by_recorded_timings() -> None:
    job = "\n".join(job_lines(WORKFLOW.read_text(encoding="utf-8"), "unit-shard"))
    names = check_names("unit-shard", job.splitlines()[1:])

    assert "        os: [ubuntu-latest]\n" in job
    assert f"        shard: {list(range(1, UBUNTU_SHARDS + 1))}\n" in job
    assert re.findall(r"^            shards: (.+)$", job, flags=re.MULTILINE) == [str(UBUNTU_SHARDS)]
    assert names == [
        f"unit-shard (ubuntu-latest, shard {shard} of {UBUNTU_SHARDS})" for shard in range(1, UBUNTU_SHARDS + 1)
    ]
    assert unit_test_commands("unit-shard") == expected_unit_test_commands(
        f" --timings {TIMINGS_FILE.relative_to(REPO_ROOT).as_posix()}"
    )


def test_workflow_keeps_timing_records_and_baselines_per_macos_shard() -> None:
    job = "\n".join(job_lines(WORKFLOW.read_text(encoding="utf-8"), "unit"))

    assert '--workflow test-unit --job "${{ matrix.timing-job }}" --os "${{ matrix.os }}"' in job
    assert "name: ci-timing-test-unit-${{ matrix.timing-job }}-${{ matrix.os }}" in job


def independent_macos_shard(path: str) -> int:
    return int(hashlib.sha256(path.encode()).hexdigest()[:16], 16) % 2 + 1


@pytest.mark.parametrize(("path", "shard"), PINNED_MACOS_SHARDS.items())
def test_macos_shard_number_of_a_known_file_is_pinned(path: str, shard: int) -> None:
    assert shard_of(path, 2) == shard


def test_macos_two_shard_hash_split_is_unchanged_without_timings() -> None:
    files = real_unit_test_files()
    collection = collection_output(files)
    for shard in (1, 2):
        stdout = io.StringIO()
        assert main(["--shard", str(shard), "--shards", "2"], io.StringIO(collection), stdout) == 0
        expected = [path for path in files if independent_macos_shard(path) == shard]
        assert stdout.getvalue().splitlines() == expected
        assert files_in_shard(files, shard, 2) == expected


def test_weighted_three_shard_partition_is_disjoint_non_empty_and_complete() -> None:
    files = real_unit_test_files()
    collection = collection_output(files)
    shard_lists: list[list[str]] = []
    for shard in range(1, UBUNTU_SHARDS + 1):
        stdout = io.StringIO()
        argv = ["--shard", str(shard), "--shards", str(UBUNTU_SHARDS), "--timings", str(TIMINGS_FILE)]
        assert main(argv, io.StringIO(collection), stdout) == 0
        assigned = stdout.getvalue().splitlines()
        assert assigned
        assert len(assigned) == len(set(assigned))
        shard_lists.append(assigned)
    seen: set[str] = set()
    for assigned in shard_lists:
        assert not seen.intersection(assigned)
        seen.update(assigned)
    assert seen == set(files)


def test_unknown_file_uses_hash_fallback_without_shifting_timed_files() -> None:
    files = real_unit_test_files()
    timings = load_timings(TIMINGS_FILE)
    synthetic = "apps/sandbox-executor/tests/test_brand_new_synthetic_file.py"
    assert synthetic not in timings
    shards = range(1, UBUNTU_SHARDS + 1)
    before = {shard: weighted_files_in_shard(files, shard, UBUNTU_SHARDS, timings) for shard in shards}
    after = {shard: weighted_files_in_shard([*files, synthetic], shard, UBUNTU_SHARDS, timings) for shard in shards}
    expected_shard = shard_of(synthetic, UBUNTU_SHARDS)
    for shard in shards:
        if shard == expected_shard:
            assert set(after[shard]) == set(before[shard]) | {synthetic}
        else:
            assert after[shard] == before[shard]


@pytest.mark.parametrize(
    "error_line",
    [
        "ERROR collecting apps/sandbox-executor/tests/test_broken.py",
        "Interrupted: 1 error during collection",
        "ERROR: file or directory not found: missing.py",
        "1 error during collection in 0.10s",
    ],
)
def test_collection_error_exits_with_code_two(error_line: str) -> None:
    lines = ["apps/sandbox-executor/tests/test_ok.py::test_one\n", f"{error_line}\n"]
    with pytest.raises(ValueError, match="collection"):
        collected_test_count(lines)
    stdout = io.StringIO()
    assert main(["--shard", "1", "--shards", "3"], io.StringIO("".join(lines)), stdout) == 2
    assert stdout.getvalue() == ""


def test_parametrized_node_id_with_collection_error_text_is_not_an_error() -> None:
    test_file = EXISTING_TEST_FILE
    lines = [
        f"{test_file}::test_collection_error_exits_with_code_two[Interrupted: 1 error during collection]\n",
        f"{test_file}::test_collection_error_exits_with_code_two[ERROR collecting test_broken.py]\n",
        "2 tests collected in 0.50s\n",
    ]
    assert collected_test_files(lines) == [test_file]
    assert collected_test_count(lines) == 2
    stdout = io.StringIO()
    assert main(["--shard", "1", "--shards", "1"], io.StringIO("".join(lines)), stdout) == 0
    assert stdout.getvalue().splitlines() == [test_file]


def test_empty_selected_shard_exits_with_code_two() -> None:
    collection = f"{EXISTING_TEST_FILE}::test_one\n"
    codes = [
        main(["--shard", str(shard), "--shards", "3"], io.StringIO(collection), io.StringIO()) for shard in (1, 2, 3)
    ]
    assert codes.count(0) == 1
    assert codes.count(2) == 2


@pytest.mark.parametrize(
    "payload",
    [
        "{not json",
        "[]",
        '{"a/test_x.py": -1.0}',
        '{"a/test_x.py": true}',
        '{"a/test_x.py": "fast"}',
    ],
)
def test_malformed_timings_and_negative_weights_exit_with_code_two(tmp_path: Path, payload: str) -> None:
    timings_path = tmp_path / "bad_timings.json"
    timings_path.write_text(payload, encoding="utf-8")
    with pytest.raises(ValueError):
        load_timings(timings_path)
    collection = f"{EXISTING_TEST_FILE}::test_one\n"
    stdout = io.StringIO()
    argv = ["--shard", "1", "--shards", "2", "--timings", str(timings_path)]
    assert main(argv, io.StringIO(collection), stdout) == 2
    assert stdout.getvalue() == ""


def test_missing_timings_file_exits_with_code_two(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.json"
    with pytest.raises(ValueError):
        load_timings(missing)
    stdout = io.StringIO()
    argv = ["--shard", "1", "--shards", "2", "--timings", str(missing)]
    assert main(argv, io.StringIO(f"{EXISTING_TEST_FILE}::test_one\n"), stdout) == 2
    assert stdout.getvalue() == ""


TIMINGS_ARGUMENTS = pytest.mark.parametrize("timings_arguments", [[], ["--timings", str(TIMINGS_FILE)]])


@TIMINGS_ARGUMENTS
def test_collection_paths_from_the_repository_root_are_all_listed(timings_arguments: list[str]) -> None:
    files = real_unit_test_files()
    listed: list[str] = []
    for shard in range(1, UBUNTU_SHARDS + 1):
        stdout = io.StringIO()
        argv = ["--shard", str(shard), "--shards", str(UBUNTU_SHARDS), *timings_arguments]
        assert main(argv, io.StringIO(collection_output(files)), stdout) == 0
        listed.extend(stdout.getvalue().splitlines())
    assert sorted(listed) == files


@TIMINGS_ARGUMENTS
def test_collection_paths_relative_to_the_app_exit_with_code_two(
    capsys: pytest.CaptureFixture[str], timings_arguments: list[str]
) -> None:
    app_relative = [path.removeprefix(APP_PREFIX) for path in real_unit_test_files()]
    assert all(path.startswith("tests/") for path in app_relative)
    stdout = io.StringIO()
    argv = ["--shard", "1", "--shards", str(UBUNTU_SHARDS), *timings_arguments]
    assert main(argv, io.StringIO(collection_output(app_relative)), stdout) == 2
    assert stdout.getvalue() == ""
    assert "do not exist under the repository root" in capsys.readouterr().err


@pytest.mark.parametrize("shard", range(1, UBUNTU_SHARDS + 1))
def test_one_missing_file_in_the_collection_fails_every_shard(capsys: pytest.CaptureFixture[str], shard: int) -> None:
    missing = "apps/sandbox-executor/tests/test_absent_from_the_repository.py"
    stdout = io.StringIO()
    argv = ["--shard", str(shard), "--shards", str(UBUNTU_SHARDS)]
    assert main(argv, io.StringIO(collection_output([*real_unit_test_files(), missing])), stdout) == 2
    assert stdout.getvalue() == ""
    assert missing in capsys.readouterr().err


def test_collection_without_any_recorded_timing_exits_with_code_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    timings_path = tmp_path / "timings.json"
    timings_path.write_text('{"apps/sandbox-executor/tests/test_other.py": 1.0}', encoding="utf-8")
    stdout = io.StringIO()
    argv = ["--shard", "1", "--shards", "1", "--timings", str(timings_path)]
    assert main(argv, io.StringIO(f"{EXISTING_TEST_FILE}::test_one\n"), stdout) == 2
    assert stdout.getvalue() == ""
    assert "No collected test file has a recorded timing" in capsys.readouterr().err


def test_shard_holding_only_files_without_a_timing_still_lists_them(tmp_path: Path) -> None:
    files = real_unit_test_files()
    untimed = next(path for path in files if shard_of(path, 2) == 2)
    timed = next(path for path in files if path != untimed)
    timings_path = tmp_path / "timings.json"
    timings_path.write_text(f'{{"{timed}": 1.0}}', encoding="utf-8")
    stdout = io.StringIO()
    argv = ["--shard", "2", "--shards", "2", "--timings", str(timings_path)]
    assert main(argv, io.StringIO(collection_output(sorted([timed, untimed]))), stdout) == 0
    assert stdout.getvalue().splitlines() == [untimed]
