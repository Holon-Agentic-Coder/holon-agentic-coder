#!/usr/bin/env python3
from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

try:
    from scripts.ci_timing_gate import artefact_name
    from scripts.unit_test_shard import normalised_test_path
except ImportError:  # why: running as a script file puts only scripts/ on sys.path
    from ci_timing_gate import artefact_name
    from unit_test_shard import normalised_test_path

UBUNTU_SHARDS = 3


def _validate_ubuntu_shard(shard: int) -> int:
    if not 1 <= shard <= UBUNTU_SHARDS:
        raise ValueError(f"shard must be between 1 and {UBUNTU_SHARDS}, got {shard}")
    return shard


def unit_ubuntu_shard_job(shard: int) -> str:
    return f"unit-ubuntu-shard-{_validate_ubuntu_shard(shard)}"


def workspace_survival_shard_job(shard: int) -> str:
    return f"workspace-survival-shard-{_validate_ubuntu_shard(shard)}"


SHARD_JOB_PREFIXES = ("unit-ubuntu-shard-", "workspace-survival-shard-")


def shard_artefact_name(workflow: str, shard_job: str, os_name: str) -> str:
    if not shard_job.startswith(SHARD_JOB_PREFIXES):
        raise ValueError(f"Expected a sharded job identifier, got {shard_job!r}")
    return artefact_name(workflow, shard_job, os_name)


def junit_counts(path: str | Path) -> tuple[int, int, int, int]:
    root = ET.parse(path).getroot()
    tests_run = 0
    failures = 0
    errors = 0
    skipped = 0
    for case in root.iter("testcase"):
        tests_run += 1
        if case.find("failure") is not None:
            failures += 1
        if case.find("error") is not None:
            errors += 1
        if case.find("skipped") is not None:
            skipped += 1
    return tests_run, failures, errors, skipped


def resolve_testcase_file(case: ET.Element, repo_root: Path) -> str | None:
    file_attr = (case.get("file") or "").strip()
    if file_attr:
        normalised = normalised_test_path(file_attr)
        if (repo_root / normalised).is_file():
            return normalised
    classname = (case.get("classname") or "").strip()
    if not classname:
        return None
    parts = classname.split(".")
    for length in range(len(parts), 0, -1):
        candidate = Path(*parts[:length]).with_suffix(".py")
        if (repo_root / candidate).is_file():
            return normalised_test_path(candidate.as_posix())
        nested = Path("apps", "sandbox-executor", *parts[:length]).with_suffix(".py")
        if (repo_root / nested).is_file():
            return normalised_test_path(nested.as_posix())
    return None


def junit_file_durations(path: str | Path, repo_root: str | Path) -> dict[str, float]:
    root_path = Path(repo_root)
    root = ET.parse(path).getroot()
    totals: dict[str, float] = {}
    for case in root.iter("testcase"):
        resolved = resolve_testcase_file(case, root_path)
        if resolved is None:
            continue
        seconds = max(0.0, float(case.get("time") or 0.0))
        totals[resolved] = totals.get(resolved, 0.0) + seconds
    return {file_path: round(total, 3) for file_path, total in sorted(totals.items())}
