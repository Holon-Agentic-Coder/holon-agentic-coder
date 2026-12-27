from __future__ import annotations

from pathlib import Path

from scripts.ci_timing_shards import UBUNTU_SHARDS
from scripts.unit_test_shard import files_in_shard, load_timings, shard_of, weighted_files_in_shard
from tests.hermetic_fixtures import REPO_ROOT

TIMINGS_FILE = Path(REPO_ROOT) / "scripts" / "unit_test_timings.json"


def test_committed_timings_paths_exist_in_repository() -> None:
    timings = load_timings(TIMINGS_FILE)
    assert timings
    missing = [path for path in timings if not (Path(REPO_ROOT) / path).is_file()]
    assert missing == []


def test_committed_timings_balance_three_shards_within_five_percent_of_mean() -> None:
    timings = load_timings(TIMINGS_FILE)
    files = sorted(timings)
    weights = [
        sum(timings[path] for path in weighted_files_in_shard(files, shard, UBUNTU_SHARDS, timings))
        for shard in range(1, UBUNTU_SHARDS + 1)
    ]
    mean_weight = sum(weights) / UBUNTU_SHARDS
    assert mean_weight > 0
    assert max(weights) <= mean_weight * 1.05, f"shard weights {weights} exceed 5% above mean {mean_weight:.2f}"


def test_skewed_durations_stay_balanced_under_lpt_where_hash_split_skews() -> None:
    candidates = [f"apps/sandbox-executor/tests/test_skew_{index}.py" for index in range(120)]
    heavy = [path for path in candidates if shard_of(path, UBUNTU_SHARDS) == 1][:3]
    light = [path for path in candidates if path not in heavy][:27]
    timings = {**dict.fromkeys(heavy, 30.0), **dict.fromkeys(light, 1.0)}
    files = sorted(timings)

    hash_weights = [
        sum(timings[path] for path in files_in_shard(files, shard, UBUNTU_SHARDS))
        for shard in range(1, UBUNTU_SHARDS + 1)
    ]
    lpt_weights = [
        sum(timings[path] for path in weighted_files_in_shard(files, shard, UBUNTU_SHARDS, timings))
        for shard in range(1, UBUNTU_SHARDS + 1)
    ]
    mean_weight = sum(timings.values()) / UBUNTU_SHARDS
    assert max(hash_weights) > mean_weight * 1.22
    assert max(lpt_weights) <= mean_weight * 1.05
