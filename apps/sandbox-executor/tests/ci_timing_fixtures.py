from __future__ import annotations

import io
import json
import urllib.error
import zipfile
from functools import partial
from pathlib import Path

from scripts.ci_timing_record import TimingRecord
from scripts.ci_timing_shards import unit_ubuntu_shard_job

START = 1_000_000.0
GITHUB_RUN_VARIABLES = ("GITHUB_STEP_SUMMARY", "GITHUB_SHA", "GITHUB_RUN_ID", "GITHUB_TOKEN")

unit_timing_record = partial(TimingRecord, job="unit", os="ubuntu-latest", workflow="test-unit")


def shard_timing_record(
    shard: int,
    *,
    duration: float,
    workflow: str = "test-unit",
    os_name: str = "ubuntu-latest",
    job: str | None = None,
) -> TimingRecord:
    return TimingRecord(
        job=job or unit_ubuntu_shard_job(shard),
        os=os_name,
        workflow=workflow,
        duration=duration,
    )


def fixed_clock(duration: float):
    return lambda: START + duration


def fake_fetcher(records: list[TimingRecord]):
    calls: list[tuple[str, str, int]] = []

    def fetch(repo: str, name: str, runs: int) -> list[TimingRecord]:
        calls.append((repo, name, runs))
        return records[:runs]

    fetch.calls = calls  # type: ignore[attr-defined]
    return fetch


def failing_fetcher(repo: str, name: str, runs: int) -> list[TimingRecord]:
    raise urllib.error.URLError("network unreachable")


def gate_args(mode: str, *extra: str) -> list[str]:
    return [
        mode,
        "--workflow",
        "test-unit",
        "--job",
        "unit",
        "--os",
        "ubuntu-latest",
        "--start",
        str(START),
        "--repo",
        "owner/repo",
        *extra,
    ]


def write_junit(path: Path, cases: dict[str, float], suite_time: float | None = None) -> None:
    body = "".join(
        f'<testcase classname="{test_id.split("::")[0]}" name="{test_id.split("::")[1]}" time="{t}"/>'
        for test_id, t in cases.items()
    )
    time_attribute = "" if suite_time is None else f' time="{suite_time}"'
    path.write_text(f'<testsuites><testsuite name="pytest"{time_attribute}>{body}</testsuite></testsuites>')


def zipped(rec: TimingRecord) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("record.json", json.dumps(rec.to_json()))
    return buffer.getvalue()


def artefact(
    index: int,
    branch: str = "main",
    expired: bool = False,
    head_repo: int = 1,
    name: str | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": index,
        "expired": expired,
        "created_at": f"2026-10-{index:02d}T00:00:00Z",
        "archive_download_url": f"https://api.github.com/download/{index}",
        "workflow_run": {"head_branch": branch, "repository_id": 1, "head_repository_id": head_repo},
    }
    if name is not None:
        payload["name"] = name
    return payload
