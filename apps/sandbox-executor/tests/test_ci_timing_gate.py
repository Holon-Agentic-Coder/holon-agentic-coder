from __future__ import annotations

import http.client
import json
import re
import subprocess
import sys
import time
import urllib.request
import zlib
from pathlib import Path

import pytest

from scripts import ci_timing_noise as noise
from scripts.check_ci_runtime_budget import main as budget_main
from scripts.ci_timing_gate import (
    OVERRIDE_LABEL,
    artefact_name,
    build_parser,
    evaluate,
    exceeds_relative,
    fetch_baseline,
    main,
    read_junit,
    rolling_median,
    safe_fetch,
)
from scripts.ci_timing_record import Thresholds, TimingRecord
from scripts.ci_timing_shards import UBUNTU_SHARDS
from tests.ci_timing_fixtures import (
    GITHUB_RUN_VARIABLES,
    UNIT_ARTEFACT_NAME,
    artefact,
    failing_fetcher,
    fake_fetcher,
    fixed_clock,
    gate_args,
    unit_timing_record,
    write_junit,
    zipped,
)
from tests.test_ci_bookkeeping_wiring import job_lines, split_steps

DEFAULTS = Thresholds()
ADVISORY = Thresholds(ceiling=900.0, advisory_ceiling=True)


@pytest.fixture(autouse=True)
def without_github_run_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in GITHUB_RUN_VARIABLES:
        monkeypatch.delenv(name, raising=False)


def test_rolling_median_odd_even_and_empty() -> None:
    assert rolling_median([3.0, 1.0, 2.0]) == 2.0
    assert rolling_median([1.0, 2.0, 3.0, 4.0]) == 2.5
    assert rolling_median([]) is None


def test_artefact_name_includes_workflow_job_and_os() -> None:
    assert artefact_name("make", "build", "macos-latest") == "ci-timing-make-build-macos-latest"


def test_pass_inside_tolerance() -> None:
    verdict = evaluate(140.0, [100.0] * 5, DEFAULTS, override=False)
    assert verdict.passed
    assert "Timing gate passed" in verdict.lines[0]


def test_tolerance_exceeded_but_not_minimum_delta_passes() -> None:
    assert not exceeds_relative(200.0, 100.0, DEFAULTS)
    assert evaluate(200.0, [100.0] * 5, DEFAULTS, override=False).passed


def test_minimum_delta_exceeded_but_not_tolerance_passes() -> None:
    assert not exceeds_relative(450.0, 320.0, DEFAULTS)
    assert evaluate(450.0, [320.0] * 5, DEFAULTS, override=False).passed


def test_fails_only_when_tolerance_and_delta_both_exceeded() -> None:
    assert exceeds_relative(260.0, 100.0, DEFAULTS)
    verdict = evaluate(260.0, [100.0] * 5, DEFAULTS, override=False)
    assert not verdict.passed
    assert verdict.lines[0].startswith("::error::Timing regression")
    assert OVERRIDE_LABEL in verdict.lines[0]


def test_only_the_last_n_records_form_the_median() -> None:
    assert evaluate(260.0, [100.0] * 5 + [1000.0], DEFAULTS, override=False).passed is False


@pytest.mark.parametrize("baselines", [[590.0] * 5, [], [100.0]])
@pytest.mark.parametrize("override", [False, True])
def test_ceiling_fails_whatever_the_baseline_or_label(baselines: list[float], override: bool) -> None:
    verdict = evaluate(601.0, baselines, DEFAULTS, override=override)
    assert not verdict.passed
    assert "ceiling cannot be overridden" in verdict.lines[0]
    assert "--ceiling" in verdict.lines[0]


def test_exactly_at_ceiling_passes() -> None:
    assert evaluate(600.0, [], DEFAULTS, override=False).passed


def test_ceiling_advisory_flag_defaults_to_false() -> None:
    argv = ["compare", "--workflow", "w", "--job", "j", "--os", "o", "--start", "1.0"]
    assert build_parser().parse_args(argv).ceiling_advisory == "false"
    assert DEFAULTS.advisory_ceiling is False


@pytest.mark.parametrize("baselines", [[], [800.0] * 5, [900.0] * 5])
@pytest.mark.parametrize("override", [False, True])
def test_advisory_ceiling_passes_whatever_the_baseline_or_label(baselines: list[float], override: bool) -> None:
    verdict = evaluate(901.0, baselines, ADVISORY, override=override)
    assert verdict.passed, verdict.lines
    assert "::error::" not in verdict.lines[0]
    assert "ceiling cannot be overridden" not in verdict.lines[0]


