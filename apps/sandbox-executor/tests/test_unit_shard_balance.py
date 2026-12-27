from __future__ import annotations

import io
import os
import subprocess
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from scripts.ci_timing_shards import UBUNTU_SHARDS
from scripts.unit_test_shard import (
    collected_test_files,
    files_in_shard,
    load_timings,
    main,
    shard_of,
    weighted_files_in_shard,
)
from tests.hermetic_fixtures import REPO_ROOT, UNIT_MARKER_EXPRESSION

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


def files_not_in_exactly_one_shard(
    files: Sequence[str], shards: Sequence[Sequence[str]]
) -> tuple[list[str], list[str]]:
    placed = Counter(path for shard in shards for path in shard)
    return [path for path in files if not placed[path]], sorted(path for path, count in placed.items() if count > 1)


def test_the_partition_check_reports_a_file_in_no_shard() -> None:
    assert files_not_in_exactly_one_shard(["a.py", "b.py", "c.py"], [["a.py"], ["c.py"]]) == (["b.py"], [])


def test_the_partition_check_reports_a_file_in_two_shards() -> None:
    assert files_not_in_exactly_one_shard(["a.py", "b.py"], [["a.py", "b.py"], ["b.py"]]) == ([], ["b.py"])


def _collected_unit_suite() -> str:
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-m", UNIT_MARKER_EXPRESSION],
        cwd=REPO_ROOT,
        env={name: value for name, value in os.environ.items() if not name.startswith("PYTEST_")},
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    assert completed.returncode == 0, f"{completed.stdout[-2000:]}\n{completed.stderr[-2000:]}"
    return completed.stdout


def _printed_shard(collection: str, shard: int) -> list[str]:
    stdout = io.StringIO()
    arguments = ["--shard", str(shard), "--shards", str(UBUNTU_SHARDS), "--timings", str(TIMINGS_FILE)]
    assert main(arguments, io.StringIO(collection), stdout) == 0
    return stdout.getvalue().splitlines()


def test_the_collected_unit_suite_is_split_into_shards_without_a_gap_or_an_overlap() -> None:
    collection = _collected_unit_suite()
    files = collected_test_files(collection.splitlines())
    numbers = range(1, UBUNTU_SHARDS + 1)
    shards = [_printed_shard(collection, shard) for shard in numbers]

    assert files_not_in_exactly_one_shard(files, shards) == ([], [])
    assert all(shards)
    assert {path for shard in shards for path in shard} == set(files)

    timings = load_timings(TIMINGS_FILE)
    added = "apps/sandbox-executor/tests/test_added_without_a_timing.py"
    assert added not in timings
    grown = [weighted_files_in_shard([*files, added], shard, UBUNTU_SHARDS, timings) for shard in numbers]

    assert files_not_in_exactly_one_shard([*files, added], grown) == ([], [])
    assert [shard for shard, paths in zip(numbers, grown, strict=True) if added in paths] == [
        shard_of(added, UBUNTU_SHARDS)
    ]
    assert [[path for path in paths if path != added] for paths in grown] == shards
