#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from pathlib import Path

try:
    from scripts.ci_timing_shards import UBUNTU_SHARD_COUNT
except ModuleNotFoundError:
    from ci_timing_shards import UBUNTU_SHARD_COUNT


def _parse_bool(value: str) -> bool:
    return value.strip().lower() == "true"


def _int_field(data: Mapping[str, object], key: str) -> int:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"manifest field {key!r} must be an integer")
    return value


def parse_junit_counts(junit_path: str | Path) -> dict[str, int]:
    tree = ET.parse(junit_path)
    root = tree.getroot()
    cases = list(root.iter("testcase"))
    case_failures = sum(1 for case in cases if case.find("failure") is not None)
    case_errors = sum(1 for case in cases if case.find("error") is not None)
    case_skipped = sum(1 for case in cases if case.find("skipped") is not None)
    suite_failures = sum(int(suite.attrib.get("failures", "0")) for suite in root.iter("testsuite"))
    suite_errors = sum(int(suite.attrib.get("errors", "0")) for suite in root.iter("testsuite"))
    return {
        "executed_tests": len(cases),
        "failures": max(case_failures, suite_failures),
        "errors": max(case_errors, suite_errors),
        "skipped_tests": case_skipped,
    }


def _load_summary(summary_path: str | Path, shard: int, shards: int) -> dict[str, int]:
    raw = json.loads(Path(summary_path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("shard summary must be a JSON object")
    summary = {
        key: _int_field(raw, key)
        for key in (
            "shard",
            "shards",
            "full_collection_files",
            "full_collection_tests",
            "shard_files",
            "shard_collected_tests",
        )
    }
    if summary["shard"] != shard or summary["shards"] != shards:
        raise ValueError(f"summary shard {summary['shard']}/{summary['shards']} does not match {shard}/{shards}")
    if summary["shard_files"] <= 0 or summary["shard_collected_tests"] <= 0:
        raise ValueError(f"shard {shard} of {shards} has no collected tests")
    if summary["full_collection_files"] <= 0 or summary["full_collection_tests"] <= 0:
        raise ValueError("full collection is empty")
    return summary


def build_shard_manifest(
    shard: int,
    shards: int,
    *,
    skipped: bool,
    summary_path: str | Path = "",
    junit_path: str | Path = "",
) -> dict[str, object]:
    if not 1 <= shard <= shards:
        raise ValueError(f"shard must be between 1 and {shards}, got {shard}")
    if skipped:
        return {
            "shard": shard,
            "shards": shards,
            "skipped_by_bookkeeping": True,
            "status": "skipped_by_bookkeeping",
        }
    if not summary_path or not junit_path:
        raise ValueError("non-skipped shard requires both --summary and --junit")
    summary = _load_summary(summary_path, shard, shards)
    counts = parse_junit_counts(junit_path)
    if counts["failures"] > 0 or counts["errors"] > 0:
        raise ValueError(f"shard {shard} reported {counts['failures']} failures and {counts['errors']} errors")
    if counts["executed_tests"] < summary["shard_collected_tests"]:
        raise ValueError(
            f"shard {shard} executed {counts['executed_tests']} tests, fewer than collected "
            f"{summary['shard_collected_tests']}"
        )
    return {
        "shard": shard,
        "shards": shards,
        "skipped_by_bookkeeping": False,
        "status": "success",
        **summary,
        **counts,
    }


def _load_manifests(manifests_dir: str | Path, shards: int) -> dict[int, dict[str, object]]:
    root = Path(manifests_dir)
    if not root.exists():
        raise ValueError(f"manifests directory does not exist: {root}")
    manifests: dict[int, dict[str, object]] = {}
    for path in sorted(root.rglob("shard-*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"manifest must be a JSON object: {path}")
        shard = _int_field(raw, "shard")
        if not 1 <= shard <= shards:
            raise ValueError(f"manifest shard {shard} out of range 1..{shards}")
        if shard in manifests:
            raise ValueError(f"duplicate manifest for shard {shard}")
        manifests[shard] = raw
    missing = [shard for shard in range(1, shards + 1) if shard not in manifests]
    if missing:
        raise ValueError(f"missing manifests for shards: {missing}")
    return manifests


def _validate_shard_entry(entry: Mapping[str, object], shard: int, shards: int) -> tuple[int, int, int, int, int]:
    if entry.get("status") != "success":
        raise ValueError(f"shard {shard} status is {entry.get('status')!r}, expected 'success'")
    if _int_field(entry, "shards") != shards:
        raise ValueError(f"shard {shard} reported shards={entry.get('shards')}, expected {shards}")
    shard_files = _int_field(entry, "shard_files")
    shard_collected = _int_field(entry, "shard_collected_tests")
    executed = _int_field(entry, "executed_tests")
    failures = _int_field(entry, "failures")
    errors = _int_field(entry, "errors")
    if shard_files <= 0 or shard_collected <= 0 or executed <= 0:
        raise ValueError(f"shard {shard} ran no tests")
    if failures > 0 or errors > 0:
        raise ValueError(f"shard {shard} reported failures={failures}, errors={errors}")
    if executed < shard_collected:
        raise ValueError(f"shard {shard} executed {executed} < collected {shard_collected}")
    return (
        _int_field(entry, "full_collection_files"),
        _int_field(entry, "full_collection_tests"),
        shard_files,
        shard_collected,
        executed,
    )


def _verify_executed_manifests(manifests: Mapping[int, dict[str, object]], shards: int) -> str:
    rows = [_validate_shard_entry(manifests[shard], shard, shards) for shard in range(1, shards + 1)]
    full_files_set = {row[0] for row in rows}
    full_tests_set = {row[1] for row in rows}
    if len(full_files_set) != 1 or len(full_tests_set) != 1:
        raise ValueError("shards disagree on full collection size")
    full_files = next(iter(full_files_set))
    full_tests = next(iter(full_tests_set))
    total_files = sum(row[2] for row in rows)
    total_collected = sum(row[3] for row in rows)
    total_executed = sum(row[4] for row in rows)
    if total_files != full_files:
        raise ValueError(f"shard files sum {total_files} != full collection files {full_files}")
    if total_collected != full_tests:
        raise ValueError(f"shard collected tests sum {total_collected} != full collection tests {full_tests}")
    if total_executed < full_tests:
        raise ValueError(f"executed tests sum {total_executed} < full collection tests {full_tests}")
    return f"all {shards} shards succeeded ({total_executed} tests across {total_files} files)"


def verify_rollup(needs_result: str, shards: int, manifests_dir: str | Path) -> tuple[bool, str]:
    if needs_result != "success":
        return False, f"shard matrix did not succeed (result={needs_result or 'empty'})"
    if shards < 1:
        return False, f"shards must be at least 1, got {shards}"
    try:
        manifests = _load_manifests(manifests_dir, shards)
        skipped_flags = [bool(manifests[shard].get("skipped_by_bookkeeping")) for shard in range(1, shards + 1)]
        if all(skipped_flags):
            return True, f"all {shards} shards were skipped by the bookkeeping gate"
        if any(skipped_flags):
            return False, "partial bookkeeping skip across shards"
        return True, _verify_executed_manifests(manifests, shards)
    except (OSError, ValueError, ET.ParseError) as error:
        return False, str(error)


def _record_command(args: argparse.Namespace) -> int:
    try:
        manifest = build_shard_manifest(
            args.shard,
            args.shards,
            skipped=_parse_bool(args.skipped),
            summary_path=args.summary,
            junit_path=args.junit,
        )
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except (OSError, ValueError, ET.ParseError) as error:
        print(f"shard manifest error: {error}", file=sys.stderr)
        return 1
    return 0


def _verify_command(args: argparse.Namespace) -> int:
    passed, message = verify_rollup(args.needs_result, args.shards, args.manifests_dir)
    stream = sys.stdout if passed else sys.stderr
    print(message, file=stream)
    return 0 if passed else 1


def parse_arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Record and verify CI test shard roll-up manifests.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    record = subparsers.add_parser("record-shard")
    record.add_argument("--shard", type=int, required=True)
    record.add_argument("--shards", type=int, default=UBUNTU_SHARD_COUNT)
    record.add_argument("--output", required=True)
    record.add_argument("--skipped", default="false")
    record.add_argument("--summary", default="")
    record.add_argument("--junit", default="")

    verify = subparsers.add_parser("verify")
    verify.add_argument("--needs-result", required=True)
    verify.add_argument("--shards", type=int, default=UBUNTU_SHARD_COUNT)
    verify.add_argument("--manifests-dir", required=True)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_arguments(argv)
    if args.command == "record-shard":
        return _record_command(args)
    return _verify_command(args)


if __name__ == "__main__":
    raise SystemExit(main())
