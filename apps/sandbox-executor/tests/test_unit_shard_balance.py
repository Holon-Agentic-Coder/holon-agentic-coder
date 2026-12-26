from __future__ import annotations

import statistics
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from scripts.ci_timing_shards import (
    DEFAULT_TIMINGS_PATH,
    UBUNTU_SHARD_COUNT,
    assign_weighted_shards,
    load_timings,
    shard_weights,
)
from scripts.unit_test_shard import files_in_shard, shard_of
from tests.hermetic_fixtures import REPO_ROOT
from tests.test_unit_test_shard import real_unit_test_files

TIMINGS_FILE = Path(REPO_ROOT) / DEFAULT_TIMINGS_PATH
SURVIVAL_PREFIX = "apps/sandbox-executor/tests/"


def assert_complete_disjoint_partition(files: Sequence[str], buckets: Mapping[int, Sequence[str]], shards: int) -> None:
    assert set(buckets) == set(range(1, shards + 1))
    seen: list[str] = []
    for shard in range(1, shards + 1):
        members = list(buckets[shard])
        assert members, f"shard {shard} is empty"
        assert len(members) == len(set(members)), f"duplicate file in shard {shard}"
        seen.extend(members)
    assert len(seen) == len(set(seen)), "a file appeared in more than one shard"
    assert set(seen) == set(files), "union of shards does not equal the full collection"


def test_partition_guard_fails_when_a_file_is_missing_or_duplicated() -> None:
    files = ["a/test_1.py", "a/test_2.py", "a/test_3.py"]
    missing = {1: ["a/test_1.py"], 2: ["a/test_2.py"], 3: ["a/test_2.py"]}
    duplicated = {1: ["a/test_1.py", "a/test_2.py"], 2: ["a/test_2.py"], 3: ["a/test_3.py"]}

    with pytest.raises(AssertionError):
        assert_complete_disjoint_partition(files, missing, 3)
    with pytest.raises(AssertionError):
        assert_complete_disjoint_partition(files, duplicated, 3)


def test_weighted_shards_partition_the_real_unit_and_survival_collections() -> None:
    timings = load_timings(TIMINGS_FILE)
    real_files = real_unit_test_files()
    survival_files = [path for path in real_files if path.startswith(SURVIVAL_PREFIX)]

    unit_buckets = assign_weighted_shards(real_files, UBUNTU_SHARD_COUNT, timings, shard_of)
    survival_buckets = assign_weighted_shards(survival_files, UBUNTU_SHARD_COUNT, timings, shard_of)

    assert_complete_disjoint_partition(real_files, unit_buckets, UBUNTU_SHARD_COUNT)
    assert_complete_disjoint_partition(survival_files, survival_buckets, UBUNTU_SHARD_COUNT)


def test_unknown_file_added_after_timings_is_placed_deterministically_by_hash() -> None:
    timings = load_timings(TIMINGS_FILE)
    base_files = sorted(timings)
    added = "apps/sandbox-executor/tests/test_future_unrecorded_feature.py"
    assert added not in timings

    before = assign_weighted_shards(base_files, UBUNTU_SHARD_COUNT, timings, shard_of)
    after = assign_weighted_shards([*base_files, added], UBUNTU_SHARD_COUNT, timings, shard_of)

    assert_complete_disjoint_partition([*base_files, added], after, UBUNTU_SHARD_COUNT)
    expected_shard = shard_of(added, UBUNTU_SHARD_COUNT)
    assert added in after[expected_shard]
    for shard in range(1, UBUNTU_SHARD_COUNT + 1):
        assert [path for path in after[shard] if path != added] == before[shard]


def test_heaviest_recorded_shard_is_within_five_percent_of_mean() -> None:
    timings = load_timings(TIMINGS_FILE)
    assert len(timings) >= 100
    all_files = sorted(timings)
    survival_files = [path for path in all_files if path.startswith(SURVIVAL_PREFIX)]

    for files in (all_files, survival_files):
        buckets = assign_weighted_shards(files, UBUNTU_SHARD_COUNT, timings, shard_of)
        weights = shard_weights(buckets, timings)
        mean_weight = statistics.fmean(weights.values())
        assert mean_weight > 0.0
        assert max(weights.values()) <= mean_weight * 1.05, weights


def test_weighted_assignment_balances_skewed_timings_where_hash_only_is_imbalanced() -> None:
    files = [f"apps/sandbox-executor/tests/test_skew_{index}.py" for index in range(18)]
    shard_one_files = [path for path in files if shard_of(path, UBUNTU_SHARD_COUNT) == 1]
    assert len(shard_one_files) >= 3
    timings = {path: 40.0 if path in shard_one_files[:3] else 1.0 for path in files}

    hash_buckets = {
        shard: files_in_shard(files, shard, UBUNTU_SHARD_COUNT) for shard in range(1, UBUNTU_SHARD_COUNT + 1)
    }
    hash_weights = shard_weights(hash_buckets, timings)
    hash_mean = statistics.fmean(hash_weights.values())
    assert max(hash_weights.values()) > hash_mean * 1.22

    weighted_buckets = assign_weighted_shards(files, UBUNTU_SHARD_COUNT, timings, shard_of)
    weighted_weights = shard_weights(weighted_buckets, timings)
    weighted_mean = statistics.fmean(weighted_weights.values())
    assert max(weighted_weights.values()) <= weighted_mean * 1.05


def test_macos_two_shard_assignment_is_unchanged_without_timings() -> None:
    files = real_unit_test_files()
    for shard in (1, 2):
        expected = [path for path in files if shard_of(path, 2) == shard]
        assert files_in_shard(files, shard, 2) == expected
