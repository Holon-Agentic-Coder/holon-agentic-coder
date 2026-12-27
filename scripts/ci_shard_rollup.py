#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

try:
    from scripts.ci_timing_shards import UBUNTU_SHARDS, junit_counts
    from scripts.unit_test_shard import normalised_test_path, parse_collection
except ImportError:  # why: running as a script file puts only scripts/ on sys.path
    from ci_timing_shards import UBUNTU_SHARDS, junit_counts
    from unit_test_shard import normalised_test_path, parse_collection


def _require_int(data: dict[str, object], key: str, minimum: int = 0) -> int:
    value = data[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"Field {key!r} must be an integer >= {minimum}, got {value!r}")
    return value


def _require_bool(data: dict[str, object], key: str) -> bool:
    value = data[key]
    if not isinstance(value, bool):
        raise ValueError(f"Field {key!r} must be a boolean, got {value!r}")
    return value


def _require_files(data: dict[str, object]) -> tuple[str, ...]:
    raw = data["shard_files"]
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ValueError("Field 'shard_files' must be a list of strings")
    return tuple(normalised_test_path(item) for item in raw)


@dataclass(frozen=True)
class ShardSummary:
    shard: int
    shards: int
    skipped: bool
    collected_total: int
    shard_files: tuple[str, ...]
    tests_run: int
    failures: int
    errors: int
    skipped_tests: int
    collection_error: bool

    def to_json(self) -> dict[str, object]:
        return {
            "shard": self.shard,
            "shards": self.shards,
            "skipped": self.skipped,
            "collected_total": self.collected_total,
            "shard_files": list(self.shard_files),
            "tests_run": self.tests_run,
            "failures": self.failures,
            "errors": self.errors,
            "skipped_tests": self.skipped_tests,
            "collection_error": self.collection_error,
        }

    @classmethod
    def from_json(cls, data: object) -> ShardSummary:
        if not isinstance(data, dict):
            raise ValueError("Shard summary must be a JSON object")
        return cls(
            shard=_require_int(data, "shard", minimum=1),
            shards=_require_int(data, "shards", minimum=1),
            skipped=_require_bool(data, "skipped"),
            collected_total=_require_int(data, "collected_total", minimum=0),
            shard_files=_require_files(data),
            tests_run=_require_int(data, "tests_run", minimum=0),
            failures=_require_int(data, "failures", minimum=0),
            errors=_require_int(data, "errors", minimum=0),
            skipped_tests=_require_int(data, "skipped_tests", minimum=0),
            collection_error=_require_bool(data, "collection_error"),
        )


def _read_collection_info(path: str) -> tuple[int, bool]:
    if not path:
        return 0, True
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0, True
    _, item_count, parse_error = parse_collection(lines)
    return item_count, parse_error


def _read_shard_files(path: str) -> tuple[tuple[str, ...], bool]:
    if not path:
        return (), True
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return (), True
    files = tuple(normalised_test_path(line.strip()) for line in lines if line.strip())
    return files, False


def _read_junit_info(path: str) -> tuple[int, int, int, int, bool]:
    if not path:
        return 0, 0, 0, 0, True
    try:
        tests_run, failures, errors, skipped_tests = junit_counts(path)
    except (OSError, ET.ParseError, ValueError):
        return 0, 0, 0, 0, True
    return tests_run, failures, errors, skipped_tests, False


def build_summary(args: argparse.Namespace) -> ShardSummary:
    if not 1 <= args.shard <= args.shards:
        raise ValueError(f"shard must be between 1 and {args.shards}, got {args.shard}")
    if args.skipped:
        return ShardSummary(
            shard=args.shard,
            shards=args.shards,
            skipped=True,
            collected_total=0,
            shard_files=(),
            tests_run=0,
            failures=0,
            errors=0,
            skipped_tests=0,
            collection_error=False,
        )
    collected_total, collection_err = _read_collection_info(args.collection)
    shard_files, files_err = _read_shard_files(args.files)
    tests_run, failures, errors, skipped_tests, junit_err = _read_junit_info(args.junit)
    return ShardSummary(
        shard=args.shard,
        shards=args.shards,
        skipped=False,
        collected_total=collected_total,
        shard_files=shard_files,
        tests_run=tests_run,
        failures=failures,
        errors=errors,
        skipped_tests=skipped_tests,
        collection_error=bool(args.collection_error or collection_err or files_err or junit_err),
    )


def write_summary(summary: ShardSummary, output_path: str | Path) -> None:
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(summary.to_json(), indent=2, sort_keys=True) + "\n", encoding="utf-8")


def load_summaries(summary_dir: str | Path, expected_shards: int) -> list[ShardSummary]:
    if expected_shards < 1:
        raise ValueError(f"expected_shards must be at least 1, got {expected_shards}")
    root = Path(summary_dir)
    if not root.is_dir():
        raise ValueError(f"Summary directory does not exist: {root}")
    paths = sorted(root.rglob("*.json"))
    by_shard: dict[int, ShardSummary] = {}
    for path in paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            summary = ShardSummary.from_json(payload)
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
            raise ValueError(f"Invalid shard summary {path}: {error}") from error
        if summary.shards != expected_shards:
            raise ValueError(f"Shard {summary.shard} reported shards={summary.shards}, expected {expected_shards}")
        if summary.shard in by_shard:
            raise ValueError(f"Duplicate summary for shard {summary.shard}")
        by_shard[summary.shard] = summary
    expected_indices = set(range(1, expected_shards + 1))
    missing = sorted(expected_indices - set(by_shard))
    extra = sorted(set(by_shard) - expected_indices)
    if missing or extra:
        raise ValueError(f"Shard summary coverage mismatch: missing={missing}, extra={extra}")
    return [by_shard[index] for index in range(1, expected_shards + 1)]


