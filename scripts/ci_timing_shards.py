#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
import sys
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path, PurePath

UBUNTU_SHARD_COUNT = 3
DEFAULT_TIMINGS_PATH = "scripts/unit_test_timings.json"


def _normalised_path(path: str) -> str:
    posix_path = PurePath(path.replace("\\", "/")).as_posix()
    return posix_path.removeprefix("./")


def load_timings(path: str | Path) -> dict[str, float]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"timings file must contain a JSON object: {path}")
    timings: dict[str, float] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"timing key must be a non-empty string: {key!r}")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"timing value for {key!r} must be a number, got {value!r}")
        duration = float(value)
        if not math.isfinite(duration) or duration < 0.0:
            raise ValueError(f"timing value for {key!r} must be finite and non-negative, got {value!r}")
        timings[_normalised_path(key)] = duration
    return timings


def assign_weighted_shards(
    files: Sequence[str],
    shards: int,
    timings: Mapping[str, float],
    hash_fallback: Callable[[str, int], int],
) -> dict[int, list[str]]:
    if shards < 1:
        raise ValueError(f"shards must be at least 1, got {shards}")
    known: list[tuple[str, str]] = []
    unknown: list[str] = []
    for path in files:
        normalised = _normalised_path(path)
        if normalised in timings:
            known.append((path, normalised))
        else:
            unknown.append(path)
    known.sort(key=lambda item: (timings[item[1]], item[1]), reverse=True)
    buckets: dict[int, list[str]] = {shard: [] for shard in range(1, shards + 1)}
    weights: dict[int, float] = dict.fromkeys(range(1, shards + 1), 0.0)
    for path, normalised in known:
        target = min(range(1, shards + 1), key=lambda shard: (weights[shard], shard))
        buckets[target].append(path)
        weights[target] += timings[normalised]
    for path in unknown:
        target = hash_fallback(path, shards)
        buckets[target].append(path)
    return {shard: sorted(items) for shard, items in buckets.items()}


def shard_weights(
    buckets: Mapping[int, Sequence[str]],
    timings: Mapping[str, float],
) -> dict[int, float]:
    return {shard: sum(timings.get(_normalised_path(path), 0.0) for path in paths) for shard, paths in buckets.items()}


def _module_suffixes(file_path: str) -> list[str]:
    dotted = _normalised_path(file_path).removesuffix(".py").replace("/", ".")
    parts = dotted.split(".")
    return [".".join(parts[index:]) for index in range(len(parts))]


def _build_collection_index(collection_lines: Iterable[str]) -> tuple[list[str], dict[str, set[str]]]:
    files: set[str] = set()
    for line in collection_lines:
        test_file, separator, _ = line.strip().partition("::")
        if separator and test_file.endswith(".py"):
            files.add(_normalised_path(test_file))
    sorted_files = sorted(files)
    suffix_map: dict[str, set[str]] = {}
    for file_path in sorted_files:
        for suffix in _module_suffixes(file_path):
            suffix_map.setdefault(suffix, set()).add(file_path)
    return sorted_files, suffix_map


def _resolve_testcase_file(
    testcase: ET.Element,
    suffix_map: Mapping[str, set[str]],
    known_files: set[str],
) -> str | None:
    file_attr = testcase.attrib.get("file")
    if file_attr:
        normalised = _normalised_path(file_attr)
        if normalised in known_files:
            return normalised
    classname = testcase.attrib.get("classname", "").strip()
    if not classname:
        return None
    parts = classname.split(".")
    # why: pytest appends class names to the dotted module path in JUnit classname attributes.
    for end in range(len(parts), 0, -1):
        candidate = ".".join(parts[:end])
        matches = suffix_map.get(candidate)
        if matches and len(matches) == 1:
            return next(iter(matches))
    return None


def timings_from_junit(junit_path: str | Path, collection_lines: Iterable[str]) -> dict[str, float]:
    collected_files, suffix_map = _build_collection_index(collection_lines)
    known_files = set(collected_files)
    totals: dict[str, float] = dict.fromkeys(collected_files, 0.0)
    tree = ET.parse(junit_path)
    root = tree.getroot()
    for testcase in root.iter("testcase"):
        resolved = _resolve_testcase_file(testcase, suffix_map, known_files)
        if resolved is None:
            continue
        raw_time = testcase.attrib.get("time", "0")
        duration = max(0.0, float(raw_time))
        totals[resolved] += duration
    return {file_path: round(totals[file_path], 6) for file_path in sorted(totals)}


def write_timings(path: str | Path, timings: Mapping[str, float]) -> None:
    ordered = {key: round(float(timings[key]), 6) for key in sorted(timings)}
    Path(path).write_text(json.dumps(ordered, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def parse_arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build per-file unit test timings from JUnit XML.")
    parser.add_argument("--junit", required=True)
    parser.add_argument("--collection", required=True)
    parser.add_argument("--output", default=DEFAULT_TIMINGS_PATH)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    arguments = parse_arguments(argv)
    collection_lines = Path(arguments.collection).read_text(encoding="utf-8").splitlines()
    timings = timings_from_junit(arguments.junit, collection_lines)
    if not timings:
        print("No collected test files found to record timings.", file=sys.stderr)
        return 2
    write_timings(arguments.output, timings)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
