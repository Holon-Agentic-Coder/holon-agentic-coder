#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Sequence
from pathlib import Path

try:
    from scripts.unit_test_shard import normalised_test_path
except ImportError:  # why: running as a script file puts only scripts/ on sys.path
    from unit_test_shard import normalised_test_path


def count_collection_by_file(lines: Iterable[str]) -> tuple[dict[str, int], int]:
    counts: dict[str, int] = {}
    total = 0
    for line in lines:
        test_file, separator, _ = line.strip().partition("::")
        if separator and test_file.endswith(".py"):
            normalised = normalised_test_path(test_file)
            counts[normalised] = counts.get(normalised, 0) + 1
            total += 1
    return counts, total


def read_shard_files(path: Path) -> list[str]:
    return [
        normalised_test_path(line.strip()) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def read_junit_counts(path: Path) -> tuple[int, int, int]:
    root = ET.parse(path).getroot()
    top_suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    suite_errors = sum(int(suite.get("errors") or 0) for suite in top_suites)
    suite_failures = sum(int(suite.get("failures") or 0) for suite in top_suites)
    case_errors = 0
    case_failures = 0
    case_count = 0
    for case in root.iter("testcase"):
        case_count += 1
        if case.find("error") is not None:
            case_errors += 1
        if case.find("failure") is not None:
            case_failures += 1
    return case_count, max(suite_errors, case_errors), max(suite_failures, case_failures)


def write_summary(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _require_positive_int(value: object, message: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(message)
    return value


def build_shard_summary(
    shard: int,
    shards: int,
    collection_path: Path,
    shard_files_path: Path,
    junit_path: Path,
) -> dict[str, object]:
    _require(shards >= 1 and 1 <= shard <= shards, f"Invalid shard {shard} of {shards}.")
    counts_by_file, total_collection = count_collection_by_file(
        collection_path.read_text(encoding="utf-8").splitlines()
    )
    _require(total_collection > 0, "Collection contains zero tests.")
    shard_files = read_shard_files(shard_files_path)
    _require(bool(shard_files), f"Shard {shard} of {shards} has an empty file list.")
    _require(len(shard_files) == len(set(shard_files)), f"Shard {shard} of {shards} lists duplicate test files.")
    expected_tests = sum(counts_by_file.get(file_path, 0) for file_path in shard_files)
    _require(expected_tests > 0, f"Shard {shard} of {shards} matched zero collected tests.")
    ran_tests, errors, failures = read_junit_counts(junit_path)
    _require(errors == 0, f"Shard {shard} of {shards} recorded {errors} JUnit error(s).")
    _require(failures == 0, f"Shard {shard} of {shards} recorded {failures} JUnit failure(s).")
    _require(
        ran_tests >= expected_tests,
        f"Shard {shard} of {shards} ran {ran_tests} tests, fewer than expected {expected_tests}.",
    )
    return {
        "expected_tests": expected_tests,
        "files": sorted(shard_files),
        "gate_skipped": False,
        "ran_tests": ran_tests,
        "shard": shard,
        "shards": shards,
        "total_collection": total_collection,
    }


def run_record_shard(arguments: argparse.Namespace) -> int:
    if arguments.shards < 1 or not 1 <= arguments.shard <= arguments.shards:
        print(f"Invalid shard {arguments.shard} of {arguments.shards}.", file=sys.stderr)
        return 1
    if arguments.gate_skipped:
        write_summary(arguments.output, {"gate_skipped": True, "shard": arguments.shard, "shards": arguments.shards})
        return 0
    if not arguments.collection or not arguments.shard_files or not arguments.junit:
        print("--collection, --shard-files, and --junit are required unless --gate-skipped is set.", file=sys.stderr)
        return 1
    try:
        summary = build_shard_summary(
            arguments.shard, arguments.shards, arguments.collection, arguments.shard_files, arguments.junit
        )
    except (OSError, ET.ParseError, ValueError) as exc:
        print(f"Failed to record shard {arguments.shard} of {arguments.shards}: {exc}", file=sys.stderr)
        return 1
    write_summary(arguments.output, summary)
    return 0


def _load_one_summary(path: Path, expected_shards: int) -> tuple[int, dict[str, object]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid shard summary {path.name}: {exc}") from exc
    _require(isinstance(payload, dict), f"Shard summary {path.name} is not a JSON object.")
    shard = _require_positive_int(
        payload.get("shard"), f"Shard summary {path.name} has invalid shard number {payload.get('shard')!r}."
    )
    shards = payload.get("shards")
    _require(shard <= expected_shards, f"Shard summary {path.name} has invalid shard number {shard!r}.")
    _require(
        shards == expected_shards,
        f"Shard summary {path.name} expected {expected_shards} shards, got {shards!r}.",
    )
    return shard, payload


def load_shard_summaries(directory: Path, expected_shards: int) -> dict[int, dict[str, object]]:
    _require(directory.is_dir(), f"Shard summary directory does not exist: {directory}")
    paths = sorted(directory.rglob("*.json"))
    _require(bool(paths), f"No shard summary files found in {directory}.")
    summaries: dict[int, dict[str, object]] = {}
    for path in paths:
        shard, payload = _load_one_summary(path, expected_shards)
        _require(shard not in summaries, f"Duplicate shard summary for shard {shard}.")
        summaries[shard] = payload
    missing = [index for index in range(1, expected_shards + 1) if index not in summaries]
    _require(not missing, f"Missing shard summaries for shard(s): {missing}.")
    return summaries


def _validate_one_executed_shard(shard: int, item: dict[str, object], seen_files: set[str]) -> tuple[int, int, int]:
    files = item.get("files")
    expected_tests = item.get("expected_tests")
    ran_tests = item.get("ran_tests")
    total_collection = item.get("total_collection")
    valid_files = isinstance(files, list) and bool(files) and all(isinstance(entry, str) and entry for entry in files)
    _require(valid_files, f"Shard {shard} has an empty or invalid file list.")
    assert isinstance(files, list)
    _require(len(files) == len(set(files)), f"Shard {shard} contains duplicate test files.")
    overlap = seen_files.intersection(files)
    _require(not overlap, f"Shard {shard} duplicates test file(s): {sorted(overlap)[:3]}.")
    seen_files.update(files)
    expected_tests = _require_positive_int(
        item.get("expected_tests"), f"Shard {shard} has invalid expected_tests {item.get('expected_tests')!r}."
    )
    ran_tests = _require_positive_int(
        item.get("ran_tests"),
        f"Shard {shard} ran {item.get('ran_tests')!r} tests, fewer than expected {expected_tests}.",
    )
    _require(
        ran_tests >= expected_tests,
        f"Shard {shard} ran {ran_tests!r} tests, fewer than expected {expected_tests}.",
    )
    total_collection = _require_positive_int(
        item.get("total_collection"), f"Shard {shard} has invalid total_collection {item.get('total_collection')!r}."
    )
    return expected_tests, ran_tests, total_collection


def _validate_executed_shards(summaries: dict[int, dict[str, object]]) -> int:
    seen_files: set[str] = set()
    collection_totals: set[int] = set()
    expected_sum = 0
    ran_sum = 0
    for shard in sorted(summaries):
        expected_tests, ran_tests, total_collection = _validate_one_executed_shard(shard, summaries[shard], seen_files)
        collection_totals.add(total_collection)
        expected_sum += expected_tests
        ran_sum += ran_tests
    _require(len(collection_totals) == 1, f"Shards disagreed on total_collection: {sorted(collection_totals)}.")
    total = next(iter(collection_totals))
    _require(expected_sum == total, f"Expected test sum {expected_sum} does not equal total collection {total}.")
    _require(ran_sum == total, f"Executed test sum {ran_sum} does not equal total collection {total}.")
    return total


def verify_shards(expected_shards: int, result: str, directory: Path) -> tuple[bool, str]:
    try:
        _require(expected_shards >= 1, f"Expected shard count must be positive, got {expected_shards}.")
        _require(result == "success", f"Shard job result is '{result}', expected 'success'.")
        summaries = load_shard_summaries(directory, expected_shards)
        skipped_flags = [item.get("gate_skipped") is True for item in summaries.values()]
        if any(skipped_flags):
            _require(all(skipped_flags), "Mixed gate-skipped and executed shards are not allowed.")
            return True, f"Verified all {expected_shards} shards were gate-skipped."
        total = _validate_executed_shards(summaries)
        return True, f"Verified all {expected_shards} shards succeeded ({total} tests)."
    except ValueError as exc:
        return False, str(exc)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Record and verify sharded CI test summaries.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    record_parser = subparsers.add_parser("record-shard")
    record_parser.add_argument("--shard", type=int, required=True)
    record_parser.add_argument("--shards", type=int, required=True)
    record_parser.add_argument("--output", type=Path, required=True)
    record_parser.add_argument("--gate-skipped", action="store_true")
    record_parser.add_argument("--collection", type=Path, default=None)
    record_parser.add_argument("--shard-files", type=Path, default=None)
    record_parser.add_argument("--junit", type=Path, default=None)

    verify_parser = subparsers.add_parser("verify")
    verify_parser.add_argument("--shards", type=int, required=True)
    verify_parser.add_argument("--result", required=True)
    verify_parser.add_argument("--dir", dest="directory", type=Path, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    if arguments.command == "record-shard":
        return run_record_shard(arguments)
    passed, message = verify_shards(arguments.shards, arguments.result, arguments.directory)
    stream = sys.stdout if passed else sys.stderr
    print(message, file=stream)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