def _validate_executed_shard(summary: ShardSummary, seen_files: set[str]) -> None:
    if summary.collection_error:
        raise ValueError(f"Shard {summary.shard} reported a collection or reporting error")
    if not summary.shard_files:
        raise ValueError(f"Shard {summary.shard} received an empty file list")
    if summary.tests_run <= 0:
        raise ValueError(f"Shard {summary.shard} ran {summary.tests_run} tests")
    if summary.failures > 0 or summary.errors > 0:
        raise ValueError(f"Shard {summary.shard} had failures={summary.failures}, errors={summary.errors}")
    overlap = seen_files.intersection(summary.shard_files)
    if overlap:
        raise ValueError(f"Shard {summary.shard} overlaps files with another shard: {sorted(overlap)[:3]}")
    if len(set(summary.shard_files)) != len(summary.shard_files):
        raise ValueError(f"Shard {summary.shard} contains duplicate file entries")
    seen_files.update(summary.shard_files)


def all_shards_skipped(
    shards_result: str, expected_shards: int, summary_dir: str | Path, stderr: TextIO = sys.stderr
) -> bool:
    if shards_result != "success":
        print(f"No skip: shards_result={shards_result!r}", file=stderr)
        return False
    try:
        summaries = load_summaries(summary_dir, expected_shards)
    except (OSError, ValueError) as error:
        print(f"No skip: {error}", file=stderr)
        return False
    executed = [summary.shard for summary in summaries if not summary.skipped]
    if executed:
        print(f"No skip: shards {executed} executed", file=stderr)
        return False
    return True


def verify_rollup(
    shards_result: str, expected_shards: int, summary_dir: str | Path, *, require_executed: bool = False
) -> str:
    if shards_result != "success":
        raise ValueError(f"Shard matrix did not succeed: shards_result={shards_result!r}")
    summaries = load_summaries(summary_dir, expected_shards)
    skipped_flags = {summary.skipped for summary in summaries}
    if skipped_flags == {True}:
        if require_executed:
            raise ValueError(f"All {expected_shards} shards were bookkeeping-skipped, but executed shards are required")
        return f"Roll-up passed: all {expected_shards} shards were bookkeeping-skipped."
    if len(skipped_flags) > 1:
        raise ValueError("Mixed skipped and executed shards are invalid; use 'Re-run all jobs' to run every shard")
    seen_files: set[str] = set()
    for summary in summaries:
        _validate_executed_shard(summary, seen_files)
    collected_totals = {summary.collected_total for summary in summaries}
    if len(collected_totals) != 1:
        raise ValueError(f"Shards disagreed on collected_total: {sorted(collected_totals)}")
    collected_total = next(iter(collected_totals))
    if collected_total <= 0:
        raise ValueError(f"Invalid collected_total={collected_total}")
    total_run = sum(summary.tests_run for summary in summaries)
    if total_run != collected_total:
        raise ValueError(f"Total tests run ({total_run}) does not match collected_total ({collected_total})")
    return (
        f"Roll-up passed: {expected_shards} shards, {len(seen_files)} files, "
        f"{total_run} tests run (collected {collected_total})."
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Write or verify CI test shard roll-up summaries.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    write_parser = subparsers.add_parser("write-summary")
    write_parser.add_argument("--shard", type=int, required=True)
    write_parser.add_argument("--shards", type=int, required=True)
    write_parser.add_argument("--output", required=True)
    write_parser.add_argument("--skipped", action="store_true")
    write_parser.add_argument("--collection", default="")
    write_parser.add_argument("--files", default="")
    write_parser.add_argument("--junit", default="")
    write_parser.add_argument("--collection-error", action="store_true")

    verify_parser = subparsers.add_parser("verify")
    verify_parser.add_argument("--require-executed", action="store_true")
    for reader in (verify_parser, subparsers.add_parser("skip-decision")):
        reader.add_argument("--shards-result", required=True)
        reader.add_argument("--expected-shards", type=int, default=UBUNTU_SHARDS)
        reader.add_argument("--summary-dir", required=True)
    return parser


def main(argv: Sequence[str] | None = None, stdout: TextIO = sys.stdout, stderr: TextIO = sys.stderr) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    try:
        if args.command == "write-summary":
            summary = build_summary(args)
            write_summary(summary, args.output)
            print(f"Wrote shard {summary.shard}/{summary.shards} summary to {args.output}.", file=stdout)
            return 0
        if args.command == "skip-decision":
            skip = all_shards_skipped(args.shards_result, args.expected_shards, args.summary_dir, stderr)
            print(f"skip={'true' if skip else 'false'}", file=stdout)
            return 0
        message = verify_rollup(
            args.shards_result, args.expected_shards, args.summary_dir, require_executed=args.require_executed
        )
        print(message, file=stdout)
        return 0
    except ValueError as error:
        print(f"::error::{error}", file=stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
