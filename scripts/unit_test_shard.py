#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path, PurePath
from typing import TextIO

try:
    from scripts.ci_timing_shards import assign_weighted_shards, load_timings
except ModuleNotFoundError:
    from ci_timing_shards import assign_weighted_shards, load_timings

EMPTY_SHARD_EXIT_CODE = 2
_COLLECTION_ERROR_PATTERN = re.compile(r"^(?:ERROR\b|INTERNALERROR>|INTERRUPTED\b)|\b\d+\s+errors?\s+in\b")


def normalised_test_path(path: str) -> str:
    posix_path = PurePath(path.replace("\\", "/")).as_posix()
    return posix_path.removeprefix("./")


def shard_of(path: str, shards: int) -> int:
    if shards < 1:
        raise ValueError(f"shards must be at least 1, got {shards}")
    # why: the built-in hash() is salted per process, so it cannot give every CI runner the same split.
    digest = hashlib.sha256(normalised_test_path(path).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % shards + 1


def collected_test_counts(lines: Iterable[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for line in lines:
        test_file, separator, _ = line.strip().partition("::")
        if separator and test_file.endswith(".py"):
            normalised = normalised_test_path(test_file)
            counts[normalised] = counts.get(normalised, 0) + 1
    return dict(sorted(counts.items()))


def collected_test_files(lines: Iterable[str]) -> list[str]:
    test_files = set()
    for line in lines:
        test_file, separator, _ = line.strip().partition("::")
        if separator and test_file.endswith(".py"):
            test_files.add(normalised_test_path(test_file))
    return sorted(test_files)


def files_in_shard(
    files: Sequence[str],
    shard: int,
    shards: int,
    timings: Mapping[str, float] | None = None,
) -> list[str]:
    if not 1 <= shard <= shards:
        raise ValueError(f"shard must be between 1 and {shards}, got {shard}")
    if timings is None:
        return [path for path in files if shard_of(path, shards) == shard]
    return assign_weighted_shards(files, shards, timings, shard_of)[shard]


def parse_arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Print the test files of one unit-suite shard.")
    parser.add_argument("--shard", type=int, required=True)
    parser.add_argument("--shards", type=int, required=True)
    parser.add_argument("--timings", default="")
    parser.add_argument("--summary-out", default="")
    return parser.parse_args(argv)


def _write_summary(
    path: str,
    shard: int,
    shards: int,
    counts: Mapping[str, int],
    shard_files: Sequence[str],
) -> None:
    payload = {
        "shard": shard,
        "shards": shards,
        "full_collection_files": len(counts),
        "full_collection_tests": sum(counts.values()),
        "shard_files": len(shard_files),
        "shard_collected_tests": sum(counts[file_path] for file_path in shard_files),
    }
    Path(path).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def main(argv: Sequence[str] | None = None, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> int:
    arguments = parse_arguments(argv)
    lines = list(stdin)
    if any(_COLLECTION_ERROR_PATTERN.search(line.strip()) for line in lines):
        print("The pytest collection reported an error.", file=sys.stderr)
        return EMPTY_SHARD_EXIT_CODE
    counts = collected_test_counts(lines)
    test_files = list(counts)
    if not test_files:
        print("The pytest collection holds no test file.", file=sys.stderr)
        return EMPTY_SHARD_EXIT_CODE
    try:
        timings = load_timings(arguments.timings) if arguments.timings else None
        shard_files = files_in_shard(test_files, arguments.shard, arguments.shards, timings=timings)
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return EMPTY_SHARD_EXIT_CODE
    if not shard_files:
        print(f"Shard {arguments.shard} of {arguments.shards} holds no test file.", file=sys.stderr)
        return EMPTY_SHARD_EXIT_CODE
    if arguments.summary_out:
        _write_summary(arguments.summary_out, arguments.shard, arguments.shards, counts, shard_files)
    stdout.writelines(f"{path}\n" for path in shard_files)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
