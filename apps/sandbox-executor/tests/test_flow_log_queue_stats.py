from __future__ import annotations

import ast
import os
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from scripts.flow_log_queue_stats import Sample, main, parse_line, render, summarise, window_start

SCRIPT_PATH = Path(__file__).resolve().parents[3] / "scripts" / "flow_log_queue_stats.py"
SUFFIXLESS_SETTLED_LINE = "[2026-01-01T09:00:00Z] [Review Loop] CI wait settled after 15s: 1 passed, 0 failed, 0 other."
STOPPED_ON_FAILURE_LINE = (
    "[2026-01-01T10:00:00Z] [Review Loop] CI wait stopped on a failure after 15s: 0 passed, 1 failed, "
    "1 still pending, 0 other; slowest check 'macos-tests' queued 5s, ran 40s."
)
UNRELATED_LINE = "[2026-01-01T11:00:00Z] [Review Loop] Starting review iteration 1/5 for target '360'."


def settled_line(timestamp: str, name: str, queued: int) -> str:
    return (
        f"[{timestamp}] [Review Loop] CI wait settled after 15s: 1 passed, 0 failed, 0 other; "
        f"slowest check '{name}' queued {queued}s, ran 503s."
    )


MIXED_LOG_OUT_OF_TIME_ORDER = [
    settled_line("2026-01-02T03:00:00Z", "macos-tests", 300),
    settled_line("2026-01-01T08:30:00Z", "macos-tests", 790),
    settled_line("2026-01-01T12:00:00Z", "lint", 2),
    SUFFIXLESS_SETTLED_LINE,
    settled_line("2026-13-01T00:00:00Z", "macos-tests", 60),
    STOPPED_ON_FAILURE_LINE,
    UNRELATED_LINE,
    settled_line("2026-01-01T22:00:00Z", "Tests (macOS-14)", 120),
]


