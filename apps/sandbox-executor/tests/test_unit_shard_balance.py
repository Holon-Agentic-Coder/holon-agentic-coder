from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci_timing_shards import aggregate_file_timings, classname_to_test_file
from scripts.unit_test_shard import (
    UBUNTU_SHARDS,
    collected_test_files,
    files_in_shard,
    load_timings,
    main,
    shard_of,
)
from tests.hermetic_fixtures import REPO_ROOT, UNIT_MARKER_EXPRESSION

SHARD_SCRIPT = Path(REPO_ROOT) / "scripts" / "unit_test_shard.py"
TIMINGS_FILE = Path(REPO_ROOT) / "scripts" / "unit_test_timings.json"
SYNTHETIC_ADDED_FILE = "apps/sandbox-executor/tests/test_synthetic_newly_added_unrecorded.py"


@pytest.fixture(scope="module")
def real_unit_collection_lines() -> list[str]:
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-m", UNIT_MARKER_EXPRESSION],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
    return completed.stdout.splitlines()


def partition_via_script(collection_text: str, shards: int, timings: Path | None = None) -> list[list[str]]:
    result: list[list[str]] = []
    for shard in range(1, shards + 1):
        argv = [sys.executable, str(SHARD_SCRIPT), "--shard", str(shard), "--shards", str(shards)]
        if timings is not None:
            argv.extend(["--timings", str(timings)])
        completed = subprocess.run(
            argv,
            cwd=REPO_ROOT,
            input=collection_text,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert completed.returncode == 0, completed.stderr
        result.append(completed.stdout.splitlines())
    return result


def assert_exact_partition(expected_files: list[str], buckets: list[list[str]]) -> None:
    seen: list[str] = []
    for bucket in buckets:
        assert bucket
        assert len(bucket) == len(set(bucket))
        seen.extend(bucket)
    assert len(seen) == len(set(seen))
    assert set(seen) == set(expected_files)


def test_committed_timings_are_valid_normalised_repo_files() -> None:
    timings = load_timings(TIMINGS_FILE)
    assert len(timings) >= 500
    for path, seconds in timings.items():
        assert path.endswith(".py")
        assert not path.startswith("./")
        assert "\\" not in path
        assert seconds >= 0.0


def test_real_unit_collection_partitions_disjointly_with_added_untimed_file(
    real_unit_collection_lines: list[str],
) -> None:
    files = collected_test_files(real_unit_collection_lines)
    assert files
    assert SYNTHETIC_ADDED_FILE not in files
    extended_lines = [*real_unit_collection_lines, f"{SYNTHETIC_ADDED_FILE}::test_added"]
    expected = sorted([*files, SYNTHETIC_ADDED_FILE])

    buckets = partition_via_script("\n".join(extended_lines) + "\n", UBUNTU_SHARDS, TIMINGS_FILE)
    assert_exact_partition(expected, buckets)
    expected_shard = shard_of(SYNTHETIC_ADDED_FILE, UBUNTU_SHARDS)
    assert SYNTHETIC_ADDED_FILE in buckets[expected_shard - 1]


def test_real_survival_subset_partitions_disjointly_with_added_untimed_file(
    real_unit_collection_lines: list[str],
) -> None:
    survival_lines = [line for line in real_unit_collection_lines if line.startswith("apps/sandbox-executor/tests/")]
    files = collected_test_files(survival_lines)
    assert files
    extended_lines = [*survival_lines, f"{SYNTHETIC_ADDED_FILE}::test_added"]
    expected = sorted([*files, SYNTHETIC_ADDED_FILE])

    buckets = partition_via_script("\n".join(extended_lines) + "\n", UBUNTU_SHARDS, TIMINGS_FILE)
    assert_exact_partition(expected, buckets)


def test_weighted_ubuntu_shards_are_within_five_percent_of_mean(
    real_unit_collection_lines: list[str],
) -> None:
    files = collected_test_files(real_unit_collection_lines)
    timings = load_timings(TIMINGS_FILE)
    matched = [path for path in files if path in timings]
    assert len(matched) / len(files) >= 0.90

    weighted_buckets = [
        files_in_shard(files, shard, UBUNTU_SHARDS, timings=timings) for shard in range(1, UBUNTU_SHARDS + 1)
    ]
    weighted_totals = [sum(timings.get(path, 0.0) for path in bucket) for bucket in weighted_buckets]
    mean_weight = sum(weighted_totals) / UBUNTU_SHARDS
    assert mean_weight > 0.0
    assert max(weighted_totals) <= mean_weight * 1.05

    hash_buckets = [files_in_shard(files, shard, UBUNTU_SHARDS) for shard in range(1, UBUNTU_SHARDS + 1)]
    hash_totals = [sum(timings.get(path, 0.0) for path in bucket) for bucket in hash_buckets]
    assert max(weighted_totals) <= max(hash_totals)


def test_unknown_files_use_deterministic_hash_independent_of_other_files() -> None:
    timings = {"a/test_slow.py": 100.0, "a/test_med.py": 40.0}
    unknown = "a/test_brand_new.py"
    expected_shard = shard_of(unknown, UBUNTU_SHARDS)

    small = [
        files_in_shard(["a/test_slow.py", unknown], shard, UBUNTU_SHARDS, timings=timings)
        for shard in range(1, UBUNTU_SHARDS + 1)
    ]
    larger = [
        files_in_shard(
            ["a/test_slow.py", "a/test_med.py", "a/test_other.py", unknown], shard, UBUNTU_SHARDS, timings=timings
        )
        for shard in range(1, UBUNTU_SHARDS + 1)
    ]

    assert unknown in small[expected_shard - 1]
    assert unknown in larger[expected_shard - 1]


def test_macos_two_shard_assignment_is_unchanged_without_timings(
    real_unit_collection_lines: list[str],
) -> None:
    files = collected_test_files(real_unit_collection_lines)
    collection = "\n".join(real_unit_collection_lines) + "\n"
    script_shards = partition_via_script(collection, 2, timings=None)
    expected_shards = [[path for path in files if shard_of(path, 2) == shard] for shard in (1, 2)]
    assert script_shards == expected_shards


def test_main_rejects_empty_shard_and_invalid_timings(tmp_path: Path) -> None:
    timings_path = tmp_path / "timings.json"
    timings_path.write_text(json.dumps({"a/test_only.py": 10.0}), encoding="utf-8")

    assert (
        main(
            ["--shard", "2", "--shards", "3", "--timings", str(timings_path)],
            io.StringIO("a/test_only.py::test_a\n"),
            io.StringIO(),
        )
        == 2
    )

    bad_path = tmp_path / "bad.json"
    bad_path.write_text(json.dumps({"a/test_only.py": -1.0}), encoding="utf-8")
    assert (
        main(
            ["--shard", "1", "--shards", "3", "--timings", str(bad_path)],
            io.StringIO("a/test_only.py::test_a\n"),
            io.StringIO(),
        )
        == 2
    )


def test_aggregate_file_timings_maps_class_names_to_files() -> None:
    repo = Path(REPO_ROOT)
    assert (
        classname_to_test_file("apps.sandbox-executor.tests.cli.test_doctor.TestDoctor", repo_root=repo)
        == "apps/sandbox-executor/tests/cli/test_doctor.py"
    )
    aggregated = aggregate_file_timings(
        {
            "apps.sandbox-executor.tests.cli.test_doctor.TestDoctor::test_one": 1.25,
            "apps.sandbox-executor.tests.cli.test_doctor::test_two": 2.5,
            "apps.sandbox-executor.tests.test_unit_test_shard::test_three": 0.5,
        },
        repo_root=repo,
    )
    assert aggregated == {
        "apps/sandbox-executor/tests/cli/test_doctor.py": 3.75,
        "apps/sandbox-executor/tests/test_unit_test_shard.py": 0.5,
    }
