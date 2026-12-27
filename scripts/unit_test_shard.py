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

REPO_ROOT = Path(__file__).resolve().parents[1]
EMPTY_SHARD_EXIT_CODE = 2
COLLECTION_ERROR_PREFIXES = ("ERROR collecting", "ERROR:", "Interrupted:")
COLLECTION_ERROR_FRAGMENTS = ("error during collection", "errors during collection")


def normalised_test_path(path: str) -> str:
    posix_path = PurePath(path.replace("\\", "/")).as_posix()
    return posix_path.removeprefix("./")


def shard_of(path: str, shards: int) -> int:
    if shards < 1:
        raise ValueError(f"shards must be at least 1, got {shards}")
    # why: the built-in hash() is salted per process, so it cannot give every CI runner the same split.
    digest = hashlib.sha256(normalised_test_path(path).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % shards + 1


def is_collection_error_line(line: str) -> bool:
    stripped = line.strip()
    if stripped.startswith(COLLECTION_ERROR_PREFIXES):
        return True
    test_file, separator, _ = stripped.partition("::")
    if separator and test_file.endswith(".py"):
        return False
    lowered = stripped.lower()
    return any(fragment in lowered for fragment in COLLECTION_ERROR_FRAGMENTS)


def parse_collection(lines: Iterable[str]) -> tuple[list[str], int, bool]:
    test_files: set[str] = set()
    item_count = 0
    collection_error = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(COLLECTION_ERROR_PREFIXES):
            collection_error = True
            continue
        test_file, separator, _ = stripped.partition("::")
        if separator and test_file.endswith(".py"):
            test_files.add(normalised_test_path(test_file))
            item_count += 1
            continue
        if is_collection_error_line(stripped):
            collection_error = True
    return sorted(test_files), item_count, collection_error


def collected_test_files(lines: Iterable[str]) -> list[str]:
    test_files, _, _ = parse_collection(lines)
    return test_files


def collected_test_count(lines: Iterable[str]) -> int:
    _, item_count, collection_error = parse_collection(lines)
    if collection_error:
        raise ValueError("The pytest collection reported an error.")
    return item_count


def files_in_shard(files: Sequence[str], shard: int, shards: int) -> list[str]:
    if not 1 <= shard <= shards:
        raise ValueError(f"shard must be between 1 and {shards}, got {shard}")
    return [path for path in files if shard_of(path, shards) == shard]


def load_timings(path: str | Path) -> dict[str, float]:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"Could not load timings from {path}: {error}") from error
    if not isinstance(raw, dict):
        raise ValueError(f"Timings payload in {path} must be a JSON object.")
    timings: dict[str, float] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError(f"Invalid timing entry for {key!r}: {value!r}")
        weight = float(value)
        if not math.isfinite(weight) or weight < 0.0:
            raise ValueError(f"Timing weight for {key!r} must be finite and non-negative, got {value!r}")
        timings[normalised_test_path(key)] = weight
    return timings


def weighted_files_in_shard(
    files: Sequence[str],
    shard: int,
    shards: int,
    timings: Mapping[str, float],
) -> list[str]:
    if not 1 <= shard <= shards:
        raise ValueError(f"shard must be between 1 and {shards}, got {shard}")
    unique_files = sorted({normalised_test_path(path) for path in files})
    timed = sorted(
        (path for path in unique_files if path in timings),
        key=lambda path: (-timings[path], path),
    )
    untimed = [path for path in unique_files if path not in timings]
    weights = [0.0] * shards
    buckets: list[list[str]] = [[] for _ in range(shards)]
    for path in timed:
        target = min(range(shards), key=lambda index: (weights[index], index))
        buckets[target].append(path)
        weights[target] += timings[path]
    for path in untimed:
        buckets[shard_of(path, shards) - 1].append(path)
    return sorted(buckets[shard - 1])


def require_files_under_root(files: Sequence[str]) -> None:
    missing = [path for path in files if not (REPO_ROOT / path).is_file()]
    if missing:
        raise ValueError(
            f"{len(missing)} collected test files do not exist under the repository root, first: {missing[0]}"
        )


def selected_files(files: Sequence[str], shard: int, shards: int, timings_path: str | None) -> list[str]:
    require_files_under_root(files)
    if timings_path is None:
        return files_in_shard(files, shard, shards)
    timings = load_timings(timings_path)
    if not any(path in timings for path in files):
        raise ValueError(f"No collected test file has a recorded timing in {timings_path}.")
    return weighted_files_in_shard(files, shard, shards, timings)


def parse_arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Print the test files of one unit-suite shard.")
    parser.add_argument("--shard", type=int, required=True)
    parser.add_argument("--shards", type=int, required=True)
    parser.add_argument("--timings", default=None)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> int:
    arguments = parse_arguments(argv)
    test_files, _, collection_error = parse_collection(stdin)
    if collection_error:
        print("The pytest collection reported an error.", file=sys.stderr)
        return EMPTY_SHARD_EXIT_CODE
    if not test_files:
        print("The pytest collection holds no test file.", file=sys.stderr)
        return EMPTY_SHARD_EXIT_CODE
    try:
        shard_files = selected_files(test_files, arguments.shard, arguments.shards, arguments.timings)
    except ValueError as error:
        print(error, file=sys.stderr)
        return EMPTY_SHARD_EXIT_CODE
    if not shard_files:
        print(f"Shard {arguments.shard} of {arguments.shards} holds no test file.", file=sys.stderr)
        return EMPTY_SHARD_EXIT_CODE
    stdout.writelines(f"{path}\n" for path in shard_files)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