def write_log(path: Path, lines: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def unlistable_directory(tmp_path: Path) -> Iterator[Path]:
    directory = tmp_path / "locked"
    write_log(directory / "flow.log", [settled_line("2026-01-01T01:00:00Z", "macos-tests", 10)])
    directory.chmod(0o000)
    yield directory
    directory.chmod(0o700)


def utc(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def samples_in_one_window(queued_values: list[int]) -> list[Sample]:
    return [Sample(at=utc("2026-01-01T08:30:00Z"), queued_seconds=queued) for queued in queued_values]


def test_parse_line_reads_timestamp_and_queued_seconds_of_a_macos_check() -> None:
    sample = parse_line(settled_line("2026-01-01T08:30:00Z", "macos-tests", 790))
    assert sample == Sample(at=datetime(2026, 1, 1, 8, 30, tzinfo=UTC), queued_seconds=790)


def test_parse_line_matches_macos_in_any_letter_case() -> None:
    sample = parse_line(settled_line("2026-01-01T08:30:00Z", "Tests (macOS-14)", 45))
    assert sample == Sample(at=utc("2026-01-01T08:30:00Z"), queued_seconds=45)


@pytest.mark.parametrize(
    "line",
    [
        SUFFIXLESS_SETTLED_LINE,
        settled_line("2026-01-01T08:30:00Z", "lint", 2),
        settled_line("2026-13-01T00:00:00Z", "macos-tests", 790),
        settled_line("2026-01-01T08:30:00Z", "macos-tests", 790).removeprefix("[2026-01-01T08:30:00Z] "),
        STOPPED_ON_FAILURE_LINE,
    ],
    ids=["no-suffix", "non-macos-name", "unparsable-timestamp", "no-leading-timestamp", "stopped-on-failure"],
)
def test_parse_line_yields_no_sample(line: str) -> None:
    assert parse_line(line) is None


@pytest.mark.parametrize(
    ("at", "window_hours", "expected_start"),
    [
        ("2026-01-01T08:30:00Z", 24, "2026-01-01T00:00:00Z"),
        ("2026-01-01T08:30:00Z", 7, "2026-01-01T07:00:00Z"),
        ("2026-01-01T06:59:59Z", 7, "2026-01-01T00:00:00Z"),
        ("2026-01-02T00:00:00Z", 7, "2026-01-01T21:00:00Z"),
    ],
)
def test_window_start_aligns_to_the_utc_epoch_not_to_midnight(at: str, window_hours: int, expected_start: str) -> None:
    assert window_start(utc(at), window_hours) == utc(expected_start)


@pytest.mark.parametrize(
    ("queued_values", "expected_statistics"),
    [
        ([120, 790, 503], "count=3 median=503.0s longest=790s"),
        ([120, 790], "count=2 median=455.0s longest=790s"),
        ([5, 6], "count=2 median=5.5s longest=6s"),
    ],
    ids=["odd-count", "even-count", "even-count-half-second"],
)
def test_median_of_odd_and_even_counts(queued_values: list[int], expected_statistics: str) -> None:
    lines = render(summarise(samples_in_one_window(queued_values), 24), 0)

    assert lines == [f"2026-01-01T00:00:00Z {expected_statistics}", "skipped=0"]


def test_main_prints_windows_oldest_first_and_counts_unusable_settled_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = write_log(tmp_path / "flow.log", MIXED_LOG_OUT_OF_TIME_ORDER)

    assert main([str(log)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "2026-01-01T00:00:00Z count=2 median=455.0s longest=790s",
        "2026-01-02T00:00:00Z count=1 median=300.0s longest=300s",
        "skipped=3",
    ]


def test_main_groups_by_the_requested_window_hours(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log = write_log(tmp_path / "flow.log", MIXED_LOG_OUT_OF_TIME_ORDER)

    assert main([str(log), "--window-hours", "7"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "2026-01-01T07:00:00Z count=1 median=790.0s longest=790s",
        "2026-01-01T21:00:00Z count=2 median=210.0s longest=300s",
        "skipped=3",
    ]


@pytest.mark.parametrize("window_hours", ["0", "-3", "abc"])
def test_main_rejects_a_window_that_is_not_a_positive_integer(tmp_path: Path, window_hours: str) -> None:
    with pytest.raises(SystemExit) as rejected:
        main([str(tmp_path), "--window-hours", window_hours])

    assert rejected.value.code == 2


def test_main_reads_only_log_files_of_a_directory_tree(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_log(tmp_path / "a.log", [settled_line("2026-01-01T01:00:00Z", "macos-tests", 10)])
    write_log(tmp_path / "nested" / "b.log", [settled_line("2026-01-01T02:00:00Z", "macos-tests", 30)])
    write_log(tmp_path / "notes.txt", [settled_line("2026-01-01T03:00:00Z", "macos-tests", 900)])
    (tmp_path / "archive.log").mkdir()

    assert main([str(tmp_path)]) == 0
    captured = capsys.readouterr()
    assert captured.out.splitlines() == [
        "2026-01-01T00:00:00Z count=2 median=20.0s longest=30s",
        "skipped=0",
    ]
    assert captured.err == ""


def test_main_warns_about_a_missing_path_and_still_reports_the_readable_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = write_log(tmp_path / "flow.log", [settled_line("2026-01-01T01:00:00Z", "macos-tests", 10)])
    missing = tmp_path / "absent.log"

    assert main([str(missing), str(log)]) == 0
    captured = capsys.readouterr()
    assert captured.out.splitlines() == ["2026-01-01T00:00:00Z count=1 median=10.0s longest=10s", "skipped=0"]
    assert "warning" in captured.err
    assert str(missing) in captured.err


def test_main_exits_one_when_no_path_could_be_read(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "absent.log"

    assert main([str(missing)]) == 1
    captured = capsys.readouterr()
    assert captured.out.splitlines() == ["no macOS queue samples", "skipped=0"]
    assert str(missing) in captured.err


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists a mode-000 directory, so the premise cannot hold")
def test_main_warns_and_exits_one_when_the_only_directory_cannot_be_listed(
    unlistable_directory: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([str(unlistable_directory)]) == 1
    captured = capsys.readouterr()
    assert captured.out.splitlines() == ["no macOS queue samples", "skipped=0"]
    assert f"warning: cannot read {unlistable_directory}: " in captured.err


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists a mode-000 directory, so the premise cannot hold")
def test_main_warns_about_an_unlistable_subdirectory_and_still_reports_the_rest(
    unlistable_directory: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parent = unlistable_directory.parent
    write_log(parent / "flow.log", [settled_line("2026-01-01T02:00:00Z", "macos-tests", 30)])

    assert main([str(parent)]) == 0
    captured = capsys.readouterr()
    assert captured.out.splitlines() == ["2026-01-01T00:00:00Z count=1 median=30.0s longest=30s", "skipped=0"]
    assert f"warning: cannot read {unlistable_directory}: " in captured.err


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads through a mode-000 directory, so the premise cannot hold")
def test_main_warns_and_exits_one_for_a_file_inside_an_unsearchable_directory(
    unlistable_directory: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = unlistable_directory / "flow.log"

    assert main([str(log)]) == 1
    captured = capsys.readouterr()
    assert captured.out.splitlines() == ["no macOS queue samples", "skipped=0"]
    assert f"warning: cannot read {log}: " in captured.err


def test_main_reports_no_samples_for_non_macos_checks(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log = write_log(tmp_path / "flow.log", [settled_line("2026-01-01T01:00:00Z", "lint", 2)])

    assert main([str(log)]) == 0
    assert capsys.readouterr().out.splitlines() == ["no macOS queue samples", "skipped=1"]


def test_main_reports_no_samples_for_an_empty_directory(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(tmp_path)]) == 0
    assert capsys.readouterr().out.splitlines() == ["no macOS queue samples", "skipped=0"]


def imported_top_level_modules(source: str) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules.update(alias.name.split(".")[0] for alias in node.names)
        if isinstance(node, ast.ImportFrom):
            modules.add((node.module or "").split(".")[0])
    return modules


def test_script_imports_only_the_standard_library() -> None:
    imported = imported_top_level_modules(SCRIPT_PATH.read_text(encoding="utf-8"))

    assert imported
    assert imported <= sys.stdlib_module_names