def test_advisory_ceiling_warning_reads_like_the_ceiling_error() -> None:
    line = noise.advisory_ceiling_warning(noise.over_ceiling(noise.took(682.0), 600.0))
    assert line.startswith("::warning::")
    assert "Job took 682 s, above the 600 s ceiling" in line
    assert line.endswith("The ceiling is advisory for this job, so the gate does not fail.")


def test_advisory_ceiling_still_fails_a_relative_regression() -> None:
    verdict = evaluate(260.0, [100.0] * 5, Thresholds(advisory_ceiling=True), override=False)
    assert not verdict.passed
    assert verdict.lines[0].startswith("::error::Timing regression")


def test_main_compare_above_advisory_ceiling_exits_zero_with_the_warning(capsys: pytest.CaptureFixture[str]) -> None:
    args = gate_args("compare", "--ceiling-advisory", "true", "--ceiling", "900")
    assert main(args, clock=fixed_clock(901.0), fetcher=fake_fetcher([unit_timing_record(duration=850.0)] * 5)) == 0
    out = capsys.readouterr().out
    assert "::warning::Job took 901 s, above the 900 s ceiling" in out
    assert "The ceiling is advisory for this job, so the gate does not fail." in out


def test_main_record_above_advisory_ceiling_exits_zero_with_the_warning(capsys: pytest.CaptureFixture[str]) -> None:
    args = gate_args("record", "--ceiling-advisory", "true", "--ceiling", "900")
    assert main(args, clock=fixed_clock(901.0), fetcher=failing_fetcher) == 0
    out = capsys.readouterr().out
    assert "::warning::Job took 901 s, above the 900 s ceiling" in out
    assert "The ceiling is advisory for this job, so the gate does not fail." in out


