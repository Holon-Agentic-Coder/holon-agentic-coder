#!/usr/bin/env python3
from __future__ import annotations

import argparse
import http.client
import io
import json
import os
import statistics
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

try:
    from scripts import ci_timing_noise as noise
    from scripts.ci_timing_noise import Breach, Verdict
except ImportError:  # why: running as a script file puts only scripts/ on sys.path
    import ci_timing_noise as noise
    from ci_timing_noise import Breach, Verdict

OVERRIDE_LABEL = "timing-regression-accepted"
API_ROOT = "https://api.github.com"
RECORD_FILE = "record.json"
REQUEST_TIMEOUT_SECONDS = 30
BASELINE_BRANCH = "main"


@dataclass(frozen=True)
class TimingRecord:
    job: str
    os: str
    workflow: str
    duration: float
    commit: str = ""
    run_id: str = ""
    tests: dict[str, float] = field(default_factory=dict)
    test_seconds: float | None = None
    test_seconds_source: str = ""

    def to_json(self) -> dict[str, object]:
        data: dict[str, object] = {
            "job": self.job,
            "os": self.os,
            "workflow": self.workflow,
            "duration_seconds": self.duration,
            "commit": self.commit,
            "run_id": self.run_id,
            "tests": dict(self.tests),
        }
        if self.test_seconds is not None:
            data.update(test_seconds=self.test_seconds, test_seconds_source=self.test_seconds_source)
        return data

    @classmethod
    def from_json(cls, data: dict[str, object]) -> TimingRecord:
        tests = data.get("tests") or {}
        if not isinstance(tests, dict):
            raise ValueError("record 'tests' is not a mapping")
        test_seconds = data.get("test_seconds")
        return cls(
            job=str(data["job"]),
            os=str(data["os"]),
            workflow=str(data["workflow"]),
            duration=float(data["duration_seconds"]),
            commit=str(data.get("commit", "")),
            run_id=str(data.get("run_id", "")),
            tests={str(k): float(v) for k, v in tests.items()},
            test_seconds=None if test_seconds is None else float(test_seconds),
            test_seconds_source=str(data.get("test_seconds_source") or ""),
        )

    def judged(self) -> tuple[float, str]:
        if self.test_seconds is None:
            return self.duration, ""
        return self.test_seconds, self.test_seconds_source


@dataclass(frozen=True)
class Thresholds:
    runs: int = 5
    tolerance: float = 0.5
    min_delta: float = 120.0
    ceiling: float = 600.0


@dataclass(frozen=True)
class Judged:
    ceiling_seconds: float
    ceiling_kind: str = ""
    relative_kind: str = ""
    note: str = ""


def artefact_name(workflow: str, job: str, os_name: str) -> str:
    return f"ci-timing-{workflow}-{job}-{os_name}"


def read_junit(path: str) -> tuple[dict[str, float], float | None, str]:
    root = ET.parse(path).getroot()
    times: dict[str, float] = {}
    for case in root.iter("testcase"):
        test_id = f"{case.get('classname', '')}::{case.get('name', '')}"
        seconds = float(case.get("time") or 0)
        times[test_id] = max(seconds, times.get(test_id, 0.0))
    top_level = [root] if root.tag == "testsuite" else root.findall("testsuite")
    suites = [suite.get("time") or "" for suite in top_level]
    if suites and all(text.replace(".", "", 1).isdecimal() and float(text) > 0 for text in suites):
        return times, sum(float(text) for text in suites), "suite"
    return (times, sum(times.values()), "sum") if times else (times, None, "")


def parse_junit(path: str) -> dict[str, float]:
    return read_junit(path)[0]


