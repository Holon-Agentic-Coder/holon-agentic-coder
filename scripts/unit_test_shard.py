#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path, PurePath
from typing import TextIO

EMPTY_SHARD_EXIT_CODE = 2
UBUNTU_SHARDS = 3


def normalised_test_path(path: str) -> str:
    posix_path = PurePath(path.replace("\\", "/")).as_posix()
    return posix_path.removeprefix("./")


def shard_of(path: str, shards: int) -> int:
    if shards < 1:
        raise ValueError(f"shards must be at least 1, got {shards}")
    # why: the built-in hash() is salted per process, so it cannot give every CI runner the same split.
    digest = hashlib.sha256(normalised_test_path(path).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % shards + 1


def collected_test_files(lines: Iterable[str]) -> list[str]:
    test_files = set()
    for line in lines:
        test_file, separator, _ = line.strip().partition("::")
        if separator and test_file.endswith(".py"):
            test_files.add(normalised_test_path(test_file))
    return sorted(test_files)


def normalise_timings(timings: Mapping[str, float]) -> dict[str, float]:
    normalised: dict[str, float] = {}
    for raw_path, raw_seconds in timings.items():
        if isinstance(raw_seconds, bool) or not isinstance(raw_seconds, (int, float)):
            raise ValueError(f"timing for {raw_path!r} must be a finite non-negative number, got {raw_seconds!r}")
        seconds = float(raw_seconds)
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError(f"timing for {raw_path!r} must be a finite non-negative number, got {raw_seconds!r}")
        normalised[normalised_test_path(raw_path)] = seconds
    return normalised


def load_timings(path: str | Path) -> dict[str, float]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"timings file {path} must hold a JSON object")
    return normalise_timings(data)


def weighted_shard_buckets(files: Sequence[str], shards: int, timings: Mapping[str, float]) -> list[list[str]]:
    normalised = normalise_timings(timings)
    known = [path for path in files if normalised_test_path(path) in normalised]
    unknown = [path for path in files if normalised_test_path(path) not in normalised]
    weights = [0.0] * shards
    buckets: list[list[str]] = [[] for _ in range(shards)]
    for path in sorted(known, key=lambda item: (-normalised[normalised_test_path(item)], normalised_test_path(item))):
        target = min(range(shards), key=lambda index: (weights[index], index))
        buckets[target].append(path)
        weights[target] += normalised[normalised_test_path(path)]
    for path in unknown:
        buckets[shard_of(path, shards) - 1].append(path)
    return [sorted(bucket) for bucket in buckets]


def files_in_shard(
    files: Sequence[str], shard: int, shards: int, timings: Mapping[str, float] | None = None
) -> list[str]:
    if not 1 <= shard <= shards:
        raise ValueError(f"shard must be between 1 and {shards}, got {shard}")
    if timings is None:
        return [path for path in files if shard_of(path, shards) == shard]
    return weighted_shard_buckets(files, shards, timings)[shard - 1]


def parse_arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Print the test files of one unit-suite shard.")
    parser.add_argument("--shard", type=int, required=True)
    parser.add_argument("--shards", type=int, required=True)
    parser.add_argument("--timings", default=None)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> int:
    arguments = parse_arguments(argv)
    test_files = collected_test_files(stdin)
    if not test_files:
        print("The pytest collection holds no test file.", file=sys.stderr)
        return EMPTY_SHARD_EXIT_CODE
    try:
        timings = load_timings(arguments.timings) if arguments.timings else None
        shard_files = files_in_shard(test_files, arguments.shard, arguments.shards, timings=timings)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(error, file=sys.stderr)
        return EMPTY_SHARD_EXIT_CODE
    if not shard_files:
        print(f"Shard {arguments.shard} of {arguments.shards} holds no test file.", file=sys.stderr)
        return EMPTY_SHARD_EXIT_CODE
    stdout.writelines(f"{path}\n" for path in shard_files)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