def test_ceiling_advisory_true_runs_the_gate_script_and_exits_zero() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    argv = [
        sys.executable,
        str(repo_root / "scripts" / "ci_timing_gate.py"),
        "compare",
        "--workflow",
        "test-unit",
        "--job",
        "unit",
        "--os",
        "ubuntu-latest",
        "--start",
        str(time.time() - 700),
        "--ceiling",
        "600",
        "--ceiling-advisory",
        "true",
    ]
    result = subprocess.run(argv, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "::warning::Job took" in result.stdout
    assert "The ceiling is advisory for this job, so the gate does not fail." in result.stdout
    assert "::error::" not in result.stdout


@pytest.mark.parametrize("count", [0, 1, 4])
def test_cold_start_skips_relative_check_with_notice(count: int) -> None:
    verdict = evaluate(599.0, [10.0] * count, DEFAULTS, override=False)
    assert verdict.passed
    assert verdict.lines[0].startswith("::notice::Cold start")
    assert f"{count} of 5" in verdict.lines[0]


def test_override_turns_relative_failure_into_warning_naming_label() -> None:
    verdict = evaluate(260.0, [100.0] * 5, DEFAULTS, override=True)
    assert verdict.passed
    assert verdict.lines[0].startswith("::warning::")
    assert OVERRIDE_LABEL in verdict.lines[0]


def test_main_override_flag_passes_relative_regression(capsys: pytest.CaptureFixture[str]) -> None:
    fetch = fake_fetcher([unit_timing_record(duration=100.0)] * 5)
    args = gate_args("compare", "--override-label-present", "true")
    assert main(args, clock=fixed_clock(260.0), fetcher=fetch) == 0
    assert f"::warning::Timing regression accepted by the '{OVERRIDE_LABEL}' label" in capsys.readouterr().out


def test_report_does_not_fail_on_its_own(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    junit = tmp_path / "unit-report.xml"
    write_junit(junit, {"tests.m::slow": 60.0})
    fetch = fake_fetcher([unit_timing_record(duration=100.0, tests={"tests.m::slow": 5.0})] * 5)
    assert main(gate_args("compare", "--junit", str(junit)), clock=fixed_clock(110.0), fetcher=fetch) == 0
    out = capsys.readouterr().out
    assert "| `tests.m::slow` | 5.0 | 60.0 | +55.0 |" in out
    assert "Timing gate passed" in out


def test_report_appended_to_failure_and_step_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    junit = tmp_path / "unit-report.xml"
    write_junit(junit, {"tests.m::slow": 160.0})
    fetch = fake_fetcher([unit_timing_record(duration=100.0, tests={"tests.m::slow": 5.0})] * 5)
    assert main(gate_args("compare", "--junit", str(junit)), clock=fixed_clock(400.0), fetcher=fetch) == 1
    out = capsys.readouterr().out
    error_at = out.index("::error::Timing regression")
    assert out.index("| `tests.m::slow`", error_at) > error_at
    assert out.count("| `tests.m::slow`") == 1
    text = summary.read_text()
    assert "### Timing gate: ci-timing-test-unit-unit-ubuntu-latest" in text
    assert "`tests.m::slow`" in text


def test_read_junit_nested_missing_time_and_duplicate_names(tmp_path: Path) -> None:
    report = tmp_path / "report.xml"
    report.write_text(
        "<testsuites><testsuite name='outer'><testsuite name='inner'>"
        "<testcase classname='pkg.a' name='test_x' time='1.5'/>"
        "<testcase classname='pkg.b' name='test_x' time='2.25'/>"
        "<testcase classname='pkg.c' name='test_y'/>"
        "<testcase classname='pkg.d' name='test_z' time=''/>"
        "</testsuite></testsuite></testsuites>"
    )
    assert read_junit(str(report))[0] == {
        "pkg.a::test_x": 1.5,
        "pkg.b::test_x": 2.25,
        "pkg.c::test_y": 0.0,
        "pkg.d::test_z": 0.0,
    }


def test_read_junit_prefers_the_suite_time_over_the_sum(tmp_path: Path) -> None:
    report = tmp_path / "report.xml"
    write_junit(report, {"tests.m::a": 30.0, "tests.m::b": 50.0}, suite_time=41.5)
    assert read_junit(str(report)) == ({"tests.m::a": 30.0, "tests.m::b": 50.0}, 41.5, "suite")
    assert read_junit(str(report))[0] == {"tests.m::a": 30.0, "tests.m::b": 50.0}


def test_read_junit_sums_the_test_cases_without_a_suite_time(tmp_path: Path) -> None:
    report = tmp_path / "report.xml"
    write_junit(report, {"tests.m::a": 30.0, "tests.m::b": 50.0})
    assert read_junit(str(report)) == ({"tests.m::a": 30.0, "tests.m::b": 50.0}, 80.0, "sum")


@pytest.mark.parametrize("suite_time", ["0", "0.000", "", "-3", "nan", "inf", "fast", "1e3"])
def test_read_junit_ignores_a_suite_time_that_is_not_a_positive_decimal(tmp_path: Path, suite_time: str) -> None:
    report = tmp_path / "report.xml"
    report.write_text(f"<testsuite time='{suite_time}'><testcase classname='m' name='a' time='2.5'/></testsuite>")
    assert read_junit(str(report)) == ({"m::a": 2.5}, 2.5, "sum")


def test_read_junit_sums_top_level_suites_and_never_counts_nested_ones_twice(tmp_path: Path) -> None:
    report = tmp_path / "report.xml"
    report.write_text(
        "<testsuites>"
        "<testsuite name='first' time='10.5'><testsuite name='inner' time='9.0'>"
        "<testcase classname='m' name='a' time='4.0'/></testsuite></testsuite>"
        "<testsuite name='second' time='20.25'><testcase classname='m' name='b' time='7.0'/></testsuite>"
        "</testsuites>"
    )
    assert read_junit(str(report)) == ({"m::a": 4.0, "m::b": 7.0}, 30.75, "suite")
    report.write_text(report.read_text().replace(" time='20.25'", ""))
    assert read_junit(str(report)) == ({"m::a": 4.0, "m::b": 7.0}, 11.0, "sum")


def test_read_junit_takes_a_testsuite_root_as_the_top_level_suite(tmp_path: Path) -> None:
    report = tmp_path / "report.xml"
    report.write_text(
        "<testsuite time='12.0'><testsuite time='99.0'><testcase classname='m' name='a'/></testsuite></testsuite>"
    )
    assert read_junit(str(report)) == ({"m::a": 0.0}, 12.0, "suite")


def test_read_junit_without_test_cases_or_suite_time_has_no_test_time(tmp_path: Path) -> None:
    report = tmp_path / "report.xml"
    report.write_text("<testsuites><testsuite name='pytest'/></testsuites>")
    assert read_junit(str(report)) == ({}, None, "")
    report.write_text("<testsuites/>")
    assert read_junit(str(report)) == ({}, None, "")


def test_fetch_baseline_filters_limits_and_keeps_token_unredirected() -> None:
    entries = [artefact(i) for i in range(1, 8)]
    entries += [artefact(20, branch="feature"), artefact(21, expired=True), artefact(22, head_repo=2)]
    requests: list[urllib.request.Request] = []

    def opener(request: urllib.request.Request) -> bytes:
        requests.append(request)
        if "artifacts?name=" in request.full_url:
            return json.dumps({"artifacts": entries}).encode()
        index = int(request.full_url.rsplit("/", 1)[1])
        return zipped(unit_timing_record(duration=float(index)))

    records = fetch_baseline("owner/repo", "ci-timing-test-unit-unit-ubuntu-latest", 5, "secret-value", opener)
    assert [r.duration for r in records] == [7.0, 6.0, 5.0, 4.0, 3.0]
    assert "name=ci-timing-test-unit-unit-ubuntu-latest" in requests[0].full_url
    for request in requests:
        assert request.unredirected_hdrs["Authorization"] == "Bearer secret-value"
        assert "Authorization" not in request.headers


def test_fetch_error_degrades_to_cold_start_with_warning(capsys: pytest.CaptureFixture[str]) -> None:
    records, warnings = safe_fetch(lambda: failing_fetcher("owner/repo", "name", 5))
    assert records == []
    assert warnings[0].startswith("::warning::Could not fetch the timing baseline")
    assert main(gate_args("compare"), clock=fixed_clock(500.0), fetcher=failing_fetcher) == 0
    out = capsys.readouterr().out
    assert "::warning::Could not fetch" in out
    assert "::notice::Cold start" in out


def test_bad_archive_degrades_to_cold_start() -> None:
    def opener(request: urllib.request.Request) -> bytes:
        if "artifacts?name=" in request.full_url:
            return json.dumps({"artifacts": [artefact(1)]}).encode()
        return b"not a zip"

    records, warnings = safe_fetch(lambda: fetch_baseline("o/r", UNIT_ARTEFACT_NAME, 5, "", opener))
    assert records == []
    assert "BadZipFile" in warnings[0]


def test_non_object_listing_degrades_to_cold_start() -> None:
    records, warnings = safe_fetch(lambda: fetch_baseline("o/r", "n", 5, "", lambda request: b"[]"))
    assert records == []
    assert "AttributeError" in warnings[0]


@pytest.mark.parametrize(
    "error",
    [
        http.client.IncompleteRead(b"partial"),
        http.client.BadStatusLine("garbage"),
        zlib.error("invalid stored block lengths"),
        EOFError(),
        RuntimeError("File is encrypted"),
        TimeoutError("timed out"),
    ],
)
def test_download_error_degrades_to_cold_start(error: BaseException) -> None:
    def opener(request: urllib.request.Request) -> bytes:
        if "artifacts?name=" in request.full_url:
            return json.dumps({"artifacts": [artefact(1)]}).encode()
        raise error

    records, warnings = safe_fetch(lambda: fetch_baseline("o/r", UNIT_ARTEFACT_NAME, 5, "", opener))
    assert records == []
    assert type(error).__name__ in warnings[0]
    assert "treating as cold start" in warnings[0]


def test_cold_start_compare_reports_per_test_skipped(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    junit = tmp_path / "unit-report.xml"
    write_junit(junit, {"tests.m::slow": 60.0})
    assert main(gate_args("compare", "--junit", str(junit)), clock=fixed_clock(110.0), fetcher=fake_fetcher([])) == 0
    out = capsys.readouterr().out
    assert "Per-test report: skipped" in out
    assert "no test grew" not in out


def test_main_record_writes_record_and_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_SHA", "cc4bf1b")
    monkeypatch.setenv("GITHUB_RUN_ID", "40812897144")
    junit = tmp_path / "unit-report.xml"
    write_junit(junit, {"tests.m::fast": 0.5})
    output = tmp_path / "ci-timing" / "record.json"
    args = gate_args("record", "--junit", str(junit), "--output", str(output))
    assert main(args, clock=fixed_clock(132.0), fetcher=failing_fetcher) == 0
    data = json.loads(output.read_text())
    assert data["duration_seconds"] == 132.0
    assert data["commit"] == "cc4bf1b"
    assert data["run_id"] == "40812897144"
    assert data["tests"] == {"tests.m::fast": 0.5}
    assert TimingRecord.from_json(data).job == "unit"
    assert "Recorded ci-timing-test-unit-unit-ubuntu-latest: 132 s, 1 tests." in capsys.readouterr().out


def test_main_record_enforces_ceiling() -> None:
    assert main(gate_args("record"), clock=fixed_clock(682.0), fetcher=failing_fetcher) == 1


def test_main_missing_or_bad_start_exits_two() -> None:
    args = ["record", "--workflow", "w", "--job", "j", "--os", "o"]
    assert main(args, clock=fixed_clock(1.0), fetcher=failing_fetcher) == 2
    assert main([*args, "--start", ""], clock=fixed_clock(1.0), fetcher=failing_fetcher) == 2


def test_compare_without_repo_is_cold_start(capsys: pytest.CaptureFixture[str]) -> None:
    args = gate_args("compare")
    args = args[: args.index("--repo")]
    fetch = fake_fetcher([unit_timing_record(duration=1.0)] * 5)
    assert main(args, clock=fixed_clock(300.0), fetcher=fetch) == 0
    assert fetch.calls == []  # type: ignore[attr-defined]
    assert "::notice::Cold start" in capsys.readouterr().out


def test_parser_accepts_the_unit_workflow_command_with_every_flag_unchanged() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    content = (repo_root / ".github" / "workflows" / "test-unit.yml").read_text(encoding="utf-8")
    start = content.index("python3 scripts/ci_timing_gate.py")
    command = content[start : content.index("- name:", start)]
    flags = ["--workflow", "--job", "--os", "--start", "--runs", "--tolerance", "--min-delta", "--ceiling"]
    flags += ["--ceiling-advisory", "--junit", "--repo", "--output", "--override-label-present"]
    assert re.findall(r"--[a-z-]+", command) == flags

    values = ["test-unit", "unit-shard-1", "macos-latest", "1795524851", "5", "0.5", "150", "600"]
    values += ["true", "unit-report.xml", "owner/repo", "ci-timing/record.json", "true"]
    argv = ["compare", *(part for pair in zip(flags, values, strict=True) for part in pair)]
    assert vars(build_parser().parse_args(argv)) == {
        "mode": "compare",
        "workflow": "test-unit",
        "job": "unit-shard-1",
        "os_name": "macos-latest",
        "start": 1795524851.0,
        "runs": 5,
        "tolerance": 0.5,
        "min_delta": 150.0,
        "ceiling": 600.0,
        "ceiling_advisory": "true",
        "junit": "unit-report.xml",
        "repo": "owner/repo",
        "output": "ci-timing/record.json",
        "override_label_present": "true",
    }


MAIN_COMMITS = (
    "a3f1f79",
    "21411eb",
    "fbabb3a",
    "b3e2727",
    "e3bbd67",
    "e0dfd24",
    "fbd3b35",
    "0e54457",
    "acb5dc0",
    "b1b5a1b",
    "f09ca5e",
    "e187393",
    "cc4bf1b",
)
MAIN_DURATIONS: dict[str, tuple[float, ...]] = {
    "unit ubuntu": (178, 107, 256, 286, 429, 432, 251, 136, 139, 129, 86, 123, 132),
    "unit macOS": (175, 160, 218, 395, 682, 609, 404, 133, 223, 202, 138, 177, 131),
    "integration": (162, 136, 170, 141, 158, 156, 131, 178, 138, 174, 134, 153, 153),
    "stress": (85, 89, 100, 156, 142, 137, 430, 163, 278, 262, 215, 265, 263),
    "hygiene": (32, 29, 28, 25, 21, 25, 27, 24, 46, 28, 23, 22, 28),
    "make ubuntu": (6, 4, 7, 6, 4, 6, 5, 7, 7, 5, 4, 5, 5),
    "make macOS": (10, 6, 9, 11, 11, 12, 11, 12, 10, 8, 7, 10, 10),
}


def replay_relative_failures() -> dict[tuple[str, str], float]:
    flagged: dict[tuple[str, str], float] = {}
    for label, series in MAIN_DURATIONS.items():
        for index in range(DEFAULTS.runs, len(series)):
            median = rolling_median(list(reversed(series[max(0, index - DEFAULTS.runs) : index])))
            assert median is not None
            if exceeds_relative(series[index], median, DEFAULTS):
                flagged[(label, MAIN_COMMITS[index])] = median
    return flagged


def test_replay_relative_check_flags_exactly_the_cited_regressions() -> None:
    assert replay_relative_failures() == {
        ("unit ubuntu", "e0dfd24"): 256.0,
        ("unit macOS", "e0dfd24"): 218.0,
        ("stress", "fbd3b35"): 137.0,
        ("stress", "acb5dc0"): 156.0,
    }


def test_replay_ceiling_fails_only_the_slow_macos_unit_runs() -> None:
    failing = {
        (label, MAIN_COMMITS[index])
        for label, series in MAIN_DURATIONS.items()
        for index, duration in enumerate(series)
        if not evaluate(duration, [], DEFAULTS, override=True).passed
    }
    assert failing == {("unit macOS", "e3bbd67"), ("unit macOS", "e0dfd24")}


@pytest.mark.parametrize("label", sorted(MAIN_DURATIONS))
def test_replay_four_most_recent_main_runs_pass(label: str) -> None:
    series = MAIN_DURATIONS[label]
    for index in range(len(series) - 4, len(series)):
        verdict = evaluate(
            series[index], list(reversed(series[max(0, index - DEFAULTS.runs) : index])), DEFAULTS, override=False
        )
        assert verdict.passed, (label, MAIN_COMMITS[index], verdict.lines)
        assert verdict.lines[0].startswith("Timing gate passed"), (label, MAIN_COMMITS[index])


def test_replay_682_second_unit_run_fails_ceiling() -> None:
    verdict = evaluate(682.0, [], DEFAULTS, override=True)
    assert not verdict.passed
    assert "600 s ceiling" in verdict.lines[0]


@pytest.mark.parametrize("duration", [132.0, 131.0, 153.0, 263.0, 278.0, 28.0, 46.0, 5.0, 10.0, 12.0])
def test_replay_recent_main_durations_pass_ceiling(duration: float) -> None:
    assert evaluate(duration, [], DEFAULTS, override=False).passed


MACOS_THRESHOLDS = Thresholds(min_delta=150.0)
MACOS_NOISE_DURATIONS = (312.7, 332.0, 370.2)
MACOS_BASELINE_MEDIANS = (235.0, 280.0, 306.0)


@pytest.mark.parametrize("duration", MACOS_NOISE_DURATIONS)
@pytest.mark.parametrize("median", MACOS_BASELINE_MEDIANS)
def test_macos_min_delta_passes_the_recorded_noise_cases(duration: float, median: float) -> None:
    verdict = evaluate(duration, [median] * 5, MACOS_THRESHOLDS, override=False)
    assert verdict.passed, verdict.lines


def test_macos_min_delta_still_fails_a_real_slowdown() -> None:
    assert exceeds_relative(480.0, 280.0, MACOS_THRESHOLDS)
    verdict = evaluate(480.0, [280.0] * 5, MACOS_THRESHOLDS, override=False)
    assert not verdict.passed
    assert verdict.lines[0].startswith("::error::Timing regression")


@pytest.mark.parametrize("baselines", [[], [280.0] * 5, [235.0] * 5])
@pytest.mark.parametrize("override", [False, True])
def test_macos_ceiling_fails_601_seconds_whatever_the_baseline_or_label(baselines: list[float], override: bool) -> None:
    verdict = evaluate(601.0, baselines, MACOS_THRESHOLDS, override=override)
    assert not verdict.passed
    assert "ceiling cannot be overridden" in verdict.lines[0]


def test_macos_cold_start_passes_noise_but_not_the_ceiling() -> None:
    assert evaluate(370.2, [], MACOS_THRESHOLDS, override=False).passed
    assert not evaluate(601.0, [], MACOS_THRESHOLDS, override=False).passed


def test_unit_workflow_compares_with_main_per_runner_os() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    text = (repo_root / ".github" / "workflows" / "test-unit.yml").read_text(encoding="utf-8")
    content = "\n".join(job_lines(text, "unit"))

    assert "- name: CI Timing Gate (compare with main)" in content
    assert "scripts/ci_timing_gate.py" in content
    assert "./.github/actions/ci-timing-gate" not in content

    assert content.index("Record job start time") < content.index("actions/checkout")
    assert "github.event_name == 'pull_request' && 'compare' || 'record'" in content

    assert re.search(r"- os: macos-latest\n\s+timing-min-delta: 150\b", content)
    assert '--min-delta "${{ matrix.timing-min-delta }}"' in content

    assert "--ceiling 900" in content
    assert "CEILING_ADVISORY: ${{ matrix.os == 'macos-latest' }}" in content
    assert '--ceiling-advisory "$CEILING_ADVISORY"' in content
    assert content.index("--ceiling 900") < content.index("--ceiling-advisory")
    assert "timing-regression-accepted" in content
    assert '--job "${{ matrix.timing-job }}"' in content
    assert "name: ci-timing-test-unit-${{ matrix.timing-job }}-${{ matrix.os }}" in content
    assert "if: github.event_name == 'push' && github.ref == 'refs/heads/main'" in content


@pytest.mark.parametrize("shard", range(1, UBUNTU_SHARDS + 1))
def test_every_ubuntu_unit_shard_has_a_hard_ceiling_and_a_baseline_of_its_own(shard: int) -> None:
    text = (Path(__file__).resolve().parents[3] / ".github" / "workflows" / "test-unit.yml").read_text("utf-8")
    job = "\n".join(job_lines(text, "unit-shard"))
    leg = {"${{ matrix.shard }}": str(shard), "${{ matrix.os }}": "ubuntu-latest"}
    for expression, value in leg.items():
        job = job.replace(expression, value)
    steps = {step.name: step.text for step in split_steps(job)}
    gate = steps["CI Timing Gate (compare with main)"]

    assert re.search(r"- os: ubuntu-latest\n\s+timing-min-delta: 120\b", job)
    assert f'--workflow test-unit --job "unit-ubuntu-shard-{shard}" --os "ubuntu-latest" ' in gate
    assert '--min-delta "${{ matrix.timing-min-delta }}" --ceiling 900 ' in gate
    assert "--ceiling-advisory false " in gate
    assert "github.event_name == 'pull_request' && 'compare' || 'record'" in gate
    assert (
        f"          name: {artefact_name('test-unit', f'unit-ubuntu-shard-{shard}', 'ubuntu-latest')}\n"
        in steps["Upload timing record"]
    )


@pytest.mark.parametrize("shard", range(1, UBUNTU_SHARDS + 1))
@pytest.mark.parametrize(
    ("job_key", "timing_job"),
    [
        ("workspace-survival-shard", "workspace-survival-shard"),
        ("hermetic-canary-guard", "hermetic-canary-guard-shard"),
    ],
)
def test_every_stress_shard_has_a_baseline_of_its_own(job_key: str, timing_job: str, shard: int) -> None:
    text = (Path(__file__).resolve().parents[3] / ".github" / "workflows" / "test-stress.yml").read_text("utf-8")
    job = "\n".join(job_lines(text, job_key))
    job = job.replace("${{ matrix.shard }}", str(shard)).replace("${{ matrix.os }}", "ubuntu-latest")
    steps = {step.name: step.text for step in split_steps(job)}

    assert f'--workflow test-stress --job "{timing_job}-{shard}" --os "ubuntu-latest" ' in steps["Timing gate"]
    assert (
        f"          name: {artefact_name('test-stress', f'{timing_job}-{shard}', 'ubuntu-latest')}\n"
        in steps["Upload timing record"]
    )
    assert re.findall(r"--job (\S+)", text) == [
        '"workspace-survival-shard-${{',
        '"hermetic-canary-guard-shard-${{',
    ]


@pytest.mark.parametrize(
    ("workflow_name", "ceiling"),
    [("test-stress.yml", "900"), ("build-images.yml", "600")],
)
def test_workflow_pins_the_literal_advisory_flag_directly_after_its_ceiling(workflow_name: str, ceiling: str) -> None:
    repo_root = Path(__file__).resolve().parents[3]
    content = (repo_root / ".github" / "workflows" / workflow_name).read_text(encoding="utf-8")
    start = content.index("python3 scripts/ci_timing_gate.py")
    command = content[start : content.index("- name:", start)]
    flags = re.findall(r"--[a-z-]+", command)
    ceiling_position = flags.index("--ceiling")
    assert command.count(f"--ceiling {ceiling} ") == 1
    assert flags[ceiling_position + 1] == "--ceiling-advisory"
    assert "--ceiling-advisory true " in command
    assert "--ceiling-advisory $" not in command


def test_every_workflow_calling_the_gate_with_a_ceiling_also_sets_the_advisory_flag() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    workflows_dir = repo_root / ".github" / "workflows"
    ceiling_callers = []
    for path in sorted(workflows_dir.glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        # why: the trailing space in "--ceiling " keeps prose mentions from matching a real flag call
        if "scripts/ci_timing_gate.py" in text and "--ceiling " in text:
            ceiling_callers.append(path.name)
    assert ceiling_callers == ["build-images.yml", "test-stress.yml", "test-unit.yml"]
    for name in ceiling_callers:
        assert "--ceiling-advisory" in (workflows_dir / name).read_text(encoding="utf-8")


def test_every_workflow_wires_start_and_check_steps() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    workflows_dir = repo_root / ".github" / "workflows"
    expected_workflows = [
        "docker-build.yml",
        "make.yml",
        "test-hygiene.yml",
        "test-integration.yml",
    ]

    for wf_name in expected_workflows:
        wf_path = workflows_dir / wf_name
        assert wf_path.is_file(), f"Workflow file {wf_name} missing"
        content = wf_path.read_text(encoding="utf-8")

        assert "./.github/actions/ci-timing-gate" in content, f"{wf_name} missing action reference"
        assert "phase: start" in content, f"{wf_name} missing start phase"
        assert "phase: check" in content, f"{wf_name} missing check phase"
        assert "if: always()" in content, f"{wf_name} missing if: always() on check step"

        checkout_pos = content.find("actions/checkout@v7")
        if checkout_pos == -1:
            checkout_pos = content.find("actions/checkout")
        assert checkout_pos != -1, f"{wf_name} missing checkout step"
        start_pos = content.find("phase: start")
        assert checkout_pos < start_pos, f"{wf_name} must checkout repo before running ci-timing-gate start"

    action_path = repo_root / ".github" / "actions" / "ci-timing-gate" / "action.yml"
    assert action_path.is_file(), "Composite action definition missing"
    action_content = action_path.read_text(encoding="utf-8")
    assert "CI_JOB_START_EPOCH" in action_content, "action.yml must define CI_JOB_START_EPOCH"
    assert "scripts/check_ci_runtime_budget.py" in action_content, (
        "action.yml must invoke scripts/check_ci_runtime_budget.py"
    )

    assert not (repo_root / ".github" / "actions" / "docker-pull").exists()


def test_check_ci_runtime_budget_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    summary = tmp_path / "summary.md"
    now = time.time()
    ret = budget_main(["--start-epoch", str(now - 10.0), "--max-seconds", "300.0", "--step-summary", str(summary)])
    assert ret == 0
    out = capsys.readouterr().out
    assert "CI runtime budget check passed" in out
    summary_text = summary.read_text(encoding="utf-8")
    assert "### CI Runtime Budget Check: PASSED" in summary_text
    record_data = json.loads((tmp_path / "ci-timing" / "record.json").read_text(encoding="utf-8"))
    assert record_data["passed"] is True
    assert record_data["max_seconds"] == 300.0


def test_check_ci_runtime_budget_exceeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    summary = tmp_path / "summary.md"
    now = time.time()
    ret = budget_main(["--start-epoch", str(now - 400.0), "--max-seconds", "300.0", "--step-summary", str(summary)])
    assert ret == 1
    out = capsys.readouterr().out
    assert "::error::CI runtime budget exceeded" in out
    summary_text = summary.read_text(encoding="utf-8")
    assert "### CI Runtime Budget Check: FAILED" in summary_text
    record_data = json.loads((tmp_path / "ci-timing" / "record.json").read_text(encoding="utf-8"))
    assert record_data["passed"] is False


def _shard_timing_record(
    shard: int,
    *,
    duration: float,
    workflow: str = "test-unit",
    os_name: str = "ubuntu-latest",
    job: str | None = None,
) -> TimingRecord:
    return TimingRecord(
        job=job or f"unit-ubuntu-shard-{shard}",
        os=os_name,
        workflow=workflow,
        duration=duration,
    )


def test_fetch_baseline_filters_by_exact_shard_artefact_name() -> None:
    shard_1_name = artefact_name("test-unit", "unit-ubuntu-shard-1", "ubuntu-latest")
    shard_2_name = artefact_name("test-unit", "unit-ubuntu-shard-2", "ubuntu-latest")
    unsharded_name = artefact_name("test-unit", "unit", "ubuntu-latest")
    entries = [
        artefact(1, name=unsharded_name),
        artefact(2, name=shard_2_name),
        artefact(3, name=shard_1_name),
        artefact(4, name=shard_1_name),
        {key: value for key, value in artefact(5).items() if key != "name"},
    ]
    records_by_id = {
        1: unit_timing_record(duration=900.0),
        2: _shard_timing_record(2, duration=500.0),
        3: _shard_timing_record(1, duration=110.0),
        4: _shard_timing_record(1, duration=120.0),
        5: _shard_timing_record(1, duration=130.0),
    }

    def opener(request: urllib.request.Request) -> bytes:
        if "artifacts?name=" in request.full_url:
            return json.dumps({"artifacts": entries}).encode()
        index = int(request.full_url.rsplit("/", 1)[1])
        return zipped(records_by_id[index])

    records = fetch_baseline("owner/repo", shard_1_name, 5, "tok", opener)
    assert [r.job for r in records] == ["unit-ubuntu-shard-1", "unit-ubuntu-shard-1"]
    assert [r.duration for r in records] == [120.0, 110.0]


def test_shard_compares_against_own_baseline_and_cold_starts_without_unsharded_leak(
    capsys: pytest.CaptureFixture[str],
) -> None:
    shard_1_job = "unit-ubuntu-shard-1"
    shard_1_name = artefact_name("test-unit", shard_1_job, "ubuntu-latest")
    unsharded_name = artefact_name("test-unit", "unit", "ubuntu-latest")
    unsharded_entries = [artefact(i, name=unsharded_name) for i in range(1, 6)]

    def unsharded_only_opener(request: urllib.request.Request) -> bytes:
        if "artifacts?name=" in request.full_url:
            return json.dumps({"artifacts": unsharded_entries}).encode()
        return zipped(unit_timing_record(duration=400.0))

    shard_args = [
        "compare",
        "--workflow",
        "test-unit",
        "--job",
        shard_1_job,
        "--os",
        "ubuntu-latest",
        "--start",
        "1000000.0",
        "--repo",
        "owner/repo",
    ]

    assert (
        main(
            shard_args,
            clock=fixed_clock(280.0),
            fetcher=lambda repo, name, runs: fetch_baseline(repo, name, runs, "", unsharded_only_opener),
        )
        == 0
    )
    assert "::notice::Cold start" in capsys.readouterr().out

    mixed_entries = [*unsharded_entries, *(artefact(10 + i, name=shard_1_name) for i in range(1, 6))]

    def mixed_opener(request: urllib.request.Request) -> bytes:
        if "artifacts?name=" in request.full_url:
            return json.dumps({"artifacts": mixed_entries}).encode()
        index = int(request.full_url.rsplit("/", 1)[1])
        if index < 10:
            return zipped(unit_timing_record(duration=500.0))
        return zipped(_shard_timing_record(1, duration=140.0))

    assert (
        main(
            shard_args,
            clock=fixed_clock(280.0),
            fetcher=lambda repo, name, runs: fetch_baseline(repo, name, runs, "", mixed_opener),
        )
        == 1
    )
    assert "::error::Timing regression" in capsys.readouterr().out