def rolling_median(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return float(statistics.median(values))


def exceeds_relative(duration: float, median: float, thresholds: Thresholds) -> bool:
    over_tolerance = duration > median * (1 + thresholds.tolerance)
    over_delta = duration - median > thresholds.min_delta
    return over_tolerance and over_delta


def check_ceiling(duration: float, thresholds: Thresholds, kind: str = "") -> Verdict | None:
    if duration <= thresholds.ceiling:
        return None
    words = noise.over_ceiling(noise.took(duration, kind), thresholds.ceiling)
    return Verdict(False, (noise.ceiling_error(words, OVERRIDE_LABEL),), Breach(words, duration, thresholds.ceiling))


def evaluate(
    duration: float,
    baselines: Sequence[float],
    thresholds: Thresholds,
    override: bool,
    judged: Judged | None = None,
) -> Verdict:
    judged = judged or Judged(duration)
    ceiling = check_ceiling(judged.ceiling_seconds, thresholds, judged.ceiling_kind)
    if len(baselines) < thresholds.runs:
        took = noise.took(judged.ceiling_seconds, judged.ceiling_kind)
        notice = noise.cold_start_notice(len(baselines), thresholds.runs, thresholds.ceiling, took)
        return ceiling or Verdict(True, (notice,))
    median = float(statistics.median(baselines[: thresholds.runs]))
    took = noise.took(duration, judged.relative_kind)
    limits = noise.against_baseline(took, median, thresholds.runs, thresholds.tolerance, thresholds.min_delta)
    limits += judged.note
    if not exceeds_relative(duration, median, thresholds):
        return ceiling or Verdict(True, (f"Timing gate passed: {limits}.",))
    breach = Breach(limits, duration, max(median * (1 + thresholds.tolerance), median + thresholds.min_delta))
    words = noise.accepted_warning if override else noise.regression_error
    relative = Verdict(override, (words(limits, OVERRIDE_LABEL),), breach)
    if ceiling is None:
        return relative
    return Verdict(False, ceiling.lines, ceiling.breach, relative)


def build_request(url: str, token: str) -> urllib.request.Request:
    request = urllib.request.Request(url)
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("X-GitHub-Api-Version", "2022-11-28")
    if token:
        # why: unredirected header keeps the GitHub token from leaking to the artefact storage host
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    return request


def default_opener(request: urllib.request.Request) -> bytes:
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
        return response.read()


def read_record_zip(payload: bytes) -> TimingRecord:
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        return TimingRecord.from_json(json.loads(archive.read(RECORD_FILE)))


def is_main_artefact(item: dict[str, object]) -> bool:
    run = item.get("workflow_run") or {}
    if item.get("expired") or not isinstance(run, dict) or run.get("head_branch") != BASELINE_BRANCH:
        return False
    # why: matching head and base repository ids rejects artefacts from a fork's main branch
    return run.get("head_repository_id") is not None and run.get("head_repository_id") == run.get("repository_id")


def fetch_baseline(
    repo: str,
    name: str,
    runs: int,
    token: str,
    opener: Callable[[urllib.request.Request], bytes] = default_opener,
) -> list[TimingRecord]:
    url = f"{API_ROOT}/repos/{repo}/actions/artifacts?name={name}&per_page=100"
    listing = json.loads(opener(build_request(url, token)))
    candidates = [item for item in listing.get("artifacts", []) if is_main_artefact(item)]
    candidates.sort(key=lambda item: item.get("created_at", ""), reverse=True)
    return [read_record_zip(opener(build_request(item["archive_download_url"], token))) for item in candidates[:runs]]


# why: stdlib fetch/parse errors (including RuntimeError on bad zip members) degrade cleanly to cold start
FETCH_ERRORS: tuple[type[BaseException], ...] = (
    OSError,
    http.client.HTTPException,
    zipfile.BadZipFile,
    zlib.error,
    EOFError,
    RuntimeError,
    KeyError,
    ValueError,
    TypeError,
    AttributeError,
)


def safe_fetch(fetcher: Callable[[], list[TimingRecord]]) -> tuple[list[TimingRecord], list[str]]:
    try:
        return fetcher(), []
    except FETCH_ERRORS as exc:
        return [], [
            f"::warning::Could not fetch the timing baseline ({type(exc).__name__}: {exc}); treating as cold start."
        ]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Record or compare CI job durations against main.")
    parser.add_argument("mode", choices=["record", "compare"], help="record on main, compare on pull requests")
    parser.add_argument("--workflow", required=True, help="workflow file stem, for example test-unit")
    parser.add_argument("--job", required=True, help="job id")
    parser.add_argument("--os", dest="os_name", required=True, help="runner OS label")
    parser.add_argument("--start", type=float, required=True, help="job start time in epoch seconds")
    parser.add_argument("--junit", default="", help="JUnit XML report with per-test durations")
    parser.add_argument("--output", default="", help="where to write the JSON record")
    parser.add_argument("--repo", default="", help="owner/name of the repository holding the baseline artefacts")
    parser.add_argument("--runs", type=int, default=5, help="baseline records required (default: 5)")
    parser.add_argument("--tolerance", type=float, default=0.5, help="relative tolerance (default: 0.5)")
    parser.add_argument("--min-delta", type=float, default=120.0, help="minimum absolute delta in s (default: 120)")
    parser.add_argument("--ceiling", type=float, default=600.0, help="absolute ceiling in s (default: 600)")
    parser.add_argument(
        "--override-label-present",
        choices=["true", "false"],
        default="false",
        help=f"whether the '{OVERRIDE_LABEL}' label is on the pull request",
    )
    return parser


def load_tests(path: str) -> tuple[tuple[dict[str, float], float | None, str], list[str]]:
    if not path:
        return ({}, None, ""), []
    try:
        return read_junit(path), []
    except (OSError, ET.ParseError, ValueError) as exc:
        warning = f"::warning::Could not read the JUnit report {path} ({exc}); per-test data is skipped."
        return ({}, None, ""), [warning]


def measure(args: argparse.Namespace, clock: Callable[[], float]) -> tuple[TimingRecord, list[str]]:
    (tests, test_seconds, source), warnings = load_tests(args.junit)
    record = TimingRecord(
        job=args.job,
        os=args.os_name,
        workflow=args.workflow,
        duration=round(max(0.0, clock() - args.start), 1),
        commit=os.environ.get("GITHUB_SHA", ""),
        run_id=os.environ.get("GITHUB_RUN_ID", ""),
        tests=tests,
        test_seconds=None if test_seconds is None else round(test_seconds, 1),
        test_seconds_source=source,
    )
    if args.output:
        os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
        with open(args.output, "w", encoding="utf-8") as handle:
            json.dump(record.to_json(), handle, indent=2, sort_keys=True)
    return record, warnings


def thresholds_from(args: argparse.Namespace) -> Thresholds:
    return Thresholds(runs=args.runs, tolerance=args.tolerance, min_delta=args.min_delta, ceiling=args.ceiling)


def run_record(args: argparse.Namespace, clock: Callable[[], float]) -> Verdict:
    record, warnings = measure(args, clock)
    summary = (
        f"Recorded {artefact_name(record.workflow, record.job, record.os)}: {record.duration:.0f} s, "
        f"{len(record.tests)} tests."
    )
    seconds, kind = record.judged()
    if kind:
        summary += f" The {noise.took(seconds, kind)}."
    verdict = check_ceiling(seconds, thresholds_from(args), kind) or Verdict(True, ())
    return Verdict(verdict.passed, (*warnings, summary, *verdict.lines))


def judged_values(record: TimingRecord, window: Sequence[TimingRecord]) -> tuple[float, list[float], Judged]:
    seconds, kind = record.judged()
    lacking = sum(1 for baseline in window if baseline.judged()[1] != kind)
    if not lacking:
        return seconds, [baseline.judged()[0] for baseline in window], Judged(seconds, kind, kind)
    note = noise.fallback_note(lacking, len(window), kind) if kind else ""
    return record.duration, [baseline.duration for baseline in window], Judged(seconds, kind, note=note)


def write_step_summary(lines: Sequence[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def run_compare(
    args: argparse.Namespace,
    clock: Callable[[], float],
    fetcher: Callable[[str, str, int], list[TimingRecord]],
) -> Verdict:
    record, warnings = measure(args, clock)
    thresholds = thresholds_from(args)
    name = artefact_name(record.workflow, record.job, record.os)
    if args.repo:
        baselines, fetch_warnings = safe_fetch(lambda: fetcher(args.repo, name, thresholds.runs))
    else:
        baselines, fetch_warnings = [], ["::warning::No --repo given, so no baseline was fetched."]
    duration, values, judged = judged_values(record, baselines[: thresholds.runs])
    verdict = evaluate(duration, values, thresholds, args.override_label_present == "true", judged)
    report: list[str] = []
    if args.junit:
        history = [baseline.tests for baseline in baselines]
        verdict, report = noise.rejudge(verdict, record.tests, history), noise.per_test_report(record.tests, history)
    write_step_summary([f"### Timing gate: {name}", "", *map(noise.without_command, verdict.lines), "", *report])
    return Verdict(verdict.passed, (*warnings, *fetch_warnings, *verdict.lines, *report))


def github_fetcher(repo: str, name: str, runs: int) -> list[TimingRecord]:
    return fetch_baseline(repo, name, runs, os.environ.get("GITHUB_TOKEN", ""))


def main(
    argv: Sequence[str] | None = None,
    clock: Callable[[], float] = time.time,
    fetcher: Callable[[str, str, int], list[TimingRecord]] = github_fetcher,
) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    verdict = run_record(args, clock) if args.mode == "record" else run_compare(args, clock, fetcher)
    for line in verdict.lines:
        print(line)
    return 0 if verdict.passed else 1


if __name__ == "__main__":
    sys.exit(main())
