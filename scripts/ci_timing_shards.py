#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from collections.abc import Mapping, Sequence
from pathlib import Path

try:
    from scripts.unit_test_shard import UBUNTU_SHARDS, normalised_test_path
except ImportError:  # why: running as a script file puts only scripts/ on sys.path
    from unit_test_shard import UBUNTU_SHARDS, normalised_test_path

UNIT_UBUNTU_SHARD_JOB_PREFIX = "unit-ubuntu-shard"
SURVIVAL_SHARD_JOB_PREFIX = "workspace-survival-shard"


def unit_shard_timing_job(shard: int) -> str:
    return f"{UNIT_UBUNTU_SHARD_JOB_PREFIX}-{shard}"


def survival_shard_timing_job(shard: int) -> str:
    return f"{SURVIVAL_SHARD_JOB_PREFIX}-{shard}"


def shard_timing_jobs(prefix: str, shards: int = UBUNTU_SHARDS) -> tuple[str, ...]:
    if shards < 1:
        raise ValueError(f"shards must be at least 1, got {shards}")
    return tuple(f"{prefix}-{shard}" for shard in range(1, shards + 1))


def classname_to_test_file(classname: str, repo_root: Path | None = None) -> str | None:
    parts = [part for part in classname.split(".") if part]
    if not parts:
        return None
    if repo_root is not None:
        for length in range(len(parts), 0, -1):
            candidate = repo_root.joinpath(*parts[:length]).with_suffix(".py")
            if candidate.is_file():
                return normalised_test_path(candidate.relative_to(repo_root).as_posix())
        return None
    while parts and parts[-1][:1].isupper():
        parts.pop()
    if not parts:
        return None
    return normalised_test_path("/".join(parts) + ".py")


def aggregate_file_timings(tests: Mapping[str, float], repo_root: Path | None = None) -> dict[str, float]:
    totals: dict[str, float] = {}
    for test_id, seconds in tests.items():
        classname, separator, _ = test_id.partition("::")
        if not separator:
            continue
        file_path = classname_to_test_file(classname, repo_root=repo_root)
        if file_path is None:
            continue
        totals[file_path] = totals.get(file_path, 0.0) + max(0.0, float(seconds))
    return {path: round(totals[path], 3) for path in sorted(totals)}


def write_file_timings(record_path: Path, output_path: Path, repo_root: Path | None = None) -> dict[str, float]:
    payload = json.loads(record_path.read_text(encoding="utf-8"))
    tests = payload.get("tests")
    if not isinstance(tests, dict):
        raise ValueError("timing record 'tests' must be a JSON object")
    timings = aggregate_file_timings(tests, repo_root=repo_root)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(timings, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return timings


def parse_arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Aggregate per-file test timings from a CI timing record.")
    parser.add_argument("record", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    arguments = parse_arguments(argv)
    timings = write_file_timings(arguments.record, arguments.output, repo_root=arguments.repo_root)
    print(f"Wrote {len(timings)} file timings to {arguments.output}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
